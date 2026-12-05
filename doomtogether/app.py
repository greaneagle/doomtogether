import asyncio
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import signal
import socket as net_socket
from tempfile import TemporaryDirectory
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from aiohttp import WSMsgType, web
from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription
from aiortc.exceptions import InvalidAccessError, InvalidStateError
from playwright.async_api import Error as BrowserError, async_playwright

from feeds import BrowserFeed, FeedError, PROVIDERS, spawn, stop_process
from media import Capture
from room import HeroRoom, Room

ROOT = Path(__file__).parent
DATA = Path(os.environ.get("DT_DATA", "/data"))
NOVNC = Path(os.environ.get("DT_NOVNC", "/usr/share/novnc"))
ADMIN_PORT = 49221
ROOM_PORT = 49222
ADMIN_PEER = os.environ.get("DT_ADMIN_PEER", "172.30.32.2")
MAX_ACCOUNTS = 6


def page(name):
    return web.FileResponse(ROOT / "static" / name, headers={"Cache-Control": "no-store"})


@web.middleware
async def admin_access(request, handler):
    if request.remote != ADMIN_PEER:
        raise web.HTTPForbidden()
    if request.method == "POST" and request.content_type != "application/json":
        raise web.HTTPUnsupportedMediaType()
    if request.headers.get("Sec-Fetch-Site") == "cross-site":
        raise web.HTTPForbidden()
    return await handler(request)


@web.middleware
async def room_access(request, handler):
    try:
        addr = ipaddress.ip_address(request.remote)
    except ValueError:
        raise web.HTTPForbidden() from None
    if not (addr.is_private or addr.is_link_local):
        raise web.HTTPForbidden()
    response = await handler(request)
    if not response.prepared:
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
    return response


async def json_body(request):
    try:
        payload = await request.json()
        if isinstance(payload, dict):
            return payload
    except (ValueError, UnicodeDecodeError):
        pass
    raise web.HTTPBadRequest(text="Invalid request.")


