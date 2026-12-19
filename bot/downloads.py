from __future__ import annotations

import asyncio
import base64
import http.client
import mimetypes
import re
import ssl
import threading
import time
from contextlib import ExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urljoin, urlparse
from urllib.request import (
    HTTPSHandler,
    HTTPHandler,
    Request,
    build_opener,
    urlopen,
)

from loguru import logger

TZ_CST = timezone(timedelta(hours=8))
URL_RE = re.compile(r"https?://[^\s<>()\"']+", re.IGNORECASE)
TELEGRAM_MESSAGE_HOSTS = {"t.me", "telegram.me", "www.t.me", "www.telegram.me"}
MEDIA_MIME_PREFIXES = ("image/", "video/", "audio/")
MEDIA_MIME_TYPES = {
    "application/pdf",
    "application/octet-stream",
}
MEDIA_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg",
    ".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi",
    ".mp3", ".m4a", ".wav", ".ogg", ".flac",
    ".pdf",
}


SETTING_TARGET_TYPE = "download.target_type"
SETTING_MAX_CONCURRENT = "download.max_concurrent"
SETTING_LOCAL_PATH = "download.local_path"
SETTING_KEEP_LOCAL = "download.keep_local"
SETTING_WEBDAV_URL = "download.webdav_url"
SETTING_WEBDAV_USERNAME = "download.webdav_username"
SETTING_WEBDAV_PASSWORD = "download.webdav_password"
SETTING_WEBDAV_REMOTE_PATH = "download.webdav_remote_path"
SETTING_WEBDAV_VERIFY_SSL = "download.webdav_verify_ssl"
SETTING_S3_ENDPOINT_URL = "download.s3_endpoint_url"
SETTING_S3_REGION = "download.s3_region"
SETTING_S3_BUCKET = "download.s3_bucket"
SETTING_S3_ACCESS_KEY_ID = "download.s3_access_key_id"
SETTING_S3_SECRET_ACCESS_KEY = "download.s3_secret_access_key"
SETTING_S3_PREFIX = "download.s3_prefix"
SETTING_S3_ADDRESSING_STYLE = "download.s3_addressing_style"
SETTING_S3_MULTIPART_CHUNK_MB = "download.s3_multipart_chunk_mb"
SETTING_S3_MAX_CONCURRENCY = "download.s3_max_concurrency"
SETTING_REACTION_ENABLED = "reaction_download.enabled"
SETTING_REACTION_EMOJI = "reaction_download.emoji"
SETTING_REACTION_NOTIFY_CHAT_ID = "reaction_download.notify_chat_id"
WEBDAV_UPLOAD_BLOCK_SIZE = 4 * 1024 * 1024

DOWNLOAD_SETTING_KEYS = [
    SETTING_TARGET_TYPE,
    SETTING_MAX_CONCURRENT,
    SETTING_LOCAL_PATH,
    SETTING_KEEP_LOCAL,
    SETTING_WEBDAV_URL,
    SETTING_WEBDAV_USERNAME,
    SETTING_WEBDAV_PASSWORD,
    SETTING_WEBDAV_REMOTE_PATH,
    SETTING_WEBDAV_VERIFY_SSL,
    SETTING_S3_ENDPOINT_URL,
    SETTING_S3_REGION,
    SETTING_S3_BUCKET,
    SETTING_S3_ACCESS_KEY_ID,
    SETTING_S3_SECRET_ACCESS_KEY,
    SETTING_S3_PREFIX,
    SETTING_S3_ADDRESSING_STYLE,
    SETTING_S3_MULTIPART_CHUNK_MB,
    SETTING_S3_MAX_CONCURRENCY,
    SETTING_REACTION_ENABLED,
    SETTING_REACTION_EMOJI,
    SETTING_REACTION_NOTIFY_CHAT_ID,
]


@dataclass
class DownloadSettings:
    target_type: str = "local"
    local_path: str = ""
    keep_local: bool = True
    webdav_url: str = ""
    webdav_username: str = ""
    webdav_password: str = ""
    webdav_remote_path: str = ""
    webdav_verify_ssl: bool = True
    s3_endpoint_url: str = ""
    s3_region: str = ""
    s3_bucket: str = ""
    s3_access_key_id: str = ""
    s3_secret_access_key: str = ""
    s3_prefix: str = ""
    s3_addressing_style: str = "auto"
    s3_multipart_chunk_mb: int = 16
    s3_max_concurrency: int = 8
    reaction_enabled: bool = False
    reaction_emoji: str = "👍"
    reaction_notify_chat_id: int = 0
    max_concurrent: int = 3


class DownloadLimiter:
    """One slot per file from transfer start through local/remote save."""

    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.limit = 0  # 首次读取配置后才开放名额
        self.active = 0
        self.condition = asyncio.Condition()

    async def resize(self, limit: int) -> None:
        async with self.condition:
            self.limit = limit
            self.condition.notify_all()

    @asynccontextmanager
    async def slot(self):
        async with self.condition:
            await self.condition.wait_for(lambda: self.active < self.limit)
            self.active += 1
        try:
            yield
        finally:
            async with self.condition:
                self.active -= 1
                self.condition.notify_all()


_limiter: DownloadLimiter | None = None


async def get_download_limiter() -> DownloadLimiter:
    global _limiter
    loop = asyncio.get_running_loop()
    if _limiter is None or _limiter.loop is not loop:
        _limiter = DownloadLimiter()
    limiter = _limiter
    if not limiter.limit:
        # 同时到达的首批任务共用一次配置读取。
        async with limiter.condition:
            if not limiter.limit:
                limiter.limit = (await get_download_settings()).max_concurrent
    return limiter


