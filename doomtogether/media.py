import asyncio
import logging
import os
import subprocess
from fractions import Fraction

from aiortc import MediaStreamTrack
from aiortc.contrib.media import MediaRelay
from aiortc.mediastreams import MediaStreamError
from av import AudioFrame, VideoFrame

from feeds import HEIGHT as DESKTOP_HEIGHT, WIDTH as DESKTOP_WIDTH, spawn, stop_process

WIDTH = 448
HEIGHT = 800
VIDEO_RATE = 15
AUDIO_RATE = 48000
AUDIO_SAMPLES = 960


class Video(MediaStreamTrack):
    kind = "video"

    def __init__(self, capture):
        super().__init__()
        self.capture = capture
        self.started = None
        self.timestamp = -1

    async def recv(self):
        if self.readyState != "live":
            raise MediaStreamError
        loop = asyncio.get_running_loop()
        if self.started is None:
            self.started = loop.time()
        self.timestamp = max(self.timestamp + 1, int((loop.time() - self.started) * VIDEO_RATE))
        await asyncio.sleep(max(0, self.started + self.timestamp / VIDEO_RATE - loop.time()))
        frame = VideoFrame(WIDTH, HEIGHT, "yuv420p")
        data = self.capture.video
        if data is None:
            for plane, color in zip(frame.planes, (16, 128, 128)):
                plane.update(bytes([color]) * plane.buffer_size)
        else:
            pos = 0
            for plane in frame.planes:
                end = pos + plane.buffer_size
                plane.update(data[pos:end])
                pos = end
        frame.pts = self.timestamp
        frame.time_base = Fraction(1, VIDEO_RATE)
        return frame


class Audio(MediaStreamTrack):
    kind = "audio"

    def __init__(self, capture):
        super().__init__()
        self.capture = capture
        self.started = None
        self.timestamp = -AUDIO_SAMPLES

    async def recv(self):
        if self.readyState != "live":
            raise MediaStreamError
        loop = asyncio.get_running_loop()
        if self.started is None:
            self.started = loop.time()
        elapsed = (loop.time() - self.started) * AUDIO_RATE
        self.timestamp = max(self.timestamp + AUDIO_SAMPLES, int(elapsed // AUDIO_SAMPLES) * AUDIO_SAMPLES)
        await asyncio.sleep(max(0, self.started + self.timestamp / AUDIO_RATE - loop.time()))
        try:
            data = self.capture.audio.get_nowait()
        except asyncio.QueueEmpty:
            data = bytes(AUDIO_SAMPLES * 4)
        frame = AudioFrame(format="s16", layout="stereo", samples=AUDIO_SAMPLES)
        frame.planes[0].update(data)
        frame.sample_rate = AUDIO_RATE
        frame.pts = self.timestamp
        frame.time_base = Fraction(1, AUDIO_RATE)
        return frame


class Capture:
    def __init__(self):
        self.video = None
        self.audio = asyncio.Queue(maxsize=5)
        self.relay = MediaRelay()
        self.tracks = (Video(self), Audio(self))
        self.tasks = []
        self.ready = asyncio.Event()
        self.failed = asyncio.Event()

    def subscribe(self):
        return [self.relay.subscribe(track, buffered=False) for track in self.tracks]

    async def pump(self, command, size, audio=False, env=None):
        process = None
        try:
            process = await spawn("ffmpeg", "-nostdin", "-loglevel", "error", *command,
                                  stdout=subprocess.PIPE, env=env)
            while True:
                data = await process.stdout.readexactly(size)
                if audio:
                    if self.audio.full():
                        self.audio.get_nowait()
                    self.audio.put_nowait(data)
                else:
                    self.video = data
                    self.ready.set()
        except (OSError, asyncio.IncompleteReadError):
            logging.warning("%s capture stopped", "Audio" if audio else "Video")
            if not audio:
                self.video = None
                self.failed.set()
                self.ready.set()
        finally:
            await stop_process(process)

    async def show(self, feed):
        await self.clear()
        video = ("-f", "x11grab", "-framerate", str(VIDEO_RATE), "-video_size", f"{DESKTOP_WIDTH}x{DESKTOP_HEIGHT}",
                 "-i", feed.display,
                 "-an", "-vf", f"scale={WIDTH}:{HEIGHT}", "-pix_fmt", "yuv420p",
                 "-threads", "1", "-f", "rawvideo", "pipe:1")
        audio = ("-f", "pulse", "-probesize", "32", "-analyzeduration", "0", "-fragment_size", str(AUDIO_SAMPLES * 4),
                 "-i", feed.sink + ".monitor", "-vn", "-ar", str(AUDIO_RATE),
                 "-ac", "2", "-f", "s16le", "pipe:1")
        self.tasks = [
            asyncio.create_task(self.pump(video, WIDTH * HEIGHT * 3 // 2,
                                          env=dict(os.environ, XAUTHORITY=str(feed.xauthority)))),
        ]
        if feed.module is not None:
            self.tasks.append(asyncio.create_task(self.pump(audio, AUDIO_SAMPLES * 4, audio=True)))
        try:
            await asyncio.wait_for(self.ready.wait(), 5)
            if self.failed.is_set():
                raise RuntimeError("The screen stream could not start.")
        except (asyncio.TimeoutError, RuntimeError) as exc:
            await self.clear()
            raise RuntimeError("The screen stream could not start.") from exc

    async def clear(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks.clear()
        self.video = None
        self.audio = asyncio.Queue(maxsize=5)
        self.ready.clear()
        self.failed.clear()

    async def close(self):
        await self.clear()
        for track in self.tracks:
            track.stop()
