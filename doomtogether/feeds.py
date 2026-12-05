import asyncio
import logging
import os
import re
import secrets
import subprocess
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from playwright.async_api import Error as BrowserError


WIDTH = 720
HEIGHT = 1280
BROWSER = os.environ.get("DT_CHROMIUM", "/usr/bin/chromium")


class FeedError(Exception):
    pass


@dataclass(frozen=True)
class Provider:
    label: str
    home: str
    login: str
    pattern: str
    domains: tuple[str, ...]

    def post(self, url):
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.hostname not in self.domains:
            return None
        if not re.fullmatch(self.pattern, parts.path):
            return None
        path = parts.path.rstrip("/")
        if parts.hostname in ("www.instagram.com", "instagram.com"):
            path = path.replace("/reels/", "/reel/", 1)
        return urlunsplit(("https", self.domains[0], path, "", ""))


PROVIDERS = {
    "youtube": Provider("YouTube Shorts", "https://www.youtube.com/shorts/", "https://www.youtube.com/",
                        r"/shorts/[\w-]{11}/?", ("www.youtube.com", "youtube.com")),
    "instagram": Provider("Instagram Reels", "https://www.instagram.com/reels/", "https://www.instagram.com/accounts/login/",
                          r"/(?:reel|reels|p)/[\w-]+/?", ("www.instagram.com", "instagram.com")),
    "tiktok": Provider("TikTok", "https://www.tiktok.com/foryou", "https://www.tiktok.com/login",
                       r"/@[\w.\-]+/(?:video|photo)/[0-9]+/?", ("www.tiktok.com", "tiktok.com")),
    "9gag": Provider("9GAG", "https://9gag.com/", "https://9gag.com/",
                     r"/gag/[\w-]+/?", ("9gag.com", "www.9gag.com")),
}

VISIBLE_POST_LINKS = """
(pattern) => {
  const match = new RegExp('^' + pattern + '$');
  const center = innerHeight / 2;
  const visible = (el) => {
    const rect = el.getBoundingClientRect();
    return rect.width && rect.height && rect.bottom > 0 && rect.top < innerHeight;
  };
  const links = Array.from(document.querySelectorAll('a[href]')).filter(a => match.test(a.pathname));
  const content = [...document.querySelectorAll('article, [data-e2e="recommend-list-item-container"]')];
  const distance = (el) => {
    const rect = el.getBoundingClientRect();
    return Math.abs(Math.max(rect.top, Math.min(rect.bottom, center)) - center);
  };
  const items = content.filter(visible).sort((a, b) => distance(a) - distance(b));
  const inItem = items.flatMap(item => links.filter(link => item.contains(link)));
  return [...inItem, ...links.filter(visible).sort((a, b) => distance(a) - distance(b))]
    .slice(0, 30).map(link => link.href);
}
"""


async def spawn(*args, stderr=subprocess.DEVNULL, **kwargs):
    return await asyncio.create_subprocess_exec(*args, stderr=stderr, **kwargs)


async def stop_process(process):
    if process is not None and process.returncode is None:
        try:
            process.terminate()
            await asyncio.wait_for(process.communicate(), 2)
        except ProcessLookupError:
            pass
        except asyncio.TimeoutError:
            process.kill()
            await process.communicate()