class FinalizeResult(str):
    def __new__(cls, value: str, existed: bool = False, verified: bool = True, target_type: str = ""):
        obj = str.__new__(cls, value)
        obj.existed = existed
        obj.target_type = target_type
        # verified=False 表示远端同名文件存在但大小无法确认，不可据此删除本地副本
        obj.verified = verified
        return obj


async def finish_on_cancel(coroutine):
    """取消时先等本次不可中断的文件操作或数据库事务退出，再释放资源。"""
    task = asyncio.create_task(coroutine)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


async def run_transfer_thread(func, *args):
    return await finish_on_cancel(asyncio.to_thread(func, *args))


class ProgressFileReader:
    def __init__(self, file_obj, callback=None, block_size: int = WEBDAV_UPLOAD_BLOCK_SIZE) -> None:
        self.file_obj = file_obj
        self.callback = callback
        self.block_size = block_size
        self.uploaded = 0

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            size = self.block_size
        else:
            size = min(size, self.block_size)
        data = self.file_obj.read(size)
        if data:
            self.uploaded += len(data)
            if self.callback:
                self.callback(self.uploaded)
        return data


class LargeBlockHTTPConnection(http.client.HTTPConnection):
    blocksize = WEBDAV_UPLOAD_BLOCK_SIZE

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("blocksize", WEBDAV_UPLOAD_BLOCK_SIZE)
        super().__init__(*args, **kwargs)


class LargeBlockHTTPSConnection(http.client.HTTPSConnection):
    blocksize = WEBDAV_UPLOAD_BLOCK_SIZE

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("blocksize", WEBDAV_UPLOAD_BLOCK_SIZE)
        super().__init__(*args, **kwargs)


class LargeBlockHTTPHandler(HTTPHandler):
    def http_open(self, req):
        return self.do_open(LargeBlockHTTPConnection, req)


class LargeBlockHTTPSHandler(HTTPSHandler):
    def https_open(self, req):
        return self.do_open(LargeBlockHTTPSConnection, req, context=self._context)


def _to_bool(value: str | bool | None, default: bool) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _resolve_local_path(path: str) -> Path:
    from config import BASE_DIR, settings

    raw = Path(path or settings.download_dir).expanduser()
    if not raw.is_absolute():
        raw = BASE_DIR / raw
    return raw


async def get_download_settings() -> DownloadSettings:
    from config import settings
    from database import crud
    from database.engine import async_session

    async with async_session() as session:
        values = await crud.get_settings(session, DOWNLOAD_SETTING_KEYS)

    target_type = values.get(SETTING_TARGET_TYPE) or "local"
    if target_type not in {"local", "webdav", "s3"}:
        target_type = "local"
    try:
        limit = int(values.get(SETTING_MAX_CONCURRENT) or settings.download_max_concurrent)
    except ValueError:
        limit = settings.download_max_concurrent

    return DownloadSettings(
        target_type=target_type,
        max_concurrent=limit if 1 <= limit <= 32 else settings.download_max_concurrent,
        local_path=values.get(SETTING_LOCAL_PATH) or settings.download_dir,
        keep_local=_to_bool(values.get(SETTING_KEEP_LOCAL), True),
        webdav_url=values.get(SETTING_WEBDAV_URL) or "",
        webdav_username=values.get(SETTING_WEBDAV_USERNAME) or "",
        webdav_password=values.get(SETTING_WEBDAV_PASSWORD) or "",
        webdav_remote_path=values.get(SETTING_WEBDAV_REMOTE_PATH) or "",
        webdav_verify_ssl=_to_bool(values.get(SETTING_WEBDAV_VERIFY_SSL), True),
        s3_endpoint_url=values.get(SETTING_S3_ENDPOINT_URL) or "",
        s3_region=values.get(SETTING_S3_REGION) or "",
        s3_bucket=values.get(SETTING_S3_BUCKET) or "",
        s3_access_key_id=values.get(SETTING_S3_ACCESS_KEY_ID) or "",
        s3_secret_access_key=values.get(SETTING_S3_SECRET_ACCESS_KEY) or "",
        s3_prefix=values.get(SETTING_S3_PREFIX) or "",
        s3_addressing_style=values.get(SETTING_S3_ADDRESSING_STYLE) or "auto",
        s3_multipart_chunk_mb=int(values.get(SETTING_S3_MULTIPART_CHUNK_MB) or 16),
        s3_max_concurrency=int(values.get(SETTING_S3_MAX_CONCURRENCY) or 8),
        reaction_enabled=_to_bool(values.get(SETTING_REACTION_ENABLED), False),
        reaction_emoji=values.get(SETTING_REACTION_EMOJI) or "👍",
        reaction_notify_chat_id=int(values.get(SETTING_REACTION_NOTIFY_CHAT_ID) or 0),
    )