class Server:
    def __init__(self, chromium, data=DATA, capture_factory=Capture):
        self.chromium = chromium
        self.data = data
        self.capture_factory = capture_factory
        self.profiles = data / "profiles"
        self.profiles.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.catalog = data / "accounts.json"
        self.accounts = json.loads(self.catalog.read_text()) if self.catalog.exists() else {}
        self.feeds = {}
        self.room = None
        self.setup = None
        self.guest_profiles = None
        self.admin_lock = asyncio.Lock()

    def save(self):
        new = self.catalog.with_suffix(".tmp")
        new.write_text(json.dumps(self.accounts))
        new.replace(self.catalog)

    def browser(self, key):
        if not isinstance(key, str) or key not in self.accounts:
            raise web.HTTPNotFound(text="Account not found.")
        if key not in self.feeds:
            self.feeds[key] = BrowserFeed(self.accounts[key], self.profiles, self.chromium)
        return self.feeds[key]

    def state(self):
        return {
            "accounts": list(self.accounts.values()),
            "providers": {key: value.label for key, value in PROVIDERS.items()},
            "setup": self.setup,
            "room": self.room.key if self.room else None,
            "mode": self.room.mode if self.room else None,
            "roomPort": ROOM_PORT,
        }

    async def get_state(self, request):
        return web.json_response(self.state())

    async def command(self, request):
        body = await json_body(request)
        action = request.match_info["action"]
        async with self.admin_lock:
            try:
                if action == "stop":
                    await self.stop_room()
                elif self.room:
                    raise web.HTTPConflict(text="Close the room before changing accounts.")
                elif action == "add":
                    self.add_account(body)
                elif action == "remove":
                    await self.remove_account(body.get("id"))
                elif action == "setup":
                    await self.start_setup(body.get("id"))
                elif action in {"done", "cancel"}:
                    if not self.setup or body.get("id") != self.setup:
                        raise web.HTTPConflict(text="The sign-in session has changed. Refresh Home Assistant.")
                    await self.end_setup(action == "done")
                elif action == "start":
                    await self.start_room(body.get("ids"), body.get("mode", "together"))
                else:
                    raise web.HTTPNotFound()
            except FeedError as exc:
                raise web.HTTPBadGateway(text=str(exc)) from exc
            except (BrowserError, OSError, asyncio.TimeoutError) as exc:
                logging.warning("Account operation %s failed: %s", action, type(exc).__name__)
                raise web.HTTPBadGateway(text="The browser session could not be opened.") from exc
        return web.json_response(self.state())

    def add_account(self, body):
        label, provider = body.get("label"), body.get("provider")
        if not isinstance(label, str) or not 1 <= len(label.strip()) <= 36:
            raise web.HTTPBadRequest(text="Enter an account name of up to 36 characters.")
        if not isinstance(provider, str) or provider not in PROVIDERS:
            raise web.HTTPBadRequest(text="Choose a service.")
        if len(self.accounts) >= MAX_ACCOUNTS:
            raise web.HTTPConflict(text=f"Up to {MAX_ACCOUNTS} accounts can be connected.")
        key = secrets.token_hex(8)
        self.accounts[key] = {"id": key, "label": label.strip(), "provider": provider, "ready": False}
        self.save()

    async def remove_account(self, key):
        if self.setup == key:
            await self.end_setup(False)
        feed = self.browser(key)
        await feed.close()
        try:
            await asyncio.to_thread(shutil.rmtree, feed.profile)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise FeedError("The saved browser profile could not be removed.") from exc
        self.feeds.pop(key)
        del self.accounts[key]
        self.save()

    async def start_setup(self, key):
        feed = self.browser(key)
        if self.setup:
            await self.end_setup(False)
        try:
            await feed.open_login()
        except BaseException:
            await feed.close()
            raise
        self.setup = key

    async def end_setup(self, done):
        if self.setup:
            key, self.setup = self.setup, None
            await self.browser(key).close()
            if done:
                self.accounts[key]["ready"] = True
                self.save()

    async def start_room(self, keys, mode="together"):
        if self.setup:
            raise web.HTTPConflict(text="Finish account setup before starting a room.")
        if (not isinstance(keys, list) or not 2 <= len(keys) <= MAX_ACCOUNTS
                or any(not isinstance(key, str) for key in keys) or len(set(keys)) != len(keys)):
            raise web.HTTPBadRequest(text="Select at least two accounts.")
        feeds = [self.browser(key) for key in keys]
        if not all(feed.account["ready"] for feed in feeds):
            raise web.HTTPConflict(text="Sign in to each selected account first.")
        if mode == "together":
            self.room = Room(feeds, self.capture_factory())
        elif mode == "hero":
            self.guest_profiles = TemporaryDirectory(prefix="dt-hero-")
            profiles = Path(self.guest_profiles.name)

            def guest_feed(provider):
                account = {"id": secrets.token_hex(8), "label": "Insta Share", "provider": provider}
                return BrowserFeed(account, profiles, self.chromium)

            self.room = HeroRoom(feeds, self.capture_factory, guest_feed)
        else:
            raise web.HTTPBadRequest(text="Choose a room mode.")

    async def stop_room(self):
        if self.room:
            room, self.room = self.room, None
            try:
                await room.close()
            finally:
                await asyncio.gather(*(feed.close() for feed in room.feeds), return_exceptions=True)
                if self.guest_profiles:
                    self.guest_profiles.cleanup()
                    self.guest_profiles = None

    async def vnc(self, request):
        key = request.match_info["key"]
        if self.setup != key or self.room:
            raise web.HTTPNotFound()
        feed = self.browser(key)
        if feed.vnc is not None:
            raise web.HTTPConflict(text="The sign-in browser is already open.")
        websocket = web.WebSocketResponse(protocols=("binary",), heartbeat=20, max_msg_size=256 * 1024)
        await websocket.prepare(request)
        bridge, child = net_socket.socketpair()
        process = writer = None
        tasks = []
        try:
            process = await spawn("x11vnc", "-inetd", "-display", feed.display,
                                  "-auth", str(feed.xauthority), "-nopw",
                                  stdin=child, stdout=child)
            child.close()
            if self.setup != key or feed.vnc is not None:
                return websocket
            feed.vnc = process
            reader, writer = await asyncio.open_connection(sock=bridge)

            async def to_browser():
                while data := await reader.read(65536):
                    await websocket.send_bytes(data)

            async def to_vnc():
                async for message in websocket:
                    if message.type == WSMsgType.BINARY:
                        writer.write(message.data)
                        await writer.drain()

            tasks = [asyncio.create_task(fn()) for fn in (to_browser, to_vnc)]
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        except OSError:
            logging.warning("The sign-in browser connection failed")
        finally:
            child.close()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if writer:
                writer.close()
                with suppress(OSError, asyncio.TimeoutError):
                    await asyncio.wait_for(writer.wait_closed(), 2)
            else:
                bridge.close()
            try:
                await stop_process(process)
            finally:
                if feed.vnc is process:
                    feed.vnc = None
                await websocket.close()
        return websocket

    async def guest(self, request):
        origin = request.headers.get("Origin")
        if origin is not None and origin != f"http://{request.host}":
            raise web.HTTPForbidden()
        socket = web.WebSocketResponse(heartbeat=15, max_msg_size=64 * 1024)
        await socket.prepare(request)
        room = self.room
        member = None
        peer = None
        tracks = []
        try:
            try:
                join = await socket.receive_json(timeout=4)
            except (TypeError, ValueError, asyncio.TimeoutError):
                return socket
            key = join.get("key") if isinstance(join, dict) else None
            member = join.get("member") if isinstance(join, dict) else None
            if (not room or room.closed or not isinstance(key, str) or not key.isascii()
                    or not secrets.compare_digest(room.key, key)
                    or not isinstance(member, str) or not re.fullmatch(r"[a-f0-9]{32}", member)):
                await socket.close(code=4001, message=b"Room unavailable")
                return socket
            old = room.members.get(member)
            if not room.allows_join(member):
                await socket.close(code=4002, message=b"Room full")
                return socket
            lane = room.lane_for(member)
            room.members[member] = socket
            room.ready_members.discard(member)
            if old:
                await old.close(code=4003, message=b"Room opened elsewhere")
            await room.publish()
            async for message in socket:
                if message.type != WSMsgType.TEXT:
                    continue
                try:
                    data = message.json()
                except ValueError:
                    continue
                if not isinstance(data, dict):
                    continue
                if data.get("type") == "offer" and isinstance(data.get("sdp"), str):
                    if peer or room.members.get(member) is not socket:
                        continue
                    tracks = lane.capture.subscribe()
                    peer = RTCPeerConnection(RTCConfiguration(iceServers=[]))

                    @peer.on("connectionstatechange")
                    async def update_readiness():
                        if room.members.get(member) is not socket or room.closed:
                            return
                        if peer.connectionState == "connected":
                            room.ready_members.add(member)
                            await room.publish()
                        elif peer.connectionState in {"failed", "closed"}:
                            room.ready_members.discard(member)
                            await room.publish()

                    try:
                        await peer.setRemoteDescription(RTCSessionDescription(data["sdp"], "offer"))
                        for track in tracks:
                            peer.addTrack(track)
                        await peer.setLocalDescription(await peer.createAnswer())
                        await socket.send_json({"type": "answer", "sdp": peer.localDescription.sdp})
                    except (ValueError, TypeError, IndexError, OSError, InvalidAccessError, InvalidStateError):
                        await socket.close(code=4004, message=b"Playback unavailable")
                elif room.members.get(member) is socket:
                    await lane.command(member, data)
        finally:
            cleanup = [socket.close()]
            if room and isinstance(member, str) and room.members.get(member) is socket:
                room.members.pop(member)
                room.ready_members.discard(member)
                cleanup.append(room.publish())
            for track in tracks:
                track.stop()
            if peer:
                cleanup.append(peer.close())
            await asyncio.shield(asyncio.gather(*cleanup, return_exceptions=True))
        return socket

    def admin_app(self):
        app = web.Application(middlewares=[admin_access], client_max_size=16 * 1024)
        app.router.add_get("/", static_page("admin.html"))
        app.router.add_get("/api/state", self.get_state)
        app.router.add_post("/api/{action}", self.command)
        app.router.add_get("/vnc/{key}", self.vnc)
        app.router.add_static("/assets/", ROOT / "static")
        app.router.add_static("/novnc/core/", NOVNC / "core")
        app.router.add_static("/novnc/vendor/", NOVNC / "vendor")
        return app

    def room_app(self):
        app = web.Application(middlewares=[room_access])
        app.router.add_get("/", static_page("room.html"))
        app.router.add_get("/room.js", static_page("room.js"))
        app.router.add_get("/style.css", static_page("style.css"))
        app.router.add_get("/ws", self.guest)
        return app


