"""
Self-command handlers.
The user can send commands to themselves (Saved Messages) or
in any chat prefixed with '.' to control the bot.
"""
from __future__ import annotations

import asyncio
import re
import time
from contextlib import AsyncExitStack, ExitStack
from datetime import datetime, timezone, timedelta
from pathlib import Path

from loguru import logger
from telethon import events
from telethon.tl.types import (
    DocumentAttributeFilename as DocumentAttributeFilename,
    MessageMediaDocument,
    MessageMediaPhoto,
)

from bot.client import userbot
from bot import group_cache
from bot import scheduler as sched_service
from bot.downloads import (
    FinalizeResult as FinalizeResult,
    download_media_url,
    extract_message_urls,
    finalize_download,
    finish_on_cancel,
    get_download_dir,
    get_download_limiter,
    mark_media_download_completed,
    mark_media_download_failed,
    mark_media_download_running,
    _existing_file_matches,
    _is_auto_named,
    _message_media_filename,
    _message_media_size,
    _source_chat_ref,
    queue_media_downloads,
    parse_telegram_message_link,
    partial_download_path,
    reserve_download_path,
    run_transfer_thread,
    telegram_source_url,
)
from config import settings
from database.engine import async_session
from database import crud

TZ_CST = timezone(timedelta(hours=8))
MIN_PARALLEL_DOWNLOAD_SIZE = 1024 * 1024
PROGRESS_UPDATE_INTERVAL = 10.0
PROGRESS_FORCE_UPDATE_INTERVAL = 5.0
PROGRESS_DB_WRITE_INTERVAL = 1.5
MEDIA_GROUP_SCAN_LIMIT = 20


def _format_bytes(value: int | float | None) -> str:
    if value is None:
        return "未知"
    size = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(size)} {unit}"
            return f"{size:.2f} {unit}"
        size /= 1024
    return f"{size:.2f} TB"