async def save_download_settings(new_settings: DownloadSettings) -> None:
    from database import crud
    from database.engine import async_session

    if not 1 <= new_settings.max_concurrent <= 32:
        raise ValueError("最大并发任务数应在 1 到 32 之间")
    values = {
        SETTING_TARGET_TYPE: new_settings.target_type,
        SETTING_MAX_CONCURRENT: str(new_settings.max_concurrent),
        SETTING_LOCAL_PATH: new_settings.local_path,
        SETTING_KEEP_LOCAL: "1" if new_settings.keep_local else "0",
        SETTING_WEBDAV_URL: new_settings.webdav_url,
        SETTING_WEBDAV_USERNAME: new_settings.webdav_username,
        SETTING_WEBDAV_REMOTE_PATH: new_settings.webdav_remote_path,
        SETTING_WEBDAV_VERIFY_SSL: "1" if new_settings.webdav_verify_ssl else "0",
        SETTING_S3_ENDPOINT_URL: new_settings.s3_endpoint_url,
        SETTING_S3_REGION: new_settings.s3_region,
        SETTING_S3_BUCKET: new_settings.s3_bucket,
        SETTING_S3_ACCESS_KEY_ID: new_settings.s3_access_key_id,
        SETTING_S3_PREFIX: new_settings.s3_prefix,
        SETTING_S3_ADDRESSING_STYLE: new_settings.s3_addressing_style,
        SETTING_S3_MULTIPART_CHUNK_MB: str(new_settings.s3_multipart_chunk_mb),
        SETTING_S3_MAX_CONCURRENCY: str(new_settings.s3_max_concurrency),
        SETTING_REACTION_ENABLED: "1" if new_settings.reaction_enabled else "0",
        SETTING_REACTION_EMOJI: new_settings.reaction_emoji,
        SETTING_REACTION_NOTIFY_CHAT_ID: str(new_settings.reaction_notify_chat_id),
    }
    values[SETTING_WEBDAV_PASSWORD] = new_settings.webdav_password
    values[SETTING_S3_SECRET_ACCESS_KEY] = new_settings.s3_secret_access_key

    async with async_session() as session:
        await crud.set_settings(session, values)
    limiter = await get_download_limiter()
    await limiter.resize(new_settings.max_concurrent)


async def get_download_dir() -> Path:
    current = await get_download_settings()
    path = _resolve_local_path(current.local_path)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _clean_filename(filename: str) -> str:
    cleaned = "".join("_" if ch in '\\/:*?"<>|' or ord(ch) < 32 else ch for ch in filename).strip(". ")
    return cleaned[:180] or "download"


def _content_type(headers) -> str:
    return (headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()


def _url_extension(url: str) -> str:
    return Path(unquote(urlparse(url).path)).suffix.lower()


def _is_media_resource(content_type: str, url: str, content_disposition: str = "") -> bool:
    if content_type in {"text/html", "application/xhtml+xml"}:
        return False
    if content_type.startswith(MEDIA_MIME_PREFIXES) or content_type in MEDIA_MIME_TYPES:
        return True

    guessed_type, _ = mimetypes.guess_type(urlparse(url).path)
    if guessed_type and (
        guessed_type.startswith(MEDIA_MIME_PREFIXES) or guessed_type in MEDIA_MIME_TYPES
    ):
        return True

    if _url_extension(url) in MEDIA_EXTENSIONS:
        return True

    return bool(content_disposition and "attachment" in content_disposition.lower())


def _filename_from_content_disposition(content_disposition: str) -> str | None:
    if not content_disposition:
        return None

    encoded_match = re.search(r"filename\*=(?:[^']*'')?([^;]+)", content_disposition, re.IGNORECASE)
    if encoded_match:
        return unquote(encoded_match.group(1).strip().strip('"'))

    plain_match = re.search(r'filename="?([^";]+)"?', content_disposition, re.IGNORECASE)
    if plain_match:
        return plain_match.group(1).strip()

    return None


def parse_telegram_message_link(url: str) -> tuple[str | int, int] | None:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host not in TELEGRAM_MESSAGE_HOSTS:
        return None

    parts = [unquote(part) for part in parsed.path.split("/") if part]
    if parts and parts[0] == "s":
        parts = parts[1:]
    if len(parts) < 2:
        return None

    if parts[0] == "c":
        if len(parts) < 3 or not parts[1].isdigit() or not parts[-1].isdigit():
            return None
        return int(f"-100{parts[1]}"), int(parts[-1])

    username = parts[0]
    if username.startswith("+") or username in {"joinchat", "share", "addstickers"}:
        return None
    if not parts[-1].isdigit():
        return None
    return username, int(parts[-1])


def extract_urls(text: str) -> list[str]:
    urls = []
    seen = set()
    for match in URL_RE.finditer(text or ""):
        url = match.group(0).rstrip(".,，。!！?？;；:：)]}）】》")
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            continue
        if url not in seen:
            urls.append(url)
            seen.add(url)
    return urls


def extract_message_urls(message) -> list[str]:
    urls = []
    seen = set()
    for url in extract_urls(getattr(message, "raw_text", "") or getattr(message, "message", "") or ""):
        urls.append(url)
        seen.add(url)

    for entity in getattr(message, "entities", None) or []:
        url = getattr(entity, "url", None)
        if not url:
            continue
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            continue
        if url not in seen:
            urls.append(url)
            seen.add(url)

    return urls


def _message_media_size(message) -> int | None:
    media = getattr(message, "media", None)
    document = getattr(media, "document", None)
    if document and getattr(document, "size", None):
        return int(document.size)

    photo = getattr(media, "photo", None)
    if photo and getattr(photo, "sizes", None):
        video_sizes = [size.size for size in getattr(photo, "video_sizes", None) or [] if getattr(size, "size", 0)]
        if video_sizes:
            return max(video_sizes)
        sizes = []
        for size in photo.sizes:
            value = getattr(size, "size", None)
            if value:
                sizes.append(int(value))
            sizes.extend(getattr(size, "sizes", None) or [])
        if sizes:
            return max(sizes)

    return None


def _message_media_filename(message) -> str:
    media = getattr(message, "media", None)
    document = getattr(media, "document", None)
    if document:
        for attr in getattr(document, "attributes", None) or []:
            if type(attr).__name__ == "DocumentAttributeFilename" and getattr(attr, "file_name", ""):
                return _clean_filename(attr.file_name)

        mime_type = getattr(document, "mime_type", "") or ""
        ext = mimetypes.guess_extension(mime_type) or ".bin"
        return f"telegram_{message.chat_id}_{message.id}{ext}"

    if getattr(media, "photo", None):
        ext = "mp4" if getattr(media.photo, "video_sizes", None) else "jpg"
        return f"telegram_{message.chat_id}_{message.id}.{ext}"

    return f"telegram_{message.chat_id}_{message.id}.bin"


def _is_auto_named(filename: str, message) -> bool:
    document = getattr(message.media, "document", None)
    if any(getattr(attr, "file_name", "") for attr in getattr(document, "attributes", None) or []):
        return False
    return Path(filename).stem == f"telegram_{getattr(message, 'chat_id', '')}_{getattr(message, 'id', '')}"


def _target_file_path(download_dir: Path, url: str, headers) -> Path:
    content_type = _content_type(headers)
    filename = _filename_from_content_disposition(headers.get("Content-Disposition") or "")
    if not filename:
        filename = Path(unquote(urlparse(url).path)).name or "download"

    filename = _clean_filename(filename)
    target = download_dir / filename

    if not target.suffix and content_type:
        ext = mimetypes.guess_extension(content_type)
        if ext:
            target = target.with_suffix(ext)

    return target


def _existing_file_matches(path: Path, expected_size: int | None = None) -> bool:
    if not path.is_file() or path.is_symlink():
        return False
    try:
        size = path.stat().st_size
        return size == expected_size if expected_size is not None else size > 0
    except OSError:
        return False


def _numbered_name(filename: str, index: int) -> str:
    p = Path(filename)
    return f"{p.stem}-{index}{p.suffix}"


_reserved_paths: set[Path] = set()
_path_lock = threading.Lock()


@contextmanager
def reserve_download_path(path: Path, expected_size: int | None, *, auto_named: bool = False):
    """线程与事件循环共同分配文件名，保留至上传和本地清理结束。"""
    with _path_lock:
        for index in range(1000):
            candidate = path if not index else path.with_name(_numbered_name(path.name, index))
            key = candidate.absolute()
            if key in _reserved_paths or candidate.is_symlink():
                continue
            if not candidate.exists() or (auto_named and not index and candidate.is_file()):
                break
            if expected_size is not None and _existing_file_matches(candidate, expected_size):
                break
        else:
            raise RuntimeError(f"同名文件过多，无法分配文件名: {path.name}")
        _reserved_paths.add(key)
    try:
        yield candidate
    finally:
        with _path_lock:
            _reserved_paths.remove(key)


@contextmanager
def partial_download_path(directory: Path):
    # 分片下载会预分配完整大小。只有校验通过后才能以最终文件名对外可见。
    with NamedTemporaryFile(dir=directory, prefix=".tg-", suffix=".part", delete=False) as tmp:
        path = Path(tmp.name)
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)


