import asyncio
import unittest
from unittest.mock import patch

from room import HeroRoom
from test_room import Feed, RoomFixture, matches


class HeroTests(RoomFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.server.stop_room()
        self.a.posts = iter(["a1", "a2", "a3"])
        self.b.posts = iter(["b1", "b2", "b3"])
        self.server.room = HeroRoom([self.a, self.b], self.server.capture_factory, self.public_feed)

    def public_feed(self, provider):
        feed = Feed("Guest", [])
        feed.account["provider"] = provider
        return feed

    async def select(self, socket, *ids):
        await socket.send_json({"type": "select", "ids": list(ids)})
        return await matches(socket, lambda d: d["selected"])

    async def share(self, socket, revision):
        await socket.send_json({"type": "share", "revision": revision})
        await matches(socket, lambda d: d.get("notice") == "Queued for their next swipe.")

    async def test_independent_scrolling_and_queue_replaces_next_swipe(self):
        one = await self.join("a", simulated_media=True)
        await self.select(one, "a")
        await self.move(one, 1, 0)
        await self.share(one, 1)

        two = await self.join("b", simulated_media=True)
        first = await self.select(two, "b")
        self.assertEqual(first["pendingShares"], 1)
        second = await self.move(two, 1, 0)
        self.assertTrue(second["shared"])
        self.assertEqual(self.b.replayed, ["a1"])
        self.assertEqual(self.a.replayed, [])
        self.assertEqual(self.server.room.lanes[0].revision, 1)
        own = await self.move(two, 1, 1)
        self.assertFalse(own["shared"])
        self.assertEqual(own["account"], "Bo")
        back = await self.move(two, -1, 2)
        self.assertTrue(back["shared"])
        self.assertEqual(self.b.replayed, ["a1", "a1"])

    async def test_cross_service_and_shares_before_existing_history(self):
        self.b.account["provider"] = "instagram"
        one = await self.join("a", simulated_media=True)
        two = await self.join("b", simulated_media=True)
        await self.select(one, "a")
        await self.select(two, "b")
        for revision in range(2):
            await self.move(two, 1, revision)
        await self.move(two, -1, 2)
        for revision in range(2):
            await self.move(one, 1, revision)
            await self.share(one, revision + 1)
        for revision in (3, 4):
            self.assertTrue((await self.move(two, 1, revision))["shared"])
        self.assertFalse((await self.move(two, 1, 5))["shared"])
        receiver = self.server.room.lanes[1]
        self.assertEqual([post.url for post in receiver.history], ["b1", "a1", "a2", "b2"])
        self.assertEqual(receiver.guest_feeds["youtube"].replayed, ["a1", "a2"])
        self.assertEqual(self.a.replayed, [])

    async def test_account_claims_and_invite_seats_survive_reconnect(self):
        one = await self.join("a", simulated_media=True)
        await one.send_json({"type": "select", "ids": ["a", "b"]})
        state = await matches(one, lambda d: bool(d.get("notice")))
        self.assertFalse(state["selected"])
        await self.select(one, "a")
        two = await self.join("b", simulated_media=True)
        await two.send_json({"type": "select", "ids": ["a"]})
        state = await matches(two, lambda d: bool(d.get("notice")))
        self.assertEqual([feed["id"] for feed in state["choices"]], ["b"])
        await self.select(two, "b")
        await two.close()
        await matches(one, lambda d: d["viewers"] == 1)
        third = await self.join("c")
        await third.receive(timeout=2)
        self.assertEqual(third.close_code, 4002)
        rejoined = await self.join("b", simulated_media=True)
        self.assertTrue((await matches(rejoined, lambda d: d["type"] == "state"))["selected"])


    async def test_webrtc_streams_are_independent(self):
        one, two = await self.join("a"), await self.join("b")
        await self.select(one, "a")
        await self.select(two, "b")
        with patch("aioice.ice.get_host_addresses", return_value=["127.0.0.1"]):
            alex, bo = await asyncio.gather(self.connect_media(one), self.connect_media(two))
        await asyncio.gather(matches(one, lambda d: d["canMove"]), matches(two, lambda d: d["canMove"]))
        await asyncio.gather(self.move(one, 1, 0), self.move(two, 1, 0))

        async def sees(tracks, luma):
            async with asyncio.timeout(4):
                while True:
                    frame = await tracks["video"].recv()
                    if abs(bytes(frame.planes[0])[100] - luma) <= 5:
                        return

        await asyncio.gather(sees(alex, 70), sees(bo, 140))


if __name__ == "__main__":
    unittest.main()