class DownloadProgress:
    def __init__(self, event: events.NewMessage.Event | None, label: str, total: int | None = None) -> None:
        self.event = event
        self.label = label
        self.total = total
        self.current = 0
        self.started_at = time.monotonic()
        self.last_update_at = 0.0
        self.flood_wait_until = 0.0
        self.last_text = ""
        self.pending_update: asyncio.Task | None = None
        self.lock = asyncio.Lock()
        self.loop = asyncio.get_running_loop()
        # Web 端实时进度落库：与 Telegram 消息编辑独立节流
        self.download_id: int | None = None
        self.attempt = 0
        self.stage = "downloading"
        self.last_db_write_at = 0.0
        self.db_task: asyncio.Task | None = None
        self.db_timer: asyncio.TimerHandle | None = None
        self.pending_write = None
        self.sample_time = self.started_at
        self.sample_bytes = 0
        self.speed = 0.0
        self.parent: DownloadProgress | None = None
        self.files: list[DownloadProgress] = []
        self.done = False

    def bind_record(self, download_id: int | None, stage: str = "downloading", attempt: int = 0) -> None:
        """Attach a media_downloads row so progress is mirrored to the web console."""
        self.download_id = download_id
        self.attempt = attempt
        self.stage = stage
        self.last_db_write_at = 0.0
        self.started_at = self.sample_time = time.monotonic()

    def _speed(self) -> float:
        now = time.monotonic()
        elapsed = now - self.sample_time
        if elapsed >= 0.5:
            self.speed = max(0, self.current - self.sample_bytes) / elapsed
            self.sample_time = now
            self.sample_bytes = self.current
        return self.speed

    def _request_db_write(self, force: bool = False) -> None:
        if not self.download_id or self.done:
            return
        now = time.monotonic()
        delay = self.last_db_write_at + PROGRESS_DB_WRITE_INTERVAL - now
        if not force and delay > 0:
            if not self.db_timer:
                self.db_timer = self.loop.call_later(delay, self._request_db_write, True)
            return
        if self.db_timer:
            self.db_timer.cancel()
            self.db_timer = None
        self.last_db_write_at = now
        self.pending_write = (
            self.download_id, self.current, self.total or 0, int(self._speed()), self.stage, self.attempt,
        )
        if not self.db_task or self.db_task.done():
            self.db_task = self.loop.create_task(self._flush_progress())

    async def _flush_progress(self) -> None:
        while self.pending_write:
            values, self.pending_write = self.pending_write, None
            await self._write_progress(*values)

    @staticmethod
    async def _write_progress(download_id: int, downloaded: int, total: int, speed: int, stage: str, attempt: int) -> None:
        try:
            async with async_session() as session:
                await crud.update_media_download_progress(session, download_id, downloaded, total, speed, stage, attempt)
        except Exception as e:
            logger.debug("[Download] Failed to persist progress id={}: {}", download_id, e)

    async def start(self) -> None:
        await self.update(force=True)

    def telethon_callback(self, current: int, total: int) -> None:
        self.current = int(current or 0)
        if total:
            self.total = int(total)
        self._request_update()

    def thread_callback(self, current: int, total: int | None = None) -> None:
        self.loop.call_soon_threadsafe(self._schedule_update, int(current or 0), total)

    def thread_reset(self, label: str | None = None, total: int | None = None) -> None:
        self.loop.call_soon_threadsafe(self._schedule_reset, label, total)

    def _schedule_update(self, current: int, total: int | None) -> None:
        if self.done:
            return
        self.current = current
        if total:
            self.total = int(total)
        self._request_update()

    def _schedule_reset(self, label: str | None, total: int | None) -> None:
        self._reset(label, total)
        self._request_update()

    async def add(self, delta: int) -> None:
        self.current += int(delta or 0)
        self._request_update()

    def _reset(self, label: str | None, total: int | None, stage: str | None = None) -> None:
        if label:
            self.label = label
        if stage:
            self.stage = stage
        self.total = total
        self.current = 0
        self.started_at = self.sample_time = time.monotonic()
        self.sample_bytes = 0
        self.speed = 0.0
        self.last_text = ""
        self._request_db_write(force=True)

    async def reset(self, label: str | None = None, total: int | None = None, stage: str | None = None) -> None:
        self._reset(label, total, stage)
        if self.parent:
            self.parent._request_update()
        await self.update(force=True)

    def _request_update(self) -> None:
        self._request_db_write()
        if self.parent:
            self.parent._request_update()
        if self.event is None or self.done:
            return
        now = time.monotonic()
        if now < self.flood_wait_until:
            return
        if now - self.last_update_at < PROGRESS_UPDATE_INTERVAL:
            return
        if self.pending_update and not self.pending_update.done():
            return
        self.pending_update = self.loop.create_task(self.update())

    async def update(self, force: bool = False) -> None:
        if self.event is None:
            return
        now = time.monotonic()
        if now < self.flood_wait_until:
            return
        min_interval = PROGRESS_FORCE_UPDATE_INTERVAL if force else PROGRESS_UPDATE_INTERVAL
        if self.last_update_at and now - self.last_update_at < min_interval:
            return

        async with self.lock:
            now = time.monotonic()
            if now < self.flood_wait_until:
                return
            min_interval = PROGRESS_FORCE_UPDATE_INTERVAL if force else PROGRESS_UPDATE_INTERVAL
            if self.last_update_at and now - self.last_update_at < min_interval:
                return

            text = self._render(self._speed())
            if text == self.last_text:
                return
            try:
                await self.event.edit(text)
                self.last_update_at = now
                self.last_text = text
            except Exception as e:
                wait_seconds = self._flood_wait_seconds(e)
                if wait_seconds:
                    self.flood_wait_until = time.monotonic() + wait_seconds
                    logger.warning("[Download] Progress update paused for {}s: {}", wait_seconds, e)
                    return
                logger.debug("[Download] Failed to update progress: {}", e)

    async def close(self) -> None:
        self.done = True
        if self.db_timer:
            self.db_timer.cancel()
        if self.db_task:
            await self.db_task
        if self.pending_update:
            await self.pending_update

    @staticmethod
    def _flood_wait_seconds(error: Exception) -> int | None:
        seconds = getattr(error, "seconds", None)
        if isinstance(seconds, int) and seconds > 0:
            return seconds
        match = re.search(r"A wait of (\d+) seconds is required", str(error))
        if match:
            return int(match.group(1))
        return None

    def _render(self, speed: float) -> str:
        if self.files:
            if len(self.files) == 1 and not self.files[0].done:
                file = self.files[0]
                return file._render(file._speed())
            completed = sum(file.done for file in self.files)
            lines = [f"已处理 {completed}/{len(self.files)} 个资源"]
            for index, file in enumerate(self.files, 1):
                if file.download_id and not file.done:
                    stage = "上传" if file.stage == "uploading" else "下载"
                    size = f"{_format_bytes(file.current)} / {_format_bytes(file.total)}"
                    lines.append(f"#{index} {stage} {size} · {_format_bytes(file._speed())}/s")
            return "\n".join(lines)
        if self.total:
            percent = min(self.current / self.total * 100, 100)
            return (
                f"{self.label}\n"
                f"进度: {percent:.1f}% ({_format_bytes(self.current)} / {_format_bytes(self.total)})\n"
                f"速度: {_format_bytes(speed)}/s"
            )
        return (
            f"{self.label}\n"
            f"已下载: {_format_bytes(self.current)}\n"
            f"速度: {_format_bytes(speed)}/s"
        )


def _get_topic_id(event: events.NewMessage.Event) -> int:
    """Extract forum topic ID from the outgoing command event."""
    reply_to = getattr(event.message, "reply_to", None)
    if reply_to and getattr(reply_to, "forum_topic", False):
        return reply_to.reply_to_top_id or reply_to.reply_to_msg_id or 0
    return 0


async def _reply(event, text: str) -> None:
    """Edit the outgoing command message, then schedule auto-delete if configured."""
    try:
        await event.edit(text)
    except Exception as e:
        logger.warning("[Download] Failed to edit command reply, sending fallback message: {}", e)
        await userbot.send_message(event.chat_id, text)
        return
    sec = settings.cmd_delete_after
    if sec and sec > 0:
        loop = asyncio.get_running_loop()
        chat_id, msg_id = event.chat_id, event.id
        loop.call_later(
            sec,
            lambda: loop.create_task(_do_delete(event, chat_id, msg_id, sec)),
        )