def _url_request(url: str, method: str = "GET") -> Request:
    return Request(
        url,
        method=method,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; tg-user-bot/1.0)",
            "Accept": "*/*",
        },
    )


def download_media_url(url: str, download_dir: Path, progress=None, files=None) -> str | None:
    from config import settings

    max_bytes = max(0, settings.download_max_size_mb) * 1024 * 1024
    with urlopen(_url_request(url), timeout=30) as response, ExitStack() as local:
        response_url = response.geturl()
        content_type = _content_type(response.headers)
        content_disposition = response.headers.get("Content-Disposition") or ""
        if not _is_media_resource(content_type, response_url, content_disposition):
            return None

        path = _target_file_path(download_dir, response_url, response.headers)
        content_length = response.headers.get("Content-Length")
        expected_size = int(content_length) if content_length and content_length.isdigit() else None
        if expected_size == 0:
            raise ValueError("链接返回了空文件")
        if max_bytes and expected_size and expected_size > max_bytes:
            raise ValueError(f"资源大小超出限制 {settings.download_max_size_mb}MB")
        target = (files or local).enter_context(reserve_download_path(path, expected_size))
        if _existing_file_matches(target, expected_size):
            logger.info("[Download] Local URL media exists, skip download: {}", target)
            return str(target)
        downloaded = 0
        if progress and expected_size:
            progress.thread_callback(0, expected_size)
        with partial_download_path(download_dir) as temp:
            with temp.open("wb") as f:
                while chunk := response.read(1024 * 128):
                    downloaded += len(chunk)
                    if max_bytes and downloaded > max_bytes:
                        raise ValueError(f"下载超出大小限制 {settings.download_max_size_mb}MB，已中断")
                    f.write(chunk)
                    if progress:
                        progress.thread_callback(downloaded)
            if expected_size is not None and downloaded != expected_size:
                raise ValueError(f"下载不完整，预期 {expected_size} 字节，实际 {downloaded} 字节")
            if not downloaded:
                raise ValueError("链接返回了空文件")
            temp.replace(target)
        return str(target)


def download_first_media_url(
    urls: list[str],
    download_dir: Path,
    progress=None,
) -> tuple[str | None, str, str]:
    if not urls:
        return None, "未找到可检查的链接", ""

    last_error = ""
    checked_count = 0
    for url in urls:
        try:
            checked_count += 1
            if progress:
                progress.thread_reset("正在下载链接媒体资源")
            file_path = download_media_url(url, download_dir, progress)
        except Exception as e:
            last_error = str(e)
            logger.warning("[Download] Failed checking url {}: {}", url, e)
            continue
        if file_path:
            logger.info("[Download] Saved url media {} -> {}", url, file_path)
            return file_path, "", url

    if checked_count and last_error:
        return None, f"链接检查失败: {last_error}", ""
    if checked_count:
        return None, "链接资源不是可下载的媒体资源", ""
    return None, f"链接检查失败: {last_error}" if last_error else "未找到可下载的媒体链接", ""


