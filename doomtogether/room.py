import asyncio
import logging
import secrets
from dataclasses import dataclass

from feeds import FeedError, PROVIDERS
from playwright.async_api import Error as BrowserError


@dataclass(frozen=True)
class Post:
    feed: object
    url: str


class Room:
    def __init__(self, feeds, capture):
        self.feeds = feeds
        self.capture = capture
        self.key = secrets.token_urlsafe(24)
        self.members = {}
        self.ready_members = set()
        self.history = []
        self.position = -1
        self.next_feed = 0
        self.revision = 0
        self.lock = asyncio.Lock()
        self.closed = False
        self.error = None
        self.pending = set()

    def schedule_move(self, steps, revision):
        if not self.closed and not self.lock.locked() and self.revision == revision and not self.pending:
            task = asyncio.create_task(self.move(steps, revision))
            self.pending.add(task)
            task.add_done_callback(self.pending.discard)

    def state(self):
        post = self.history[self.position] if self.position >= 0 else None
        return {
            "type": "state",
            "revision": self.revision,
            "position": self.position + 1,
            "total": len(self.history),
            "viewers": len(self.members),
            "ready": len(self.ready_members),
            "busy": self.lock.locked(),
            "error": self.error,
            "account": post.feed.account["label"] if post else None,
            "provider": PROVIDERS[post.feed.account["provider"]].label if post else None,
        }

    async def publish(self):
        state = self.state()

        async def send(socket):
            try:
                await asyncio.wait_for(socket.send_json(state), 1)
            except (ConnectionError, asyncio.TimeoutError):
                pass

        await asyncio.gather(*(send(socket) for socket in list(self.members.values())))

    async def move(self, steps, revision):
        if self.closed or self.lock.locked() or self.revision != revision or len(self.ready_members) < 2:
            return
        target = self.position + steps
        if target < 0:
            return
        self.error = None
        async with self.lock:
            await self.publish()
            previous = self.history[self.position] if self.position >= 0 else None
            try:
                await self.capture.clear()
                if target < len(self.history):
                    post = self.history[target]
                    await post.feed.show(post.url)
                    await self.capture.show(post.feed)
                else:
                    post = await self.get_next()
                    self.history.append(post)
                self.position = target
                self.revision += 1
            except (FeedError, BrowserError, OSError, RuntimeError) as exc:
                self.error = str(exc) if isinstance(exc, FeedError) else "The feed or screen stream is unavailable."
                if previous:
                    try:
                        await previous.feed.show(previous.url)
                        await self.capture.show(previous.feed)
                    except (FeedError, BrowserError, OSError, RuntimeError):
                        logging.warning("Could not restore the previous post")
        self.pending.discard(asyncio.current_task())
        await self.publish()

    async def get_next(self):
        seen = {post.url for post in self.history}
        failures = []
        for offset in range(len(self.feeds)):
            i = (self.next_feed + offset) % len(self.feeds)
            feed = self.feeds[i]
            try:
                url = await feed.next_post(seen)
                await self.capture.show(feed)
            except FeedError as exc:
                failures.append(str(exc))
                continue
            except (BrowserError, OSError, RuntimeError):
                failures.append(f"{feed.provider.label} is unavailable.")
                continue
            self.next_feed = (i + 1) % len(self.feeds)
            return Post(feed, url)
        raise FeedError(" ".join(dict.fromkeys(failures)))

    async def close(self):
        self.closed = True
        await asyncio.gather(*(socket.close(code=4000, message=b"Room closed")
                               for socket in list(self.members.values())), return_exceptions=True)
        for task in self.pending:
            task.cancel()
        await asyncio.gather(*self.pending, return_exceptions=True)
        async with self.lock:
            await self.capture.close()
