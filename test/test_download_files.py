from __future__ import annotations

import asyncio
import io
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("TG_API_ID", "1")
os.environ.setdefault("TG_API_HASH", "test")

from bot import downloads
from bot.handlers import commands
from config import settings


class Response(io.BytesIO):
    def __init__(self, payload, length=None):
        super().__init__(payload)
        self.headers = {"Content-Type": "video/mp4"}
        if length is not None:
            self.headers["Content-Length"] = str(length)

    def geturl(self):
        return "https://example.test/sample.mp4"


class FileTransferTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)

    def test_url_limit_and_truncation_do_not_damage_existing_files(self):
        original = self.directory / "sample.mp4"
        original.write_bytes(b"original")
        for payload, length, error in [
            (b"small", 2 * 1024 * 1024, "超出限制"),
            (b"x" * (1024 * 1024 + 1), None, "超出大小限制"),
            (b"truncated", 1024, "下载不完整"),
        ]:
            with self.subTest(length=length), patch.object(settings, "download_max_size_mb", 1):
                response = Response(payload, length)
                with patch.object(downloads, "urlopen", return_value=response):
                    with self.assertRaisesRegex(ValueError, error):
                        downloads.download_media_url(response.geturl(), self.directory)
                self.assertEqual(original.read_bytes(), b"original")
                self.assertEqual(list(self.directory.iterdir()), [original])

    def test_html_or_empty_responses_are_not_counted_as_media(self):
        page = Response(b"<html>Login</html>")
        page.headers["Content-Type"] = "text/html; charset=utf-8"
        with patch.object(downloads, "urlopen", return_value=page):
            self.assertIsNone(downloads.download_media_url(page.geturl(), self.directory))
        for length in (None, 0):
            response = Response(b"", length)
            with patch.object(downloads, "urlopen", return_value=response):
                with self.assertRaisesRegex(ValueError, "空文件"):
                    downloads.download_media_url(response.geturl(), self.directory)
        self.assertEqual(list(self.directory.iterdir()), [])

    async def test_overlapping_telegram_files_do_not_share_preallocated_path(self):
        allocated = asyncio.Event()
        release = asyncio.Event()
        final = self.directory / "video.mp4"

        async def parallel(msg, directory, progress, target_path):
            target_path.write_bytes(bytes(100))
            if msg.id == 1:
                allocated.set()
                await release.wait()
            target_path.write_bytes(bytes([msg.id]) * 100)
            return str(target_path)

        document = SimpleNamespace(size=100, attributes=[commands.DocumentAttributeFilename(final.name)])
        media = SimpleNamespace(document=document)
        with patch.object(commands, "_download_media_parallel", parallel):
            task = asyncio.create_task(commands._download_telegram_media(
                SimpleNamespace(id=1, chat_id=23, media=media), self.directory,
            ))
            try:
                await asyncio.wait_for(allocated.wait(), timeout=2)
                self.assertFalse(final.exists())
                second = await commands._download_telegram_media(
                    SimpleNamespace(id=2, chat_id=23, media=media), self.directory,
                )
            finally:
                release.set()
                first = await task
        self.assertNotEqual(first, second)
        self.assertEqual(Path(first).read_bytes(), bytes([1]) * 100)
        self.assertEqual(Path(second).read_bytes(), bytes([2]) * 100)
        self.assertEqual(len(list(self.directory.iterdir())), 2)

    async def test_cancelled_or_truncated_telegram_media_leaves_no_partial_file(self):
        started = asyncio.Event()

        async def transfer(file, progress_callback):
            Path(file).write_bytes(b"x")
            started.set()
            if not progress_callback:
                await asyncio.Event().wait()
            return file

        msg = SimpleNamespace(
            id=14, chat_id=42, download_media=transfer,
            media=SimpleNamespace(document=SimpleNamespace(size=42, mime_type="video/mp4")),
        )
        task = asyncio.create_task(commands._download_telegram_media(msg, self.directory))
        await asyncio.wait_for(started.wait(), timeout=2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(list(self.directory.iterdir()), [])
        with self.assertRaisesRegex(ValueError, "下载不完整"):
            await commands._download_telegram_media(msg, self.directory, commands.DownloadProgress(None, "test"))
        self.assertEqual(list(self.directory.iterdir()), [])

    async def test_thread_cancellation_waits_for_worker_to_release_files(self):
        started = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()

        def work():
            loop.call_soon_threadsafe(started.set)
            release.wait(timeout=5)

        task = asyncio.create_task(downloads.run_transfer_thread(work))
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            task.cancel()
            await asyncio.sleep(0)
            self.assertFalse(task.done())
        finally:
            release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task

    def test_progressive_photo_size_includes_full_resolution(self):
        photo = SimpleNamespace(sizes=[SimpleNamespace(size=200), SimpleNamespace(sizes=[400, 600, 1200])])
        msg = SimpleNamespace(media=SimpleNamespace(photo=photo))
        self.assertEqual(downloads._message_media_size(msg), 1200)

    async def test_parallel_workers_are_bounded_and_close_every_chunk(self):
        data = bytes(range(251)) * 5000
        document = SimpleNamespace(size=len(data), mime_type="video/mp4")
        msg = SimpleNamespace(id=15, chat_id=42, media=commands.MessageMediaDocument(document=document))
        active = peak = 0
        closed = []

        class Stream:
            def __init__(self, offset, size):
                self.offset = offset
                self.size = size

            async def __aiter__(self):
                nonlocal active, peak
                active += 1
                peak = max(active, peak)
                await asyncio.sleep(0)
                yield data[self.offset:self.offset + self.size]

            async def close(self):
                nonlocal active
                active -= 1
                closed.append(self.offset)

        class Client:
            def iter_download(self, media, *, offset, request_size, **kwargs):
                return Stream(offset, request_size)

        with patch.object(commands.userbot, "_client", Client()), patch.multiple(
            settings, download_threads=3, download_part_size_kb=65,
        ):
            result = await commands._download_telegram_media(msg, self.directory)
        self.assertEqual(Path(result).read_bytes(), data)
        self.assertEqual((peak, active), (3, 0))
        self.assertEqual(sorted(closed), list(range(0, len(data), 64 * 1024)))

    async def test_bad_parallel_chunk_falls_back_without_reusing_partial_data(self):
        data = b"x" * (1024 * 1024)
        document = SimpleNamespace(size=len(data), mime_type="video/mp4")

        async def transfer(file, progress_callback):
            Path(file).write_bytes(data)
            return file

        class Client:
            async def iter_download(self, *args, **kwargs):
                yield b"short chunk"

        msg = SimpleNamespace(
            id=15, chat_id=42, download_media=transfer, media=commands.MessageMediaDocument(document=document),
        )
        with patch.object(commands.userbot, "_client", Client()), patch.object(settings, "download_threads", 2):
            result = await commands._download_telegram_media(msg, self.directory)
        self.assertEqual(Path(result).read_bytes(), data)
        self.assertEqual(list(self.directory.iterdir()), [Path(result)])