async def download_telegram_media_message(message, progress=None) -> str | None:
    from bot.handlers.commands import _download_telegram_media

    if not getattr(message, "media", None):
        return None
    return await _download_telegram_media(message, await get_download_dir(), progress)


async def download_telegram_message_link(url: str, progress=None) -> tuple[str | None, str, str]:
    from bot.client import userbot

    target = parse_telegram_message_link(url)
    if not target:
        return None, "不是 Telegram 消息链接", ""

    chat, msg_id = target
    try:
        msg = await userbot.client.get_messages(chat, ids=msg_id)
    except Exception as e:
        logger.warning("[Download] Failed to fetch Telegram link chat={} msg={}: {}", chat, msg_id, e)
        return None, f"无法读取消息链接: {e}", ""

    if not msg:
        return None, "消息链接对应的消息不存在或当前账号无权访问", ""
    if not getattr(msg, "media", None):
        return None, "消息链接对应的消息不是媒体资源", ""

    try:
        file_path = await download_telegram_media_message(msg, progress)
    except Exception as e:
        logger.warning("[Download] Failed to download Telegram linked media chat={} msg={}: {}", chat, msg_id, e)
        return None, f"消息链接媒体下载失败: {e}", ""

    if not file_path:
        return None, "消息链接媒体下载失败: Telegram 未返回文件路径", ""

    logger.info("[Download] Saved linked Telegram media chat={} msg={} -> {}", chat, msg_id, file_path)
    return file_path, "", url


async def download_first_telegram_message_link(
    urls: list[str],
    progress=None,
) -> tuple[str | None, str, str]:
    last_reason = ""
    checked_count = 0
    for url in urls:
        if not parse_telegram_message_link(url):
            continue

        checked_count += 1
        if progress:
            await progress.reset("正在下载 Telegram 消息链接媒体")
        file_path, reason, source_url = await download_telegram_message_link(url, progress)
        if file_path:
            return file_path, "", source_url
        last_reason = reason

    if checked_count:
        return None, last_reason or "未找到可下载的 Telegram 消息媒体", ""
    return None, "", ""


def _join_webdav_url(base_url: str, remote_path: str, filename: str) -> str:
    base = base_url.rstrip("/") + "/"
    path_parts = [part for part in remote_path.strip("/").split("/") if part]
    quoted_path = "/".join(quote(part) for part in path_parts)
    if quoted_path:
        base = urljoin(base, quoted_path + "/")
    return urljoin(base, quote(filename))


def _make_webdav_opener(download_settings: DownloadSettings):
    handlers = [LargeBlockHTTPHandler()]
    if not download_settings.webdav_verify_ssl:
        handlers.append(LargeBlockHTTPSHandler(context=ssl._create_unverified_context()))
    else:
        handlers.append(LargeBlockHTTPSHandler())
    return build_opener(*handlers)


def _add_webdav_auth(req: Request, download_settings: DownloadSettings) -> None:
    if not download_settings.webdav_username:
        return
    raw = f"{download_settings.webdav_username}:{download_settings.webdav_password}".encode()
    req.add_header("Authorization", f"Basic {base64.b64encode(raw).decode()}")


def _ensure_webdav_collection(opener, url: str, download_settings: DownloadSettings) -> None:
    req = Request(url, method="MKCOL")
    _add_webdav_auth(req, download_settings)
    try:
        opener.open(req, timeout=30)
    except HTTPError as e:
        if e.code not in {405, 409}:
            raise


def _ensure_webdav_collections(opener, download_settings: DownloadSettings) -> None:
    remote_path = download_settings.webdav_remote_path.strip("/")
    if not remote_path:
        return

    base = download_settings.webdav_url.rstrip("/") + "/"
    current = base
    for part in remote_path.split("/"):
        if not part:
            continue
        current = urljoin(current, quote(part) + "/")
        try:
            _ensure_webdav_collection(opener, current, download_settings)
        except Exception as e:
            logger.debug("[WebDAV] MKCOL skipped/failed for {}: {}", current, e)


def _webdav_remote_size(opener, target_url: str, download_settings: DownloadSettings) -> int | None:
    """返回远端文件大小：None=不存在；-1=存在但大小未知；>=0=存在且已知大小。"""
    req = Request(target_url, method="HEAD")
    _add_webdav_auth(req, download_settings)
    try:
        resp = opener.open(req, timeout=60)
    except HTTPError as e:
        if e.code == 404:
            return None
        if e.code in {405, 501}:
            logger.debug("[WebDAV] HEAD unsupported for {}, continue upload: {}", target_url, e)
            return None
        raise
    headers = getattr(resp, "headers", None)
    length = headers.get("Content-Length") if headers else None
    if length is not None and str(length).isdigit():
        return int(length)
    return -1


def _put_webdav_file(
    opener,
    local_file: Path,
    target_url: str,
    download_settings: DownloadSettings,
    progress_callback=None,
) -> None:
    with local_file.open("rb") as f:
        data = ProgressFileReader(f, progress_callback, WEBDAV_UPLOAD_BLOCK_SIZE)
        req = Request(target_url, data=data, method="PUT")
        _add_webdav_auth(req, download_settings)
        req.add_header("Content-Type", "application/octet-stream")
        req.add_header("Content-Length", str(local_file.stat().st_size))
        opener.open(req, timeout=300)