async def output(*args):
    process = await spawn(*args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        data, error = await asyncio.wait_for(process.communicate(), 8)
    finally:
        await stop_process(process)
    if process.returncode:
        if args[0] == "pactl":
            logging.warning("PulseAudio command failed: %s", error.decode(errors="replace").strip())
        raise FeedError(f"{args[0]} could not start the feed.")
    return data.decode().strip()


class BrowserFeed:
    def __init__(self, account, profiles: Path, chromium):
        self.account = account
        self.profile = profiles / account["id"]
        self.chromium = chromium
        self.provider = PROVIDERS[account["provider"]]
        self.sink = "dt_" + account["id"]
        self.display = None
        self.xvfb = self.wm = self.vnc = self.context = self.module = None
        self.xauthority = None
        self.feed = self.replay = None
        self.cursor = None

    async def start(self, *, audio=True):
        if self.context is not None:
            return
        try:
            if self.xvfb:
                await self.close()
            runtime = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp"))
            self.xauthority = runtime / (self.sink + ".xauth")
            self.xauthority.touch(mode=0o600)
            cookie = secrets.token_hex(16)
            await output("xauth", "-f", str(self.xauthority), "add", ":0", ".", cookie)
            self.xvfb = await spawn(
                "Xvfb", "-displayfd", "1", "-nolisten", "tcp", "-noreset", "-auth", str(self.xauthority),
                "-screen", "0", f"{WIDTH}x{HEIGHT}x24", stdout=subprocess.PIPE,
            )
            display = (await asyncio.wait_for(self.xvfb.stdout.readline(), 8)).strip()
            if not display.isdigit():
                raise FeedError("The virtual display could not start.")
            self.display = ":" + display.decode()
            await output("xauth", "-f", str(self.xauthority), "add", self.display, ".", cookie)
            env = dict(os.environ, DISPLAY=self.display, PULSE_SINK=self.sink, XAUTHORITY=str(self.xauthority))
            self.wm = await spawn("openbox", env=env)
            if audio:
                try:
                    self.module = await output("pactl", "load-module", "module-null-sink",
                                               f"sink_name={self.sink}", "rate=48000", "channels=2")
                except (FeedError, asyncio.TimeoutError, OSError):
                    logging.warning("Continuing with video because the account audio sink is unavailable")
            browser_args = ["--kiosk", "--no-first-run", f"--window-size={WIDTH},{HEIGHT}",
                            "--disable-dev-shm-usage", "--autoplay-policy=no-user-gesture-required"]
            if self.module is None:
                browser_args.append("--mute-audio")
            self.context = await self.chromium.launch_persistent_context(
                str(self.profile), executable_path=BROWSER, headless=False, env=env,
                no_viewport=True, timeout=16000,
                args=browser_args,
            )
            self.context.on("close", lambda *_: setattr(self, "context", None))
            self.feed = self.context.pages[0] if self.context.pages else await self.context.new_page()
            for page in self.context.pages[1:]:
                await page.close()
            self.cursor = None
        except BaseException:
            await self.close()
            raise

    async def open_login(self):
        await self.start(audio=False)
        self.cursor = None
        await self.feed.bring_to_front()
        await self.navigate(self.feed, self.provider.login)

    async def stop_login(self):
        await stop_process(self.vnc)
        self.vnc = None

    async def navigate(self, page, url):
        try:
            response = await page.goto(url, wait_until="domcontentloaded", timeout=14000)
            if response is not None and response.status >= 400:
                raise FeedError(f"{self.provider.label} did not load.")
        except BrowserError as exc:
            raise FeedError(f"{self.provider.label} did not load.") from exc

    async def current_post(self, page):
        post = self.provider.post(page.url)
        if post:
            return post
        location = urlsplit(page.url)
        if location.scheme != "https" or location.hostname not in self.provider.domains:
            return None
        try:
            links = await page.evaluate(VISIBLE_POST_LINKS, self.provider.pattern)
        except BrowserError:
            return None
        return next((post for link in links if (post := self.provider.post(link))), None)

    async def find_post(self, page, previous=None):
        for _ in range(20):
            post = await self.current_post(page)
            if post and post != previous:
                return post
            await asyncio.sleep(.25)
        raise FeedError(f"{self.provider.label} did not surface another post. Check the account in setup.")

    async def next_post(self, seen):
        await self.start()
        await self.stop_login()
        if self.replay and not self.replay.is_closed():
            await self.replay.close()
        self.replay = None
        if self.feed.is_closed():
            self.feed = await self.context.new_page()
            self.cursor = None
        await self.feed.bring_to_front()
        if self.cursor is None:
            await self.navigate(self.feed, self.provider.home)
            self.cursor = await self.find_post(self.feed)
        else:
            await self.advance()
        for _ in range(5):
            if self.cursor not in seen:
                return self.cursor
            await self.advance()
        raise FeedError(f"{self.provider.label} repeated its recent posts.")

    async def advance(self):
        if self.account["provider"] == "youtube":
            button = self.feed.locator("#navigation-button-down button").first
            if await button.is_visible():
                await button.click(timeout=1500)
            else:
                await self.feed.keyboard.press("ArrowDown")
        else:
            await self.feed.mouse.move(WIDTH // 2, HEIGHT // 2)
            await self.feed.mouse.wheel(0, round(HEIGHT * .9))
        self.cursor = await self.find_post(self.feed, self.cursor)

    async def show(self, url):
        await self.start()
        if not self.provider.post(url):
            raise FeedError("That post is unavailable.")
        if self.cursor == url and not self.feed.is_closed() and await self.current_post(self.feed) == url:
            if self.replay and not self.replay.is_closed():
                await self.replay.close()
            self.replay = None
            await self.feed.bring_to_front()
            return
        if self.replay is None or self.replay.is_closed():
            self.replay = await self.context.new_page()
        await self.replay.bring_to_front()
        await self.navigate(self.replay, url)
        if await self.find_post(self.replay) != url or await self.replay.locator("input[type=password]").first.is_visible():
            raise FeedError("That post is unavailable.")

    async def close(self):
        await self.stop_login()
        context, self.context = self.context, None
        if context:
            try:
                await asyncio.wait_for(context.close(), 5)
            except (BrowserError, asyncio.TimeoutError):
                pass
        await stop_process(self.wm)
        await stop_process(self.xvfb)
        self.wm = self.xvfb = None
        if self.xauthority:
            self.xauthority.unlink(missing_ok=True)
            self.xauthority = None
        if self.module:
            try:
                await output("pactl", "unload-module", self.module)
            except (FeedError, asyncio.TimeoutError, OSError):
                pass
            self.module = None
