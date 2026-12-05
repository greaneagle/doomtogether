import asyncio
from collections import deque
import logging
import secrets
from dataclasses import dataclass

from feeds import FeedError, PROVIDERS
from playwright.async_api import Error as BrowserError


@dataclass(frozen=True)
class Post:
    feed: object
    url: str
    shared: bool = False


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

    mode = "together"

    def allows_join(self, member):
        return member in self.members or len(self.members) < 2

    def lane_for(self, member):
        return self

    def can_move(self):
        return len(self.ready_members) == 2

    def schedule_move(self, steps, revision):
        if not self.closed and not self.lock.locked() and self.revision == revision and not self.pending:
            task = asyncio.create_task(self.move(steps, revision))
            self.pending.add(task)
            task.add_done_callback(self.pending.discard)

    def state(self):
        post = self.history[self.position] if self.position >= 0 else None
        return {
            "type": "state",
            "mode": self.mode,
            "canMove": self.can_move(),
            "revision": self.revision,
            "position": self.position + 1,
            "total": len(self.history),
            "viewers": len(self.members),
            "ready": len(self.ready_members),
            "busy": self.lock.locked(),
            "error": self.error,
            "account": post.feed.account["label"] if post else None,
            "provider": PROVIDERS[post.feed.account["provider"]].label if post else None,
            "shared": post.shared if post else False,
        }

    async def publish(self):
        async def send(socket, state):
            try:
                await asyncio.wait_for(socket.send_json(state), 1)
            except (ConnectionError, asyncio.TimeoutError):
                pass

        await asyncio.gather(*(send(socket, self.lane_for(member).state())
                               for member, socket in list(self.members.items())))

    async def move(self, steps, revision):
        if self.closed or self.lock.locked() or self.revision != revision or not self.can_move():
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
                await self.navigate(target, steps)
                self.position = target
                self.revision += 1
            except (FeedError, BrowserError, OSError, RuntimeError) as exc:
                self.error = str(exc) if isinstance(exc, FeedError) else "The feed or screen stream is unavailable."
                if previous:
                    try:
                        await self.play(previous)
                    except (FeedError, BrowserError, OSError, RuntimeError):
                        logging.warning("Could not restore the previous post")
        self.pending.discard(asyncio.current_task())
        await self.publish()

    async def play(self, post):
        await post.feed.show(post.url)
        await self.capture.show(post.feed)

    async def navigate(self, target, steps):
        if target < len(self.history):
            await self.play(self.history[target])
        else:
            self.history.append(await self.get_next())

    async def command(self, member, data):
        direction, revision = data.get("direction"), data.get("revision")
        if data.get("type") == "move" and type(direction) is int and direction in (-1, 1) and type(revision) is int:
            self.schedule_move(direction, revision)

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
            if self.capture:
                await self.capture.close()

class HeroRoom(Room):
    mode = "hero"

    def __init__(self, feeds, capture_factory, guest_feed):
        super().__init__(feeds, None)
        self.seats = {}
        self.lanes = [HeroLane(self, capture_factory(), guest_feed) for _ in range(2)]

    def allows_join(self, member):
        return member in self.seats or len(self.seats) < len(self.lanes)

    def lane_for(self, member):
        if member not in self.seats:
            lane = self.lanes[len(self.seats)]
            lane.member = member
            self.seats[member] = lane
        return self.seats[member]

    async def close(self):
        await super().close()
        await asyncio.gather(*(lane.close() for lane in self.lanes))


class HeroLane(Room):
    mode = "hero"
    queue_limit = 20

    def __init__(self, room, capture, guest_feed):
        super().__init__([], capture)
        self.room = room
        self.guest_feed = guest_feed
        self.member = None
        self.inbox = deque()
        self.guest_feeds = {}
        self.guest_active = None
        self.notice = None

    @property
    def other(self):
        first, second = self.room.lanes
        return second if self is first else first

    def can_move(self):
        return self.member in self.room.ready_members and bool(self.feeds)

    def choices(self):
        return [feed for feed in self.room.feeds if feed not in self.other.feeds]

    def selection_limit(self):
        return len(self.choices()) - (0 if self.other.feeds else 1)

    def state(self):
        state = super().state()
        choices = [
            {"id": feed.account["id"], "label": feed.account["label"], "provider": feed.provider.label}
            for feed in self.choices()
        ] if not self.feeds else []
        state.update(viewers=len(self.room.members), selected=bool(self.feeds), pendingShares=len(self.inbox),
                     choices=choices, maxChoices=self.selection_limit(), notice=self.notice)
        return state

    async def publish(self):
        await self.room.publish()

    async def command(self, member, data):
        action = data.get("type")
        if action == "select" and not self.feeds:
            ids = data.get("ids")
            feeds = {feed.account["id"]: feed for feed in self.choices()}
            if (not isinstance(ids, list) or not 1 <= len(ids) <= self.selection_limit()
                    or any(not isinstance(key, str) or key not in feeds for key in ids)
                    or len(ids) != len(set(ids))):
                self.notice = f"Choose up to {self.selection_limit()} available accounts."
            else:
                self.feeds = [feeds[key] for key in ids]
                self.notice = None
            await self.publish()
        elif action == "share":
            if self.lock.locked() or self.position < 0 or data.get("revision") != self.revision:
                return
            post = self.history[self.position]
            item = (post.feed.account["provider"], post.url)
            if item in self.other.inbox:
                self.notice = "Already queued."
            elif len(self.other.inbox) >= self.queue_limit:
                self.notice = "The other person's share queue is full."
            else:
                self.other.inbox.append(item)
                self.notice = "Queued for their next swipe."
            await self.publish()
        elif action == "move":
            self.notice = None
            await super().command(member, data)

    async def play(self, post):
        guest = post.feed if post.feed in self.guest_feeds.values() else None
        if self.guest_active and self.guest_active is not guest:
            await self.guest_active.close()
        self.guest_active = guest
        await super().play(post)

    async def navigate(self, target, steps):
        while steps > 0 and self.inbox:
            provider, url = self.inbox.popleft()
            candidates = [feed for feed in self.feeds if feed.account["provider"] == provider]
            if not candidates:
                if provider not in self.guest_feeds:
                    self.guest_feeds[provider] = self.guest_feed(provider)
                candidates = [self.guest_feeds[provider]]
            for feed in candidates:
                post = Post(feed, url, shared=True)
                try:
                    await self.play(post)
                except (FeedError, BrowserError, OSError, RuntimeError):
                    self.notice = "A shared post could not be opened."
                else:
                    self.history.insert(target, post)
                    return
        if target == len(self.history) and self.guest_active:
            await self.guest_active.close()
            self.guest_active = None
        await super().navigate(target, steps)

    async def close(self):
        await super().close()
        await asyncio.gather(*(feed.close() for feed in self.guest_feeds.values()))