def test_webdav_settings(download_settings: DownloadSettings) -> str:
    if not download_settings.webdav_url:
        raise ValueError("WebDAV URL 未配置")
    if urlparse(download_settings.webdav_url).scheme not in {"http", "https"}:
        raise ValueError("WebDAV URL 必须以 http:// 或 https:// 开头")

    opener = _make_webdav_opener(download_settings)
    _ensure_webdav_collections(opener, download_settings)

    filename = f".tg-userbot-webdav-test-{int(time.time())}.txt"
    target_url = _join_webdav_url(
        download_settings.webdav_url,
        download_settings.webdav_remote_path,
        filename,
    )
    data = b"tg-userbot webdav test\n"
    req = Request(target_url, data=data, method="PUT")
    _add_webdav_auth(req, download_settings)
    req.add_header("Content-Type", "text/plain; charset=utf-8")
    req.add_header("Content-Length", str(len(data)))
    opener.open(req, timeout=60)

    exists_req = Request(target_url, method="HEAD")
    _add_webdav_auth(exists_req, download_settings)
    try:
        opener.open(exists_req, timeout=60)
    except HTTPError as e:
        if e.code not in {405, 501}:
            raise
        logger.debug("[WebDAV] Test HEAD unsupported for {}: {}", target_url, e)

    delete_req = Request(target_url, method="DELETE")
    _add_webdav_auth(delete_req, download_settings)
    try:
        opener.open(delete_req, timeout=60)
    except HTTPError as e:
        if e.code not in {404, 405, 501}:
            raise
        logger.debug("[WebDAV] Test cleanup skipped for {}: {}", target_url, e)
    return target_url


def _upload_webdav_file(local_file: Path, download_settings: DownloadSettings, progress_callback=None) -> str:
    if not download_settings.webdav_url:
        raise ValueError("WebDAV URL 未配置")
    if urlparse(download_settings.webdav_url).scheme not in {"http", "https"}:
        raise ValueError("WebDAV URL 必须以 http:// 或 https:// 开头")

    opener = _make_webdav_opener(download_settings)
    _ensure_webdav_collections(opener, download_settings)

    # 同名冲突处理：远端同大小 → 视为同一文件跳过；不同大小 → 换编号名，绝不覆盖
    local_size = local_file.stat().st_size
    target_url = None
    for i in range(1000):
        candidate = local_file.name if i == 0 else _numbered_name(local_file.name, i)
        url = _join_webdav_url(
            download_settings.webdav_url,
            download_settings.webdav_remote_path,
            candidate,
        )
        remote_size = _webdav_remote_size(opener, url, download_settings)
        if remote_size is None:
            target_url = url
            break
        if remote_size == local_size or remote_size == -1:
            logger.info("[WebDAV] Remote file exists, skip upload: {}", url)
            return FinalizeResult(url, existed=True, verified=remote_size == local_size)
        logger.info("[WebDAV] Remote name conflict (size {} != {}), trying next: {}", remote_size, local_size, url)
    if target_url is None:
        raise RuntimeError(f"WebDAV 同名文件过多，无法为 {local_file.name} 分配远端文件名")

    last_error = None
    for attempt in range(1, 3):
        try:
            _put_webdav_file(opener, local_file, target_url, download_settings, progress_callback)
            break
        except (BrokenPipeError, ConnectionResetError, TimeoutError, HTTPError, URLError, OSError) as e:
            last_error = e
            if attempt >= 2:
                raise
            logger.warning("[WebDAV] PUT failed (attempt {}), retrying: {}", attempt, e)
            time.sleep(1)
    if last_error:
        logger.debug("[WebDAV] PUT recovered after retry: {}", last_error)
    return FinalizeResult(target_url)


def _join_s3_key(prefix: str, filename: str) -> str:
    parts = [part.strip("/") for part in (prefix or "").split("/") if part.strip("/")]
    parts.append(_clean_filename(filename))
    return "/".join(parts)


def _s3_object_url(download_settings: DownloadSettings, key: str) -> str:
    endpoint = download_settings.s3_endpoint_url.rstrip("/")
    if endpoint:
        return f"{endpoint}/{quote(download_settings.s3_bucket)}/{quote(key, safe='/')}"
    region = download_settings.s3_region or "us-east-1"
    return f"https://{download_settings.s3_bucket}.s3.{region}.amazonaws.com/{quote(key, safe='/')}"


def _s3_object_size(client, bucket: str, key: str) -> int | None:
    """返回 S3 对象大小：None=不存在；-1=存在但大小未知；>=0=存在且已知大小。"""
    try:
        head = client.head_object(Bucket=bucket, Key=key)
    except Exception as e:
        response = getattr(e, "response", None) or {}
        error = (response.get("Error") or {}) if isinstance(response, dict) else {}
        code = str(error.get("Code", ""))
        status = response.get("ResponseMetadata", {}).get("HTTPStatusCode") if isinstance(response, dict) else None
        if code in {"404", "NoSuchKey", "NotFound"} or status == 404:
            return None
        raise
    length = head.get("ContentLength") if isinstance(head, dict) else None
    if isinstance(length, int):
        return length
    return -1


# 复用 boto3 client：避免每次上传重建连接池与 TLS 会话。
# key 中包含 boto3 模块身份，配置或依赖被替换（如测试注入 fake boto3）时自动失效。
_s3_client_cache: tuple[tuple, object] | None = None
_s3_client_lock = threading.Lock()