def static_page(name):
    async def handler(request):
        return page(name)
    return handler


@asynccontextmanager
async def pulse_server():
    runtime = Path(os.environ["PULSE_RUNTIME_PATH"])
    runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    socket_path = runtime / "native"
    socket_path.unlink(missing_ok=True)
    process = None
    try:
        try:
            process = await spawn(
                "pulseaudio", "-n", "--daemonize=no", "--use-pid-file=no",
                "--exit-idle-time=-1", "--disable-shm=yes", "--realtime=no",
                "--high-priority=no", "--log-target=stderr",
                "--load", f"module-native-protocol-unix socket={socket_path}",
                stderr=None,
            )
            for _ in range(40):
                if socket_path.is_socket() or process.returncode is not None:
                    break
                await asyncio.sleep(.1)
            if not socket_path.is_socket():
                logging.warning("The audio server did not start. Sign-in and video are still available.")
        except OSError:
            logging.exception("Could not start the audio server")
        yield
    finally:
        await stop_process(process)


async def main():
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    done = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, done.set)
    async with pulse_server(), async_playwright() as playwright:
        server = Server(playwright.chromium)
        runners = []
        try:
            for app, port in ((server.admin_app(), ADMIN_PORT), (server.room_app(), ROOM_PORT)):
                runner = web.AppRunner(app, access_log=None, shutdown_timeout=3)
                runners.append(runner)
                await runner.setup()
                await web.TCPSite(runner, "0.0.0.0", port).start()
            await done.wait()
        finally:
            await server.stop_room()
            await server.end_setup(False)
            for runner in runners:
                await runner.cleanup()
            await asyncio.gather(*(feed.close() for feed in server.feeds.values()))


if __name__ == "__main__":
    asyncio.run(main())
