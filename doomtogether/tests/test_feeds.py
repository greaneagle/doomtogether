import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from feeds import BrowserFeed, FeedError


class BrowserAudioTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        runtime = Path(directory.name)
        self.display = MagicMock(returncode=0)
        self.display.stdout.readline = AsyncMock(return_value=b"4\n")
        self.page = MagicMock()
        self.page.bring_to_front = AsyncMock()
        self.page.goto = AsyncMock(return_value=MagicMock(status=200))
        context = MagicMock(pages=[self.page], close=AsyncMock())
        self.launch = AsyncMock(return_value=context)
        chromium = MagicMock(launch_persistent_context=self.launch)
        self.feed = BrowserFeed({"id": "test", "provider": "youtube"}, runtime, chromium)
        self.commands = []

        async def output(*args):
            self.commands.append(args[0])
            if args[0] == "pactl":
                raise FeedError("Audio server unavailable.")

        self.enterContext(patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(runtime)}))
        self.enterContext(patch("feeds.spawn", AsyncMock(return_value=self.display)))
        self.enterContext(patch("feeds.output", output))
        self.addAsyncCleanup(self.feed.close)

    async def test_signin_opens_without_audio_service(self):
        await self.feed.open_login()
        self.page.goto.assert_awaited_once()
        self.assertNotIn("pactl", self.commands)

    async def test_feed_can_play_video_after_audio_setup_fails(self):
        with self.assertLogs(level="WARNING"):
            await self.feed.start()
        self.assertIn("pactl", self.commands)
        self.assertIsNone(self.feed.module)
        self.assertIn("--mute-audio", self.launch.await_args.kwargs["args"])


if __name__ == "__main__":
    unittest.main()