def _get_s3_client(download_settings: DownloadSettings, addressing_style: str):
    global _s3_client_cache
    import boto3
    from botocore.client import Config

    cache_key = (
        id(boto3),
        download_settings.s3_endpoint_url,
        download_settings.s3_region,
        download_settings.s3_access_key_id,
        download_settings.s3_secret_access_key,
        addressing_style,
    )
    with _s3_client_lock:
        if _s3_client_cache and _s3_client_cache[0] == cache_key:
            return _s3_client_cache[1]
        client = boto3.client(
            "s3",
            endpoint_url=download_settings.s3_endpoint_url or None,
            region_name=download_settings.s3_region or None,
            aws_access_key_id=download_settings.s3_access_key_id,
            aws_secret_access_key=download_settings.s3_secret_access_key,
            config=Config(s3={"addressing_style": addressing_style}),
        )
        _s3_client_cache = (cache_key, client)
    return client


def _upload_s3_file(local_file: Path, download_settings: DownloadSettings, progress_callback=None) -> str:
    if not download_settings.s3_bucket:
        raise ValueError("S3 Bucket 不能为空")
    if not download_settings.s3_access_key_id:
        raise ValueError("S3 Access Key 不能为空")
    if not download_settings.s3_secret_access_key:
        raise ValueError("S3 Secret Key 不能为空")

    try:
        import boto3  # noqa: F401
        from boto3.s3.transfer import S3Transfer, TransferConfig
        from botocore.client import Config  # noqa: F401
    except ImportError as e:
        raise RuntimeError("缺少 boto3 依赖，请重新安装 requirements.txt 或重建镜像") from e

    addressing_style = download_settings.s3_addressing_style
    if addressing_style not in {"auto", "path", "virtual"}:
        addressing_style = "auto"
    chunk_size = max(5, min(int(download_settings.s3_multipart_chunk_mb or 16), 512)) * 1024 * 1024
    concurrency = max(1, min(int(download_settings.s3_max_concurrency or 8), 64))

    client = _get_s3_client(download_settings, addressing_style)

    # 同名冲突处理：远端同大小 → 视为同一文件跳过；不同大小 → 换编号名，绝不覆盖
    local_size = local_file.stat().st_size
    key = None
    for i in range(1000):
        candidate = local_file.name if i == 0 else _numbered_name(local_file.name, i)
        cand_key = _join_s3_key(download_settings.s3_prefix, candidate)
        remote_size = _s3_object_size(client, download_settings.s3_bucket, cand_key)
        if remote_size is None:
            key = cand_key
            break
        if remote_size == local_size or remote_size == -1:
            target_url = _s3_object_url(download_settings, cand_key)
            logger.info("[S3] Remote file exists, skip upload: bucket={} key={}", download_settings.s3_bucket, cand_key)
            return FinalizeResult(target_url, existed=True, verified=remote_size == local_size)
        logger.info("[S3] Remote name conflict (size {} != {}), trying next: {}", remote_size, local_size, cand_key)
    if key is None:
        raise RuntimeError(f"S3 同名对象过多，无法为 {local_file.name} 分配 Key")

    transfer = S3Transfer(
        client,
        TransferConfig(
            multipart_threshold=chunk_size,
            multipart_chunksize=chunk_size,
            max_concurrency=concurrency,
            use_threads=concurrency > 1,
        ),
    )

    uploaded = 0
    progress_lock = threading.Lock()

    def on_progress(delta: int) -> None:
        nonlocal uploaded
        with progress_lock:
            uploaded += int(delta or 0)
            if progress_callback:
                progress_callback(max(0, min(uploaded, local_size)))

    extra_args = {}
    content_type = _path_mime(local_file)
    if content_type:
        extra_args["ContentType"] = content_type
    with transfer:
        transfer.upload_file(
            str(local_file),
            download_settings.s3_bucket,
            key,
            extra_args=extra_args or None,
            callback=on_progress,
        )
    logger.info(
        "[S3] Uploaded {} -> bucket={} key={} chunk={} concurrency={}",
        local_file, download_settings.s3_bucket, key, chunk_size, concurrency,
    )
    return FinalizeResult(_s3_object_url(download_settings, key))


async def finalize_download(local_file: str | Path, progress=None) -> str:
    file_path = Path(local_file)
    download_settings = await get_download_settings()
    if download_settings.target_type == "local":
        return FinalizeResult(str(file_path), target_type="local")

    if progress:
        await progress.reset("正在保存到下载目标", file_path.stat().st_size, stage="uploading")
    progress_callback = getattr(progress, "thread_callback", None) if progress else None
    if download_settings.target_type == "webdav":
        target_url = await run_transfer_thread(_upload_webdav_file, file_path, download_settings, progress_callback)
        logger.info("[WebDAV] Finalized {} -> {}", file_path, target_url)
    elif download_settings.target_type == "s3":
        target_url = await run_transfer_thread(_upload_s3_file, file_path, download_settings, progress_callback)
    else:
        return FinalizeResult(str(file_path), target_type="local")
    if not download_settings.keep_local:
        # existed 且大小已验证一致 → 远端确有同内容文件，本地可删；
        # 大小未知(verified=False)时保守保留，避免误删唯一副本
        if not getattr(target_url, "existed", False) or getattr(target_url, "verified", True):
            file_path.unlink(missing_ok=True)
    return FinalizeResult(
        target_url,
        existed=getattr(target_url, "existed", False),
        verified=getattr(target_url, "verified", True),
        target_type=download_settings.target_type,
    )


def telegram_source_url(chat_id, message_id: int) -> str:
    return f"telegram://{chat_id}/{message_id}"


def _now_cst() -> datetime:
    return datetime.now(TZ_CST)