async def _do_delete(event, chat_id: int, msg_id: int, delay: int) -> None:
    try:
        await event.delete()
        logger.debug("[CmdDel] Deleted cmd msg {} in chat {} (after {}s)", msg_id, chat_id, delay)
    except Exception as e:
        logger.warning("[CmdDel] Failed to delete cmd msg {} in {}: {}", msg_id, chat_id, e)


def _parallel_target_file_path(download_dir: Path, message) -> Path:
    return download_dir / _message_media_filename(message)


def _normalize_part_size(value: int) -> int:
    part_size = max(32 * 1024, min(value, 512 * 1024))
    return (part_size // 4096) * 4096


async def _write_chunk(path: Path, offset: int, data: bytes) -> None:
    def write() -> None:
        with path.open("r+b") as f:
            f.seek(offset)
            f.write(data)

    await run_transfer_thread(write)


async def _download_media_parallel(
    message,
    download_dir: Path,
    progress: DownloadProgress | None = None,
    target_path: Path | None = None,
) -> str | None:
    media = getattr(message, "media", None)
    if not isinstance(media, (MessageMediaDocument, MessageMediaPhoto)):
        return None
    if getattr(getattr(media, "photo", None), "video_sizes", None):
        return None

    file_size = _message_media_size(message)
    if not file_size or file_size < MIN_PARALLEL_DOWNLOAD_SIZE:
        return None
    if progress:
        progress.total = file_size

    threads = max(1, int(settings.download_threads or 1))
    if threads <= 1:
        return None

    request_size = _normalize_part_size(int(settings.download_part_size_kb or 512) * 1024)
    if progress:
        progress.label = f"{progress.label}（{threads} 线程）"
    if target_path is None:
        target_path = _parallel_target_file_path(download_dir, message)

    def allocate() -> None:
        with target_path.open("wb") as f:
            f.truncate(file_size)

    await run_transfer_thread(allocate)

    # 所有 worker 在同一事件循环中取下一个偏移量，无需为大文件预建整条队列。
    parts = range(0, file_size, request_size)
    offsets = iter(parts)

    async def worker() -> None:
        for offset in offsets:
            expected = min(request_size, file_size - offset)
            stream = userbot.client.iter_download(
                media, offset=offset, limit=1, request_size=request_size, chunk_size=request_size,
            )
            try:
                data = b"".join([chunk async for chunk in stream])
            finally:
                # limit=1 在整块结束时不会触发 Telethon 的 EOF 清理。
                close = getattr(stream, "close", None) or getattr(stream, "aclose", None)
                if close:
                    await close()
            if len(data) != expected:
                raise RuntimeError(f"chunk size mismatch at {offset}: expected {expected}, got {len(data)}")
            await _write_chunk(target_path, offset, data)
            if progress:
                await progress.add(len(data))

    workers = [asyncio.create_task(worker()) for _ in range(min(threads, len(parts)))]
    try:
        await asyncio.gather(*workers)
    except asyncio.CancelledError:
        await asyncio.gather(*workers, return_exceptions=True)
        target_path.unlink(missing_ok=True)
        raise
    except Exception:
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        target_path.unlink(missing_ok=True)
        raise

    logger.info(
        "[Download] Parallel Telegram media saved msg={} size={} threads={} part={} -> {}",
        message.id, file_size, threads, request_size, target_path,
    )
    return str(target_path)


async def _download_telegram_media(
    message,
    download_dir: Path,
    progress: DownloadProgress | None = None,
    files: AsyncExitStack | None = None,
) -> str | None:
    expected_size = _message_media_size(message)
    filename = _message_media_filename(message)
    with ExitStack() as local:
        target = (files or local).enter_context(reserve_download_path(
            download_dir / filename, expected_size, auto_named=_is_auto_named(filename, message),
        ))
        if _existing_file_matches(target, expected_size):
            logger.info("[Download] Local Telegram media exists, skip download: {}", target)
            return str(target)

        with partial_download_path(download_dir) as temp:
            try:
                file_path = await _download_media_parallel(message, download_dir, progress, target_path=temp)
            except Exception as e:
                logger.warning("[Download] Parallel download failed msg={}: {}, falling back", message.id, e)
                file_path = None

            if not file_path:
                if progress:
                    await progress.reset("正在下载 Telegram 媒体资源（兼容模式）", expected_size)
                file_path = await message.download_media(
                    file=str(temp),
                    progress_callback=progress.telethon_callback if progress else None,
                )
            if not file_path or Path(file_path) != temp:
                return file_path
            if not _existing_file_matches(temp, expected_size):
                raise ValueError(f"Telegram 下载不完整，预期 {expected_size} 字节，实际 {temp.stat().st_size} 字节")
            temp.replace(target)
            return str(target)


def _is_downloadable_telegram_media(message) -> bool:
    return bool(getattr(message, "media", None) and not _is_webpage_preview_media(message))


async def _media_group_messages(message) -> list:
    if not _is_downloadable_telegram_media(message):
        return []

    grouped_id = getattr(message, "grouped_id", None)
    if not grouped_id:
        return [message]

    chat_id = getattr(message, "chat_id", None)
    if chat_id is None:
        return [message]

    min_id = max(int(message.id) - MEDIA_GROUP_SCAN_LIMIT, 0)
    max_id = int(message.id) + MEDIA_GROUP_SCAN_LIMIT
    messages = []
    async for item in userbot.client.iter_messages(chat_id, min_id=min_id, max_id=max_id, reverse=True):
        if getattr(item, "grouped_id", None) != grouped_id:
            continue
        if not _is_downloadable_telegram_media(item):
            continue
        messages.append(item)

    if not any(getattr(item, "id", None) == getattr(message, "id", None) for item in messages):
        messages.append(message)
    messages.sort(key=lambda item: int(getattr(item, "id", 0) or 0))
    return messages


async def _download_source(record, message, download_dir: Path, progress: DownloadProgress, files: AsyncExitStack) -> str:
    if record.source_type == "http_url":
        path = await run_transfer_thread(download_media_url, record.source_url, download_dir, progress, files)
        if not path:
            raise ValueError("链接资源不是可下载的媒体资源")
        return path

    if message is None:
        if record.source_type == "telegram_message_link":
            source = parse_telegram_message_link(record.source_url)
            if not source:
                raise ValueError("不是 Telegram 消息链接")
            chat, msg_id = source
        elif record.source_type == "telegram_media":
            chat, msg_id = _source_chat_ref(record.source_chat), record.source_message_id
            if chat is None or not msg_id:
                raise ValueError("缺少 Telegram 来源会话或消息 ID")
        else:
            raise ValueError(f"不支持的资源来源: {record.source_type}")
        message = await userbot.client.get_messages(chat, ids=msg_id)
        if not message or not _is_downloadable_telegram_media(message):
            raise ValueError("原消息不存在或不是媒体资源")
    path = await _download_telegram_media(message, download_dir, progress, files)
    if not path:
        raise RuntimeError("Telegram 未返回文件路径")
    return path


async def _run_media_download(
    download_id: int,
    *,
    attempt: int | None = None,
    message=None,
    download_dir: Path | None = None,
    progress: DownloadProgress | None = None,
) -> tuple[str | None, str]:
    """每个文件从排队到保存完毕只占用一个名额，所有入口共用。"""
    progress = progress or DownloadProgress(None, "Web 重试下载")
    file_path = None
    async with AsyncExitStack() as stack:
        try:
            limiter = await get_download_limiter()
            await stack.enter_async_context(limiter.slot())
            record = await finish_on_cancel(mark_media_download_running(download_id, attempt))
            if record is None:
                return None, "任务已被处理"
            attempt = record.retry_count
            progress.bind_record(record.id, attempt=attempt)
            try:
                download_dir = download_dir or await get_download_dir()
                file_path = await _download_source(record, message, download_dir, progress, stack)
                file_size = Path(file_path).stat().st_size
                target = await finalize_download(file_path, progress)
            finally:
                await finish_on_cancel(progress.close())
            await finish_on_cancel(mark_media_download_completed(
                record.id, file_path, target, file_size=file_size, attempt=attempt,
            ))
            return target, ""
        except asyncio.CancelledError:
            await mark_media_download_failed(download_id, "任务已取消，请重试", attempt)
            raise
        except Exception as e:
            await mark_media_download_failed(download_id, str(e), attempt)
            logger.warning("[Download] Failed id={}: {}", download_id, e)
            if file_path and Path(file_path).exists():
                return None, f"下载完成，但保存到目标失败: `{e}`\n本地文件: `{_display_path(file_path)}`"
            return None, f"下载失败: `{e}`"


async def _download_batch(
    sources: list[dict],
    download_dir: Path,
    progress: DownloadProgress | None,
    messages: list | None = None,
) -> tuple[list[str], list[str]]:
    # 取消可能发生在数据库已提交、协程还没拿到记录 ID 的间隙。
    enqueue = asyncio.create_task(queue_media_downloads(sources))
    tasks = []
    try:
        records = await asyncio.shield(enqueue)
        label = "正在下载 Telegram 媒体资源" if messages is not None else "正在下载链接媒体资源"
        for index, record in enumerate(records):
            file = DownloadProgress(None, label, record.total_bytes or None)
            file.parent = progress
            if progress:
                progress.files.append(file)
            tasks.append(asyncio.create_task(_run_media_download(
                record.id,
                attempt=record.retry_count,
                message=messages[index] if messages is not None else None,
                download_dir=download_dir,
                progress=file,
            )))
        results = await asyncio.gather(*tasks)
    except asyncio.CancelledError:
        # gather 已向子任务发出取消请求，再次 cancel 会中断它们写入失败状态。
        await asyncio.gather(*tasks, return_exceptions=True)
        records = await enqueue
        async with async_session() as session:
            await crud.cancel_queued_downloads(session, [record.id for record in records])
        raise
    except Exception:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    finally:
        if progress:
            if progress.pending_update:
                await progress.pending_update
            progress.files = []
    return [target for target, _ in results if target], [error for _, error in results if error]


async def _download_and_finish_telegram_messages(
    messages: list,
    download_dir: Path,
    trigger_type: str,
    progress: DownloadProgress | None = None,
) -> tuple[list[str], list[str]]:
    sources = []
    for message in messages:
        chat = str(getattr(message, "chat_id", ""))
        msg_id = int(getattr(message, "id", 0) or 0)
        sources.append(dict(
            source_type="telegram_media",
            trigger_type=trigger_type,
            source_url=telegram_source_url(chat, msg_id),
            source_chat=chat,
            source_message_id=msg_id,
            file_name=_message_media_filename(message),
            total_bytes=_message_media_size(message) or 0,
        ))
    return await _download_batch(sources, download_dir, progress, messages)


_DURATION_RE = re.compile(
    r"^(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$", re.IGNORECASE
)


def _parse_duration(s: str) -> timedelta | None:
    """Parse relative duration like '1d5h30m10s' into timedelta. Returns None on failure."""
    m = _DURATION_RE.match(s.strip())
    if not m or not any(m.groups()):
        return None
    d = int(m.group(1) or 0)
    h = int(m.group(2) or 0)
    mi = int(m.group(3) or 0)
    sec = int(m.group(4) or 0)
    return timedelta(days=d, hours=h, minutes=mi, seconds=sec)


def _display_path(path: str) -> str:
    if path.startswith(("http://", "https://")):
        return path
    try:
        return str(Path(path).resolve().relative_to(Path.cwd()))
    except ValueError:
        return str(path)


def _download_success_text(target: str) -> str:
    action = "文件已存在，上传完成" if getattr(target, "existed", False) else "下载完成"
    return f"{action}: `{_display_path(target)}`"


async def _reply_download_summary(event, targets: list[str], errors: list[str]) -> None:
    if targets and not errors:
        if len(targets) == 1:
            return await _reply(event, _download_success_text(targets[0]))
        lines = [f"下载完成，共 {len(targets)} 个资源："]
        lines.extend(f"- {_download_success_text(target)}" for target in targets)
        return await _reply(event, "\n".join(lines))

    if targets and errors:
        lines = [f"部分下载完成: {len(targets)} 成功，{len(errors)} 失败"]
        lines.extend(f"- {_download_success_text(target)}" for target in targets)
        lines.extend(f"- {error}" for error in errors[:3])
        return await _reply(event, "\n".join(lines))

    return await _reply(event, errors[0] if errors else "未找到可下载的媒体资源")


def _is_webpage_preview_media(message) -> bool:
    media = getattr(message, "media", None)
    if not media:
        return False
    return type(media).__name__ == "MessageMediaWebPage" or getattr(media, "webpage", None) is not None


def _is_admin(user_id: int) -> bool:
    return user_id in settings.admin_ids


def register_command_handlers() -> None:
    client = userbot.client

    # ── General ──────────────────────────────────────────────

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.ping$"))
    async def cmd_ping(event: events.NewMessage.Event):
        await _reply(event, "Pong!")

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.status$"))
    async def cmd_status(event: events.NewMessage.Event):
        me = await client.get_me()
        async with async_session() as session:
            groups = await crud.get_active_groups(session)
            rules = await crud.get_all_rules(session)
            schedules = await crud.get_all_schedules(session)
        text = (
            f"**Userbot 状态**\n"
            f"账号: {me.first_name} (`{me.id}`)\n"
            f"监控群组: {len(groups)}\n"
            f"关键词规则: {len(rules)}\n"
            f"定时任务: {len(schedules)}"
        )
        await _reply(event, text)

    # ── Monitor ──────────────────────────────────────────────

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.monitor add$"))
    async def cmd_monitor_add(event: events.NewMessage.Event):
        chat = await event.get_chat()
        chat_id = event.chat_id
        title = getattr(chat, "title", "Private")
        async with async_session() as session:
            try:
                await crud.add_group(session, chat_id=chat_id, title=title)
                group_cache.invalidate()
                await _reply(event, f"已开始监控: **{title}** (`{chat_id}`)")
            except crud.GroupAlreadyMonitoredError:
                await _reply(event, f"群组 `{chat_id}` 已在监控中")
            except Exception as e:
                logger.exception("[Monitor] Failed to add group chat={}", chat_id)
                await _reply(event, f"添加监控失败: `{e}`")

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.monitor remove$"))
    async def cmd_monitor_remove(event: events.NewMessage.Event):
        chat_id = event.chat_id
        async with async_session() as session:
            removed = await crud.remove_group(session, chat_id=chat_id)
        if removed:
            group_cache.invalidate()
            await _reply(event, f"已停止监控 `{chat_id}`")
        else:
            await _reply(event, "此群组未在监控列表中")

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.monitor list$"))
    async def cmd_monitor_list(event: events.NewMessage.Event):
        async with async_session() as session:
            groups = await crud.get_active_groups(session)
        if not groups:
            return await _reply(event, "暂无监控群组")
        lines = ["**监控群组列表：**"]
        for g in groups:
            lines.append(f"- `{g.chat_id}` | {g.title}")
        await _reply(event, "\n".join(lines))

    # ── Media Download ───────────────────────────────────────

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.(?:download|dl)$"))
    async def cmd_download(event: events.NewMessage.Event):
        if not event.is_reply:
            return await _reply(event, "请回复一条媒体消息或包含媒体链接的消息后发送 `.download` 或 `.dl`")

        reply = await event.get_reply_message()
        if not reply:
            return await _reply(event, "未找到被回复的消息")

        download_dir = await get_download_dir()

        urls = extract_message_urls(reply)
        has_telegram_message_link = any(parse_telegram_message_link(url) for url in urls)

        if has_telegram_message_link:
            progress = DownloadProgress(event, "正在下载 Telegram 消息链接媒体")
            await progress.start()
            errors = []
            seen_media = set()
            unique_messages = []
            telegram_links = [url for url in urls if parse_telegram_message_link(url)]
            for idx, url in enumerate(telegram_links, 1):
                target = parse_telegram_message_link(url)
                if not target:
                    continue
                chat, msg_id = target
                if progress:
                    await progress.reset(f"正在下载 Telegram 消息链接媒体 ({idx}/{len(telegram_links)})")
                try:
                    linked_msg = await userbot.client.get_messages(chat, ids=msg_id)
                except Exception as e:
                    errors.append(f"无法读取消息链接: `{e}`")
                    continue
                if not linked_msg or not _is_downloadable_telegram_media(linked_msg):
                    errors.append("消息链接对应的消息不是媒体资源")
                    continue
                group_messages = await _media_group_messages(linked_msg)
                for item in group_messages:
                    media_key = (
                        str(getattr(item, "chat_id", chat)),
                        int(getattr(item, "id", 0) or 0),
                    )
                    if media_key in seen_media:
                        continue
                    seen_media.add(media_key)
                    unique_messages.append(item)
            if unique_messages:
                targets, group_errors = await _download_and_finish_telegram_messages(
                    unique_messages,
                    download_dir,
                    "command",
                    progress,
                )
                errors.extend(group_errors)
                if targets:
                    return await _reply_download_summary(event, targets, errors)
            telegram_link_reason = errors[0] if errors else "未找到可下载的 Telegram 消息媒体"
        else:
            telegram_link_reason = ""

        telegram_error = ""
        if _is_downloadable_telegram_media(reply):
            progress = DownloadProgress(event, "正在下载 Telegram 媒体资源", _message_media_size(reply))
            await progress.start()
            group_messages = await _media_group_messages(reply)
            targets, errors = await _download_and_finish_telegram_messages(
                group_messages,
                download_dir,
                "command",
                progress,
            )
            if targets:
                return await _reply_download_summary(event, targets, errors)
            telegram_error = errors[0] if errors else "Telegram 未返回文件路径"

        if not urls:
            if telegram_error:
                return await _reply(event, f"下载失败: `{telegram_error}`")
            return await _reply(event, "被回复的消息不是媒体资源，也没有可检查的链接")

        http_urls = [url for url in urls if not parse_telegram_message_link(url)]
        if not http_urls:
            return await _reply(event, telegram_link_reason or "未找到可下载的 Telegram 消息媒体")

        progress = DownloadProgress(event, "正在下载链接媒体资源")
        await progress.start()
        sources = [
            dict(
                source_type="http_url",
                trigger_type="command",
                source_url=url,
                source_chat=str(event.chat_id),
                source_message_id=reply.id,
            )
            for url in http_urls
        ]
        targets, errors = await _download_batch(sources, download_dir, progress)
        await _reply_download_summary(event, targets, errors)

    # ── Rules ────────────────────────────────────────────────

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.rule add (.+?) \| (.+?)(?:\s+/del\s*(\d+))?(?:\s+/delay\s*(\d+))?(\s+/nq)?(?:\s+/click(?:\s+(.+?))?)?(?:\s+/if\s+(.+))?$"))
    async def cmd_rule_add(event: events.NewMessage.Event):
        keyword = event.pattern_match.group(1).strip()
        reply_text = event.pattern_match.group(2).strip()
        del_sec = int(event.pattern_match.group(3)) if event.pattern_match.group(3) else 0
        delay_sec = int(event.pattern_match.group(4)) if event.pattern_match.group(4) else 0
        no_quote = bool(event.pattern_match.group(5))
        click_match = event.pattern_match.group(6)
        condition = (event.pattern_match.group(7) or "").strip()
        action = "click_button" if click_match is not None or "/click" in event.raw_text else "reply"
        click_text = click_match.strip() if click_match else ""
        async with async_session() as session:
            rule = await crud.add_rule(
                session, keyword=keyword, reply_text=reply_text, delete_after=del_sec,
                reply_delay=delay_sec, no_quote=no_quote, action=action, click_text=click_text,
                condition=condition,
            )
        extras = []
        if action == "click_button":
            btn_label = f"按钮「{click_text}」" if click_text else "第一个按钮"
            extras.append(f"点击{btn_label}")
        if condition:
            extras.append(f"条件: {condition}")
        if no_quote:
            extras.append("直接发送")
        if delay_sec:
            extras.append(f"延迟{delay_sec}秒")
        if del_sec:
            extras.append(f"{del_sec}秒后删除")
        info = f"（{'，'.join(extras)}）" if extras else ""
        await _reply(event, f"规则 #{rule.id} 已添加: `{keyword}` -> `{reply_text}` {info}")

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.rule del (\d+)$"))
    async def cmd_rule_del(event: events.NewMessage.Event):
        rule_id = int(event.pattern_match.group(1))
        async with async_session() as session:
            ok = await crud.delete_rule(session, rule_id)
        await _reply(event, f"规则 #{rule_id} 已删除" if ok else f"规则 #{rule_id} 不存在")

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.rule list$"))
    async def cmd_rule_list(event: events.NewMessage.Event):
        async with async_session() as session:
            rules = await crud.get_all_rules(session)
        if not rules:
            return await _reply(event, "暂无关键词规则")
        lines = ["**关键词规则列表：**"]
        for r in rules:
            status = "ON" if r.is_active else "OFF"
            scope = "全部" if r.chat_id == 0 else str(r.chat_id)
            topic_tag = f" 话题={r.topic_id}" if r.topic_id else ""
            regex_tag = " [正则]" if r.is_regex else ""
            action_tag = " [点击按钮]" if r.action == "click_button" else ""
            click_tag = f"「{r.click_text}」" if r.action == "click_button" and r.click_text else ""
            cond_tag = f" [if:{r.condition[:30]}]" if r.condition else ""
            nq_tag = " [直发]" if r.no_quote else ""
            delay_tag = f" [delay:{r.reply_delay}s]" if r.reply_delay else ""
            del_tag = f" [del:{r.delete_after}s]" if r.delete_after else ""
            reply_part = f" -> `{r.reply_text}`" if r.reply_text else ""
            lines.append(f"#{r.id} [{status}] 范围={scope}{topic_tag} `{r.keyword}`{regex_tag}{action_tag}{click_tag}{cond_tag}{nq_tag}{delay_tag}{del_tag}{reply_part}")
        await _reply(event, "\n".join(lines))

    # ── Schedule ─────────────────────────────────────────────

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.sched add (.+?) \| (.+?)(?:\s+/del\s*(\d+))?$"))
    async def cmd_sched_add(event: events.NewMessage.Event):
        cron_expr = event.pattern_match.group(1).strip()
        text = event.pattern_match.group(2).strip()
        del_sec = int(event.pattern_match.group(3)) if event.pattern_match.group(3) else 0
        chat_id = event.chat_id
        topic_id = _get_topic_id(event)
        async with async_session() as session:
            sched = await crud.add_schedule(
                session, chat_id=chat_id, text=text,
                cron_expr=cron_expr, delete_after=del_sec, topic_id=topic_id,
            )
        sched_service.add_job(sched)
        del_info = f" [del:{del_sec}s]" if del_sec else ""
        topic_info = f" 话题=`{topic_id}`" if topic_id else ""
        await _reply(event, f"定时任务 #{sched.id} 已添加：cron=`{cron_expr}` 内容=`{text}`{topic_info}{del_info}")

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.sched once (.+?) \| (.+?)(?:\s+/del\s*(\d+))?$"))
    async def cmd_sched_once(event: events.NewMessage.Event):
        time_str = event.pattern_match.group(1).strip()
        text = event.pattern_match.group(2).strip()
        del_sec = int(event.pattern_match.group(3)) if event.pattern_match.group(3) else 0
        chat_id = event.chat_id
        topic_id = _get_topic_id(event)

        delta = _parse_duration(time_str)
        if delta:
            if delta.total_seconds() <= 0:
                return await _reply(event, "时间必须大于 0")
            run_at = datetime.now(TZ_CST) + delta
            time_label = f"{time_str} 后 ({run_at:%Y-%m-%d %H:%M})"
        else:
            try:
                dt_str = time_str.replace("T", " ")
                run_at = datetime.strptime(dt_str, "%Y-%m-%d %H:%M").replace(tzinfo=TZ_CST)
            except ValueError:
                return await _reply(event, "时间格式错误\n支持: `YYYY-MM-DD HH:MM` 或 `1d5h30m`")
            if run_at <= datetime.now(TZ_CST):
                return await _reply(event, "不能设置过去的时间")
            time_label = f"{run_at:%Y-%m-%d %H:%M}"

        async with async_session() as session:
            sched = await crud.add_schedule(
                session, chat_id=chat_id, text=text,
                run_at=run_at, delete_after=del_sec, topic_id=topic_id,
            )
        sched_service.add_job(sched)
        del_info = f" [del:{del_sec}s]" if del_sec else ""
        topic_info = f" 话题=`{topic_id}`" if topic_id else ""
        await _reply(event, f"定时任务 #{sched.id} 已添加：时间=`{time_label}` 内容=`{text}`{topic_info}{del_info}")

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.sched del (\d+)$"))
    async def cmd_sched_del(event: events.NewMessage.Event):
        sched_id = int(event.pattern_match.group(1))
        sched_service.remove_job(sched_id)
        async with async_session() as session:
            ok = await crud.delete_schedule(session, sched_id)
        await _reply(event, f"定时任务 #{sched_id} 已删除" if ok else f"定时任务 #{sched_id} 不存在")

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.sched list$"))
    async def cmd_sched_list(event: events.NewMessage.Event):
        async with async_session() as session:
            schedules = await crud.get_all_schedules(session)
        if not schedules:
            return await _reply(event, "暂无定时任务")
        lines = ["**定时任务列表：**"]
        for s in schedules:
            status = "ON" if s.is_active else "OFF"
            del_tag = f" [del:{s.delete_after}s]" if s.delete_after else ""
            topic_tag = f" 话题=`{s.topic_id}`" if s.topic_id else ""
            if s.cron_expr:
                trigger = f"cron=`{s.cron_expr}`"
            elif s.run_at:
                trigger = f"时间=`{s.run_at:%Y-%m-%d %H:%M}`"
            else:
                trigger = "???"
            last = f" 上次={s.last_sent_at:%m-%d %H:%M}" if s.last_sent_at else ""
            lines.append(f"#{s.id} [{status}] chat=`{s.chat_id}`{topic_tag} {trigger}{del_tag}{last}\n  `{s.text[:60]}`")
        await _reply(event, "\n".join(lines))

    # ── Help ─────────────────────────────────────────────────

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.help$"))
    async def cmd_help(event: events.NewMessage.Event):
        del_hint = f"\n\n_命令回复将在 {settings.cmd_delete_after} 秒后自动删除_" if settings.cmd_delete_after else ""
        text = (
            "**Userbot 命令帮助**\n\n"

            "**通用**\n"
            "`.ping` — 测试连通性\n"
            "`.status` — 查看状态信息\n"
            "`.help` — 显示本帮助\n\n"

            "**资源下载**\n"
            "回复媒体消息、Telegram 消息链接或媒体直链发送 `.download` 或 `.dl` — 下载到本机 downloads 目录\n\n"

            "**群组监控**\n"
            "`.monitor add` — 监控当前群\n"
            "`.monitor remove` — 取消监控\n"
            "`.monitor list` — 查看监控列表\n\n"

            "**关键词自动回复**\n"
            "`.rule add <关键词> | <回复> [选项]`\n"
            "  例: `.rule add 你好 | 欢迎！`\n"
            "  例: `.rule add 口令: (.+) | $1 /delay 2 /nq`\n"
            "  例: `.rule add 红包 | /click 领取`\n"
            "  例: `.rule add 通知 | {if $1 == \"VIP\"}尊享{else}普通{endif} /if $1 != \"\"`\n"
            "  选项: `/del N` `/delay N` `/nq` `/click [按钮]` `/if 条件`\n"
            "  `/if 条件` = 满足条件才执行（见条件语法）\n"
            "  回复内容支持条件模板: `{if 条件}A{elif 条件}B{else}C{endif}`\n"
            "  正则模式下 `$1` `$2` 引用捕获组内容\n"
            "`.rule del <id>` — 删除规则\n"
            "`.rule list` — 查看所有规则\n\n"

            "**条件语法** (用于 /if 和 {if})\n"
            "  变量: `sender_id` `sender_name` `text` `$1` `$2` `msg_len` `has_buttons`\n"
            "  比较: `==` `!=` `>` `<` `contains` `startswith` `in [a,b]`\n"
            "  逻辑: `and` `or` `not`\n"
            "  例: `sender_id == 123456` `text contains \"VIP\"` `$1 != \"\"`\n\n"

            "**定时消息** (时间为北京时间)\n"
            "`.sched add <cron> | <内容> [/del N]`\n"
            "  例: `.sched add 30 9 * * * | 早上好！`\n"
            "  例: `.sched add 0 */2 * * * | 签到 /del 60`\n"
            "`.sched once <时间> | <内容> [/del N]`\n"
            "  绝对: `.sched once 2026-03-15 10:00 | 开会提醒`\n"
            "  相对: `.sched once 1h30m | 稍后提醒`\n"
            "  相对: `.sched once 1d | 明天提醒 /del 60`\n"
            "  支持: d(天) h(时) m(分) s(秒)，可组合如 `1d5h30m`\n"
            "  📌 在话题中发送命令会自动绑定该话题\n"
            "`.sched del <id>` — 删除任务\n"
            "`.sched list` — 查看所有任务\n\n"

            "**管理操作** — 回复消息或附加 user\\_id\n"
            "`.ban` `.unban` `.kick`\n"
            "`.mute [分钟]` `.unmute`\n"
            "  例: `.mute 30` — 禁言30分钟"
            + del_hint
        )
        await _reply(event, text)

    logger.info("Command handlers registered")
