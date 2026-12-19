from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("TG_API_ID", "1")
os.environ.setdefault("TG_API_HASH", "test")

from fastapi import HTTPException
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.models import DownloadSettingsIn
from api.routes import downloads as api
from api.routes.settings import update_download_config
from bot import downloads
from bot.handlers import commands
from database import crud, engine as db
from database.models import Base, MediaDownload, _now_cst


def message(index):
    return SimpleNamespace(id=index, chat_id=42, media=SimpleNamespace(photo=SimpleNamespace()))


class DownloadQueueTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        engine = create_async_engine(f"sqlite+aiosqlite:///{self.directory / 'queue.db'}")
        self.addAsyncCleanup(engine.dispose)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        for module in (db, api, commands):
            replacement = patch.object(module, "async_session", self.sessions)
            replacement.start()
            self.addCleanup(replacement.stop)
        await downloads.save_download_settings(downloads.DownloadSettings(
            max_concurrent=2, local_path=str(self.directory),
        ))

    async def records(self, status=None):
        return await api.list_downloads(status=status, limit=100, offset=0)

    async def wait_for_stats(self, **expected):
        async def poll():
            while True:
                stats = await api.download_stats()
                if all(getattr(stats, key) == value for key, value in expected.items()):
                    return stats
                await asyncio.sleep(0.01)
        return await asyncio.wait_for(poll(), timeout=5)

    async def test_command_reaction_http_and_retry_share_slots_through_save(self):
        release = asyncio.Event()
        both_saving = asyncio.Event()
        active, peak = set(), 0
        seen = []

        async def transfer(record, msg, directory, progress, files):
            nonlocal peak
            active.add(record.id)
            seen.append((record.source_type, record.trigger_type, record.retry_count))
            peak = max(peak, len(active))
            path = directory / f"{record.id}.mp4"
            path.write_bytes(b"data")
            return str(path)

        async def save(path, progress):
            await progress.reset("保存", 4, stage="uploading")
            if len(active) == 2:
                both_saving.set()
            await release.wait()
            active.remove(progress.download_id)
            return downloads.FinalizeResult(path, target_type="local")

        failed = await downloads.create_media_download_record("http_url", "command", status="failed")
        with patch.object(commands, "_download_source", transfer), patch.object(commands, "finalize_download", save):
            tasks = [
                asyncio.create_task(commands._download_and_finish_telegram_messages(
                    [message(1), message(2), message(3)], self.directory, "command",
                )),
                asyncio.create_task(commands._download_and_finish_telegram_messages(
                    [message(4)], self.directory, "reaction",
                )),
                asyncio.create_task(commands._download_batch(
                    [dict(source_type="http_url", trigger_type="command")], self.directory, None,
                )),
            ]
            try:
                await api.retry_download(failed.id)
                await asyncio.wait_for(both_saving.wait(), timeout=5)
                stats = await self.wait_for_stats(queued=4, running=2, uploading=2)
                self.assertEqual((stats.downloading, stats.max_concurrent), (0, 2))
                self.assertTrue(all(row.started_at is None for row in await self.records("queued")))
                self.assertEqual(len(await self.records("uploading")), 2)
            finally:
                release.set()
                await asyncio.gather(*tasks, *downloads._retry_tasks)
        self.assertEqual(peak, 2)
        self.assertEqual(len(seen), 6)
        self.assertIn(("http_url", "command", 1), seen)
        self.assertIn(("telegram_media", "reaction", 0), seen)
        stats = await api.download_stats()
        self.assertEqual((stats.running, stats.queued, stats.completed, stats.completed_bytes), (0, 0, 6, 24))
        self.assertTrue(all(row.speed_bps == 0 and not row.stage for row in await self.records()))

    async def test_concurrent_retries_only_enqueue_once(self):
        item = await downloads.create_media_download_record("http_url", "command", status="failed")
        with patch.object(api, "spawn_media_download_retry") as spawn:
            results = await asyncio.gather(*(api.retry_download(item.id) for _ in range(8)), return_exceptions=True)
            self.assertEqual(sum(isinstance(r, HTTPException) and r.status_code == 409 for r in results), 7)
            spawn.assert_called_once_with(item.id, 1)
            row = (await self.records())[0]
            self.assertEqual((row.retry_count, row.status), (1, "queued"))
            await downloads.mark_media_download_running(item.id, attempt=1)
            with self.assertRaises(HTTPException) as conflict:
                await api.retry_download(item.id)
            self.assertEqual(conflict.exception.status_code, 409)
            with self.assertRaises(HTTPException) as missing:
                await api.retry_download(9999)
            self.assertEqual(missing.exception.status_code, 404)
            self.assertEqual(spawn.call_count, 1)

    async def test_instant_retry_ignores_overlapping_requests_and_stale_pages(self):
        item = await downloads.create_media_download_record("http_url", "command", status="failed")
        path = self.directory / "cached.mp4"
        path.write_bytes(b"cached")
        with patch.object(commands, "_download_source", return_value=str(path)) as transfer:
            results = await asyncio.gather(*(api.retry_download(item.id) for _ in range(20)), return_exceptions=True)
            await asyncio.gather(*downloads._retry_tasks)
            self.assertEqual(sum(isinstance(r, HTTPException) and r.status_code == 409 for r in results), 19)
            row = (await self.records())[0]
            self.assertEqual((row.retry_count, row.status), (1, "completed"))
            with self.assertRaises(HTTPException) as stale:
                await api.retry_download(item.id, retry_count=0)
            self.assertEqual(stale.exception.status_code, 409)
            transfer.assert_awaited_once()
            await api.retry_download(item.id, retry_count=1)
            await asyncio.gather(*downloads._retry_tasks)
            self.assertEqual(transfer.await_count, 2)
            stats = await api.download_stats()
            self.assertEqual((stats.total, stats.completed, stats.completed_bytes), (1, 1, 6))

    async def test_cancellation_during_enqueue_only_fails_own_batch(self):
        other = await downloads.create_media_download_record("http_url", "command", status="queued")
        committed, release = asyncio.Event(), asyncio.Event()

        async def enqueue(sources):
            records = await downloads.queue_media_downloads(sources)
            committed.set()
            await release.wait()
            return records

        with patch.object(commands, "queue_media_downloads", enqueue):
            batch = asyncio.create_task(commands._download_and_finish_telegram_messages(
                [message(7), message(8)], self.directory, "command",
            ))
            await asyncio.wait_for(committed.wait(), timeout=2)
            batch.cancel()
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await batch
        self.assertEqual([row.id for row in await self.records("queued")], [other.id])
        self.assertEqual(len(await self.records("failed")), 2)

    async def test_cancelled_retry_request_still_dispatches_committed_retry(self):
        item = await downloads.create_media_download_record("http_url", "command", status="failed")
        committed, release = asyncio.Event(), asyncio.Event()

        async def enqueue(download_id, retry_count):
            record = await downloads.queue_media_download_retry(download_id, retry_count)
            committed.set()
            await release.wait()
            return record

        with patch.object(api, "queue_media_download_retry", enqueue), patch.object(api, "spawn_media_download_retry") as spawn:
            request = asyncio.create_task(api.retry_download(item.id))
            await asyncio.wait_for(committed.wait(), timeout=2)
            request.cancel()
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await request
            spawn.assert_called_once_with(item.id, 1)

    async def test_stats_split_directions_and_ignore_stale_progress(self):
        items = [await downloads.create_media_download_record("http_url", "command") for _ in range(3)]
        async with self.sessions() as session:
            await crud.update_media_download_progress(session, items[0].id, 40, 100, 23, "downloading")
            await crud.update_media_download_progress(session, items[1].id, 50, 100, 41, "uploading")
            await crud.update_media_download_progress(session, items[2].id, 20, 100, 500, "downloading")
            await session.execute(update(MediaDownload).where(MediaDownload.id == items[2].id).values(
                updated_at=_now_cst() - timedelta(minutes=1),
            ))
            await session.commit()
        stats = await api.download_stats()
        self.assertEqual((stats.total, stats.running, stats.downloading, stats.uploading), (3, 3, 2, 1))
        self.assertEqual((stats.download_speed_bps, stats.upload_speed_bps, stats.total_speed_bps), (23, 41, 64))
        self.assertEqual([r.speed_bps for r in await self.records("downloading")], [0, 23])
        page = await api.download_overview(status="downloading", limit=1, offset=0)
        self.assertEqual(page.stats, stats)
        self.assertEqual([(row.id, row.speed_bps) for row in page.items], [(items[2].id, 0)])
        page = await api.download_overview(status="downloading", limit=1, offset=1)
        self.assertEqual([(row.id, row.speed_bps) for row in page.items], [(items[0].id, 23)])
        empty = await api.download_overview(status="failed", limit=50, offset=0)
        self.assertEqual(empty.items, [])
        self.assertEqual(empty.stats, stats)
        self.assertEqual(await downloads.fail_stale_media_downloads(), 3)
        stats = await api.download_stats()
        self.assertEqual((stats.failed, stats.running, stats.total_speed_bps), (3, 0, 0))

    async def test_old_attempt_and_late_download_progress_cannot_overwrite_upload(self):
        item = await downloads.create_media_download_record("http_url", "command", status="failed")
        await downloads.queue_media_download_retry(item.id)
        self.assertIsNone(await downloads.mark_media_download_running(item.id, attempt=0))
        await downloads.mark_media_download_running(item.id, attempt=1)
        self.assertIsNone(await downloads.mark_media_download_running(item.id, attempt=1))
        async with self.sessions() as session:
            await crud.update_media_download_progress(session, item.id, 20, 100, 5, "uploading", 1)
            await crud.update_media_download_progress(session, item.id, 80, 100, 40, "downloading", 1)
            await crud.update_media_download_progress(session, item.id, 90, 100, 50, "uploading", 0)
        await downloads.mark_media_download_failed(item.id, "old", attempt=0)
        row = (await self.records())[0]
        self.assertEqual((row.status, row.stage, row.downloaded_bytes, row.speed_bps), ("running", "uploading", 20, 5))

    async def test_resize_while_running_and_cancel_queued_and_active_tasks(self):
        release = asyncio.Event()

        async def transfer(*args):
            await release.wait()
            raise ValueError("simulated failure")

        with patch.object(commands, "_download_source", transfer):
            batch = asyncio.create_task(commands._download_and_finish_telegram_messages(
                [message(i) for i in range(5)], self.directory, "reaction",
            ))
            try:
                await self.wait_for_stats(running=2, queued=3)
                await update_download_config(DownloadSettingsIn(max_concurrent=3))
                await self.wait_for_stats(running=3, queued=2, max_concurrent=3)
                await update_download_config(DownloadSettingsIn(max_concurrent=1))
                await self.wait_for_stats(running=3, queued=2, max_concurrent=1)
                await update_download_config(DownloadSettingsIn())
                self.assertEqual((await downloads.get_download_settings()).max_concurrent, 1)
            finally:
                batch.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await batch
            await self.wait_for_stats(running=0, queued=0, failed=5)
            self.assertEqual((await downloads.get_download_limiter()).active, 0)
            release.set()
            targets, errors = await commands._download_and_finish_telegram_messages(
                [message(10)], self.directory, "reaction",
            )
            self.assertEqual((len(targets), len(errors)), (0, 1))
            await self.wait_for_stats(failed=6, running=0, queued=0)