def _duration_ms(started_at: datetime | None, completed_at: datetime) -> int:
    if not started_at:
        return 0

    if started_at.tzinfo is not None:
        started_at = started_at.astimezone(TZ_CST).replace(tzinfo=None)
    if completed_at.tzinfo is not None:
        completed_at = completed_at.astimezone(TZ_CST).replace(tzinfo=None)

    return max(int((completed_at - started_at).total_seconds() * 1000), 0)


def _path_size(path: str | Path | None) -> int:
    if not path:
        return 0
    try:
        return Path(path).stat().st_size
    except OSError:
        return 0


def _path_mime(path: str | Path | None) -> str:
    if not path:
        return ""
    guessed, _ = mimetypes.guess_type(str(path))
    return guessed or ""


async def create_media_download_record(
    source_type: str,
    trigger_type: str,
    source_url: str = "",
    source_chat: str = "",
    source_message_id: int = 0,
    status: str = "running",
):
    from database import crud
    from database.engine import async_session

    async with async_session() as session:
        return await crud.create_media_download(
            session,
            source_type=source_type,
            trigger_type=trigger_type,
            source_url=source_url,
            source_chat=source_chat,
            source_message_id=source_message_id,
            status=status,
        )


async def queue_media_downloads(sources: list[dict]):
    from database import crud
    from database.engine import async_session

    async with async_session() as session:
        return await crud.create_queued_downloads(session, sources)


async def mark_media_download_completed(
    download_id: int,
    local_path: str | Path,
    target_path: str,
    file_size: int | None = None,
    mime_type: str | None = None,
    source_url: str | None = None,
    attempt: int | None = None,
) -> None:
    from database import crud
    from database.engine import async_session

    completed_at = _now_cst()
    local_path_obj = Path(local_path)
    target_type = getattr(target_path, "target_type", None) or (await get_download_settings()).target_type
    async with async_session() as session:
        item = await crud.get_media_download(session, download_id)
        if not item:
            return
        values = {
            "status": "completed",
            "target_type": target_type,
            "target_path": target_path,
            "local_path": str(local_path_obj),
            "file_name": local_path_obj.name,
            "mime_type": mime_type if mime_type is not None else _path_mime(local_path_obj),
            "file_size": file_size if file_size is not None else _path_size(local_path_obj),
            "error": "",
            "completed_at": completed_at,
            "duration_ms": _duration_ms(item.started_at, completed_at),
            "speed_bps": 0,
            "stage": "",
        }
        final_size = values["file_size"]
        values["downloaded_bytes"] = final_size
        values["total_bytes"] = final_size
        if source_url is not None:
            values["source_url"] = source_url
        await crud.transition_media_download(session, download_id, ["running"], attempt=attempt, **values)


async def mark_media_download_failed(download_id: int, error: str, attempt: int | None = None) -> None:
    from database import crud
    from database.engine import async_session

    completed_at = _now_cst()
    async with async_session() as session:
        item = await crud.get_media_download(session, download_id)
        if not item:
            return
        await crud.transition_media_download(
            session,
            download_id,
            ["queued", "running"],
            attempt=attempt,
            status="failed",
            error=str(error)[:2000],
            completed_at=completed_at,
            duration_ms=_duration_ms(item.started_at, completed_at),
            speed_bps=0,
            stage="",
        )


async def mark_media_download_running(download_id: int, attempt: int | None = None):
    """Queued -> running transition, resetting live progress fields."""
    from database import crud
    from database.engine import async_session

    async with async_session() as session:
        return await crud.transition_media_download(
            session,
            download_id,
            ["queued"],
            attempt=attempt,
            status="running",
            started_at=_now_cst(),
            completed_at=None,
            duration_ms=0,
            error="",
            downloaded_bytes=0,
            speed_bps=0,
            stage="downloading",
        )


async def fail_stale_media_downloads() -> int:
    """服务启动时清理上次进程遗留的 queued/running 记录，允许用户手动重试。"""
    from database import crud
    from database.engine import async_session

    async with async_session() as session:
        return await crud.fail_stale_media_downloads(session, error="服务重启导致下载中断，请重试")


class DownloadRetryConflict(Exception):
    pass


async def queue_media_download_retry(download_id: int, expected_retry_count: int | None = None):
    from database import crud
    from database.engine import async_session
    from database.models import MediaDownload

    async with async_session() as session:
        item = await crud.transition_media_download(
            session,
            download_id,
            ["failed", "completed"],
            attempt=expected_retry_count,
            status="queued",
            error="",
            retry_count=MediaDownload.retry_count + 1,
            target_type="",
            target_path="",
            local_path="",
            file_name="",
            file_size=0,
            mime_type="",
            started_at=None,
            completed_at=None,
            duration_ms=0,
            downloaded_bytes=0,
            total_bytes=0,
            speed_bps=0,
            stage="",
        )
        if item is None and await crud.get_media_download(session, download_id):
            raise DownloadRetryConflict("任务已在排队、运行或已被重试，请刷新后再操作")
        return item


def _source_chat_ref(value: str):
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return value


# 重试与命令、表情任务使用同一套调度和状态转换，强引用保留到任务结束。
_retry_tasks: set[asyncio.Task] = set()


def spawn_media_download_retry(download_id: int, attempt: int) -> None:
    task = asyncio.create_task(retry_media_download(download_id, attempt))
    _retry_tasks.add(task)
    task.add_done_callback(_retry_tasks.discard)


async def retry_media_download(download_id: int, attempt: int | None = None) -> None:
    from bot.handlers.commands import _run_media_download

    try:
        await _run_media_download(download_id, attempt=attempt)
    except Exception:
        logger.exception("[Download] Unexpected retry error id={}", download_id)
