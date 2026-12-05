import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer
from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription
from aiortc.mediastreams import MediaStreamError

from app import Server
from feeds import FeedError, PROVIDERS, spawn
from media import Capture, HEIGHT, WIDTH


class Feed:
    provider = PROVIDERS["youtube"]

    def __init__(self, label, posts):
        self.account = {"label": label, "provider": "youtube"}
        self.posts = iter(posts)
        self.replayed = []

    async def next_post(self, seen):
        try:
            return next(post for post in self.posts if post not in seen)
        except StopIteration:
            raise FeedError("Feed exhausted.") from None

    async def show(self, url):
        self.replayed.append(url)

    async def close(self):
        pass


class TestCapture(Capture):
    async def show(self, feed):
        color = 70 if feed.account["label"] == "Alex" else 140
        pixels = WIDTH * HEIGHT
        self.video = bytes([color]) * pixels + bytes([128]) * (pixels // 2)


async def matches(socket, condition):
    async with asyncio.timeout(6):
        while True:
            data = await socket.receive_json()
            if condition(data):
                return data


class RoomFixture(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.server = Server(None, data=Path(directory.name), capture_factory=TestCapture)
        self.guest = TestClient(TestServer(self.server.room_app()))
        await self.guest.start_server()
        self.addAsyncCleanup(self.guest.close)
        self.addAsyncCleanup(self.server.stop_room)
        self.a = Feed("Alex", ["a1", "a2", "a3"])
        self.b = Feed("Bo", ["b1", "b2"])
        for key, feed in (("a", self.a), ("b", self.b)):
            feed.account.update(id=key, ready=True)
            self.server.feeds[key] = feed
            self.server.accounts[key] = feed.account
        await self.server.start_room(["a", "b"])

    async def join(self, member, key=None, simulated_media=False):
        socket = await self.guest.ws_connect("/ws")
        await socket.send_json({"key": key or self.server.room.key, "member": member * 32})
        if simulated_media:
            await matches(socket, lambda d: d["type"] == "state")
            self.server.room.ready_members.add(member * 32)
            await self.server.room.publish()
        return socket

    async def move(self, socket, direction, revision):
        await socket.send_json({"type": "move", "direction": direction, "revision": revision})
        return await matches(socket, lambda data: data.get("revision") == revision + 1 and not data["busy"])


    async def connect_media(self, socket):
        peer = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        self.addAsyncCleanup(peer.close)
        tracks = {}
        peer.on("track", lambda track: tracks.update({track.kind: track}))
        peer.addTransceiver("video", direction="recvonly")
        peer.addTransceiver("audio", direction="recvonly")
        await peer.setLocalDescription(await peer.createOffer())
        await socket.send_json({"type": "offer", "sdp": peer.localDescription.sdp})
        answer = await matches(socket, lambda data: data["type"] == "answer")
        await peer.setRemoteDescription(RTCSessionDescription(answer["sdp"], "answer"))
        return tracks


class RoomTest(RoomFixture):
    async def test_mixing_and_exact_history_from_either_phone(self):
        one = await self.join("a", simulated_media=True)
        two = await self.join("b", simulated_media=True)
        await matches(one, lambda d: d["ready"] == 2)
        alex = await self.move(one, 1, 0)
        self.assertEqual(alex["account"], "Alex")
        self.assertEqual((await self.move(two, 1, 1))["account"], "Bo")
        self.assertEqual((await self.move(one, -1, 2))["account"], "Alex")
        self.assertEqual(self.a.replayed, ["a1"])
        self.assertEqual((await self.move(two, 1, 3))["account"], "Bo")
        self.assertEqual(self.b.replayed, ["b1"])
        self.assertEqual((await self.move(one, 1, 4))["account"], "Alex")
        self.assertEqual([post.url for post in self.server.room.history], ["a1", "b1", "a2"])

    async def test_rules_and_stale_swipes(self):
        invalid = await self.join("a", "bad")
        await invalid.receive(timeout=2)
        self.assertEqual(invalid.close_code, 4001)
        one = await self.join("a", simulated_media=True)
        two = await self.join("b", simulated_media=True)
        await matches(one, lambda d: d["ready"] == 2)
        third = await self.join("c")
        await third.receive(timeout=2)
        self.assertEqual(third.close_code, 4002)
        await self.move(one, 1, 0)
        await two.send_json({"type": "move", "direction": 1, "revision": 0})
        await self.move(one, 1, 1)
        await two.close()
        await matches(one, lambda d: d["viewers"] == 1)
        self.assertEqual(len(self.server.room.history), 2)

    async def test_webrtc_delivers_audio_and_video_to_two_viewers(self):
        one, two = await self.join("a"), await self.join("b")
        await one.send_json({"type": "ready"})
        await two.send_json({"type": "ready"})
        state = await matches(one, lambda d: d["viewers"] == 2)
        self.assertEqual(state["ready"], 0)

        with patch("aioice.ice.get_host_addresses", return_value=["127.0.0.1"]):
            first, second = await asyncio.gather(self.connect_media(one), self.connect_media(two))
        await matches(one, lambda d: d["ready"] == 2)
        await self.move(one, 1, 0)

        async def verify(tracks):
            async with asyncio.timeout(8):
                audio = await tracks["audio"].recv()
                self.assertEqual(audio.sample_rate, 48000)
                for _ in range(40):
                    frame = await tracks["video"].recv()
                    self.assertEqual((frame.width, frame.height), (WIDTH, HEIGHT))
                    if 65 <= bytes(frame.planes[0])[100] <= 75:
                        return
                self.fail("First shared post did not reach the viewer")

        await asyncio.gather(verify(first), verify(second))

    async def test_capture_tracks_end_when_the_room_closes(self):
        capture = self.server.room.capture
        tracks = capture.subscribe()
        await asyncio.gather(*(track.recv() for track in tracks))
        await self.server.stop_room()
        for track in tracks:
            with self.assertRaises(MediaStreamError):
                async with asyncio.timeout(1):
                    while True:
                        await track.recv()

    def test_instagram_post_aliases_have_one_history_url(self):
        provider = PROVIDERS["instagram"]
        self.assertEqual(provider.post("https://instagram.com/reels/abc/?igsh=abc"),
                         provider.post("https://www.instagram.com/reel/abc/"))
        self.assertIsNone(provider.post("https://www.instagram.com/accounts/login/"))

    async def test_signin_bridge_can_reconnect_after_disconnect(self):
        await self.server.stop_room()
        self.server.setup = "a"
        self.a.vnc = None
        self.a.display = ":1"
        self.a.xauthority = self.server.data / "xauth"
        novnc = self.server.data / "novnc"
        (novnc / "core").mkdir(parents=True)
        (novnc / "vendor").mkdir()

        async def echo(*args, **kwargs):
            return await spawn(sys.executable, "-c",
                               "import os; data = os.read(0, 10); os.write(1, data)", **kwargs)

        with patch("app.ADMIN_PEER", "127.0.0.1"), patch("app.NOVNC", novnc), patch("app.spawn", echo):
            async with TestClient(TestServer(self.server.admin_app())) as admin:
                invalid = await admin.post("/api/done", json={"id": "b"})
                self.assertEqual(invalid.status, 409)
                self.assertEqual(self.server.setup, "a")
                for _ in range(2):
                    socket = await admin.ws_connect("/vnc/a", protocols=("binary",))
                    await socket.send_bytes(b"hello")
                    self.assertEqual(await socket.receive_bytes(timeout=2), b"hello")
                    await socket.receive(timeout=2)
                    self.assertIsNone(self.a.vnc)

    async def test_ingress_gate(self):
        novnc = self.server.data / "novnc"
        (novnc / "core").mkdir(parents=True)
        (novnc / "vendor").mkdir()
        with patch("app.ADMIN_PEER", "127.0.0.1"), patch("app.NOVNC", novnc):
            app = self.server.admin_app()
            async with TestClient(TestServer(app)) as admin:
                self.assertEqual((await admin.get("/api/state")).status, 200)
                self.assertEqual((await admin.post("/api/add", data="bad")).status, 415)
                self.assertEqual((await admin.get("/api/state", headers={"Sec-Fetch-Site": "cross-site"})).status, 403)
        self.assertEqual((await self.guest.get("/api/state")).status, 404)


if __name__ == "__main__":
    unittest.main()
