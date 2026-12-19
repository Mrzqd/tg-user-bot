from __future__ import annotations

from datetime import datetime, timedelta
from typing import Sequence

from sqlalchemy import case, func, select, true, update, delete
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Bundle, aliased, with_expression

from database.models import AppSetting, MonitoredGroup, KeywordRule, ScheduledMessage, MessageLog, MediaDownload, _now_cst


# ──────────────────────── MonitoredGroup ────────────────────────

class GroupAlreadyMonitoredError(Exception):
    """Raised when a monitored group is already active."""


async def get_active_groups(session: AsyncSession) -> Sequence[MonitoredGroup]:
    result = await session.execute(
        select(MonitoredGroup).where(MonitoredGroup.is_active == True)  # noqa: E712
    )
    return result.scalars().all()


async def get_all_groups(session: AsyncSession) -> Sequence[MonitoredGroup]:
    result = await session.execute(
        select(MonitoredGroup).order_by(MonitoredGroup.id.desc())
    )
    return result.scalars().all()


async def add_group(session: AsyncSession, chat_id: int, title: str = "") -> MonitoredGroup:
    result = await session.execute(
        select(MonitoredGroup).where(MonitoredGroup.chat_id == chat_id)
    )
    existing = result.scalar_one_or_none()
    if existing:
        if existing.is_active:
            raise GroupAlreadyMonitoredError(str(chat_id))
        existing.title = title or existing.title
        existing.is_active = True
        existing.updated_at = _now_cst()
        await session.commit()
        await session.refresh(existing)
        return existing

    group = MonitoredGroup(chat_id=chat_id, title=title, is_active=True)
    session.add(group)
    await session.commit()
    await session.refresh(group)
    return group


async def remove_group(session: AsyncSession, chat_id: int) -> bool:
    result = await session.execute(
        delete(MonitoredGroup).where(MonitoredGroup.chat_id == chat_id)
    )
    await session.commit()
    return result.rowcount > 0


async def toggle_group(session: AsyncSession, chat_id: int, is_active: bool) -> bool:
    result = await session.execute(
        update(MonitoredGroup)
        .where(MonitoredGroup.chat_id == chat_id)
        .values(is_active=is_active)
    )
    await session.commit()
    return result.rowcount > 0


# ──────────────────────── KeywordRule ────────────────────────

async def get_active_rules(session: AsyncSession, chat_id: int = 0) -> Sequence[KeywordRule]:
    stmt = select(KeywordRule).where(KeywordRule.is_active == True)  # noqa: E712
    if chat_id:
        stmt = stmt.where((KeywordRule.chat_id == chat_id) | (KeywordRule.chat_id == 0))
    result = await session.execute(stmt)
    return result.scalars().all()


async def get_all_rules(session: AsyncSession) -> Sequence[KeywordRule]:
    result = await session.execute(select(KeywordRule).order_by(KeywordRule.id.desc()))
    return result.scalars().all()


async def get_rule(session: AsyncSession, rule_id: int) -> KeywordRule | None:
    return await session.get(KeywordRule, rule_id)


async def add_rule(
    session: AsyncSession, keyword: str, reply_text: str,
    chat_id: int = 0, topic_id: int = 0, is_regex: bool = False,
    no_quote: bool = False, reply_delay: int = 0, delete_after: int = 0,
    action: str = "reply", click_text: str = "", condition: str = "",
) -> KeywordRule:
    rule = KeywordRule(
        chat_id=chat_id, topic_id=topic_id, keyword=keyword,
        reply_text=reply_text, action=action, click_text=click_text,
        condition=condition, is_regex=is_regex, no_quote=no_quote,
        reply_delay=reply_delay, delete_after=delete_after,
    )
    session.add(rule)
    await session.commit()
    await session.refresh(rule)
    return rule


async def delete_rule(session: AsyncSession, rule_id: int) -> bool:
    result = await session.execute(delete(KeywordRule).where(KeywordRule.id == rule_id))
    await session.commit()
    return result.rowcount > 0


async def update_rule(
    session: AsyncSession, rule_id: int, **kwargs,
) -> KeywordRule | None:
    result = await session.execute(
        select(KeywordRule).where(KeywordRule.id == rule_id)
    )
    rule = result.scalar_one_or_none()
    if not rule:
        return None
    for k, v in kwargs.items():
        if hasattr(rule, k):
            setattr(rule, k, v)
    await session.commit()
    await session.refresh(rule)
    return rule


async def toggle_rule(session: AsyncSession, rule_id: int, is_active: bool) -> bool:
    result = await session.execute(
        update(KeywordRule).where(KeywordRule.id == rule_id).values(is_active=is_active)
    )
    await session.commit()
    return result.rowcount > 0


# ──────────────────────── ScheduledMessage ────────────────────────

async def get_active_schedules(session: AsyncSession) -> Sequence[ScheduledMessage]:
    result = await session.execute(
        select(ScheduledMessage).where(ScheduledMessage.is_active == True)  # noqa: E712
    )
    return result.scalars().all()


async def get_all_schedules(session: AsyncSession) -> Sequence[ScheduledMessage]:
    result = await session.execute(select(ScheduledMessage).order_by(ScheduledMessage.id.desc()))
    return result.scalars().all()


async def add_schedule(
    session: AsyncSession, chat_id: int, text: str,
    cron_expr: str | None = None, run_at: datetime | None = None,
    delete_after: int = 0, topic_id: int = 0,
) -> ScheduledMessage:
    msg = ScheduledMessage(
        chat_id=chat_id, topic_id=topic_id, text=text,
        cron_expr=cron_expr, run_at=run_at,
        delete_after=delete_after,
    )
    session.add(msg)
    await session.commit()
    await session.refresh(msg)
    return msg


async def delete_schedule(session: AsyncSession, schedule_id: int) -> bool:
    result = await session.execute(
        delete(ScheduledMessage).where(ScheduledMessage.id == schedule_id)
    )
    await session.commit()
    return result.rowcount > 0


async def toggle_schedule(session: AsyncSession, schedule_id: int, is_active: bool) -> bool:
    result = await session.execute(
        update(ScheduledMessage)
        .where(ScheduledMessage.id == schedule_id)
        .values(is_active=is_active)
    )
    await session.commit()
    return result.rowcount > 0


async def update_schedule(
    session: AsyncSession, schedule_id: int, **kwargs,
) -> ScheduledMessage | None:
    result = await session.execute(
        select(ScheduledMessage).where(ScheduledMessage.id == schedule_id)
    )
    sched = result.scalar_one_or_none()
    if not sched:
        return None
    for k, v in kwargs.items():
        if hasattr(sched, k):
            setattr(sched, k, v)
    await session.commit()
    await session.refresh(sched)
    return sched


async def update_schedule_last_sent(session: AsyncSession, schedule_id: int) -> None:
    await session.execute(
        update(ScheduledMessage)
        .where(ScheduledMessage.id == schedule_id)
        .values(last_sent_at=_now_cst())
    )
    await session.commit()


# ──────────────────────── MessageLog ────────────────────────

async def log_message(
    session: AsyncSession, chat_id: int, sender_id: int,
    sender_name: str, text: str | None, message_id: int,
    topic_id: int = 0,
) -> None:
    entry = MessageLog(
        chat_id=chat_id, topic_id=topic_id, sender_id=sender_id,
        sender_name=sender_name, text=text, message_id=message_id,
    )
    session.add(entry)
    await session.commit()


async def get_message_logs(
    session: AsyncSession, chat_id: int | None = None, limit: int = 50, offset: int = 0,
) -> Sequence[MessageLog]:
    stmt = select(MessageLog).order_by(MessageLog.id.desc()).limit(limit).offset(offset)
    if chat_id:
        stmt = stmt.where(MessageLog.chat_id == chat_id)
    result = await session.execute(stmt)
    return result.scalars().all()


async def delete_message_logs_before(session: AsyncSession, cutoff: datetime) -> int:
    result = await session.execute(
        delete(MessageLog).where(MessageLog.created_at < cutoff)
    )
    await session.commit()
    return result.rowcount or 0


# ──────────────────────── MediaDownload ────────────────────────

def _live_speed(model=MediaDownload):
    # 传输停顿时进度回调也会停止，不能一直显示上一次采样的速度。
    cutoff = _now_cst() - timedelta(seconds=10)
    return case(
        ((model.status == "running") & (model.updated_at >= cutoff), model.speed_bps),
        else_=0,
    )


async def create_queued_downloads(session: AsyncSession, sources: Sequence[dict]) -> list[MediaDownload]:
    """Publish a whole album or URL batch in one transaction."""
    items = [MediaDownload(**source, status="queued") for source in sources]
    session.add_all(items)
    await session.commit()
    return items


async def cancel_queued_downloads(session: AsyncSession, ids: Sequence[int]) -> None:
    """只清理当前批次尚未启动的首次下载，后续重试有独立的生命周期。"""
    await session.execute(
        update(MediaDownload)
        .where(MediaDownload.id.in_(ids), MediaDownload.status == "queued", MediaDownload.retry_count == 0)
        .values(status="failed", error="任务已取消，请重试", completed_at=_now_cst())
    )
    await session.commit()


async def create_media_download(
    session: AsyncSession,
    source_type: str,
    trigger_type: str,
    source_url: str = "",
    source_chat: str = "",
    source_message_id: int = 0,
    status: str = "queued",
) -> MediaDownload:
    item = MediaDownload(
        source_type=source_type,
        trigger_type=trigger_type,
        source_url=source_url,
        source_chat=source_chat,
        source_message_id=source_message_id,
        status=status,
        started_at=_now_cst() if status == "running" else None,
        stage="downloading" if status == "running" else "",
    )
    session.add(item)
    await session.commit()
    await session.refresh(item)
    return item


async def get_media_download(session: AsyncSession, download_id: int) -> MediaDownload | None:
    result = await session.execute(select(MediaDownload).where(MediaDownload.id == download_id))
    return result.scalar_one_or_none()


def _download_page(status: str | None, limit: int, offset: int):
    stmt = select(MediaDownload).order_by(MediaDownload.id.desc()).limit(limit).offset(offset)
    if status in {"downloading", "uploading"}:
        uploading = MediaDownload.stage == "uploading"
        stmt = stmt.where(MediaDownload.status == "running", uploading if status == "uploading" else ~uploading)
    elif status:
        stmt = stmt.where(MediaDownload.status == status)
    return stmt


async def get_media_downloads(
    session: AsyncSession,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> Sequence[MediaDownload]:
    stmt = _download_page(status, limit, offset).options(with_expression(MediaDownload.speed_bps, _live_speed()))
    result = await session.execute(stmt)
    return result.scalars().all()


async def update_media_download(
    session: AsyncSession,
    download_id: int,
    **kwargs,
) -> MediaDownload | None:
    item = await get_media_download(session, download_id)
    if not item:
        return None
    for key, value in kwargs.items():
        if hasattr(item, key):
            setattr(item, key, value)
    item.updated_at = _now_cst()
    await session.commit()
    await session.refresh(item)
    return item


async def transition_media_download(
    session: AsyncSession,
    download_id: int,
    from_statuses: Sequence[str],
    *,
    attempt: int | None = None,
    **values,
) -> MediaDownload | None:
    """只有成功切换状态的调用者才能继续执行该次任务。"""
    stmt = update(MediaDownload).where(
        MediaDownload.id == download_id, MediaDownload.status.in_(from_statuses)
    )
    if attempt is not None:
        stmt = stmt.where(MediaDownload.retry_count == attempt)
    result = await session.execute(
        stmt.values(**values, updated_at=_now_cst()).execution_options(synchronize_session=False)
    )
    item = None
    if result.rowcount:
        item = await session.get(MediaDownload, download_id, populate_existing=True)
    await session.commit()
    return item


async def update_media_download_progress(
    session: AsyncSession,
    download_id: int,
    downloaded_bytes: int,
    total_bytes: int,
    speed_bps: int,
    stage: str,
    attempt: int | None = None,
) -> None:
    """High-frequency live progress write; only touches rows still running."""
    stmt = update(MediaDownload).where(MediaDownload.id == download_id, MediaDownload.status == "running")
    if attempt is not None:
        stmt = stmt.where(MediaDownload.retry_count == attempt)
    if stage == "downloading":
        stmt = stmt.where(MediaDownload.stage != "uploading")
    await session.execute(
        stmt.values(
            downloaded_bytes=downloaded_bytes,
            total_bytes=total_bytes,
            speed_bps=speed_bps,
            stage=stage,
            updated_at=_now_cst(),
        )
    )
    await session.commit()


def _download_stats_query():
    status = MediaDownload.status
    uploading = (status == "running") & (MediaDownload.stage == "uploading")
    speed = _live_speed()
    return select(
        func.count().label("total"),
        *(func.count(case((status == value, 1))).label(value) for value in ("queued", "running", "completed", "failed")),
        func.count(case((uploading, 1))).label("uploading"),
        func.coalesce(func.sum(case((status == "completed", MediaDownload.file_size), else_=0)), 0).label("completed_bytes"),
        func.coalesce(func.sum(speed), 0).label("total_speed_bps"),
        func.coalesce(func.sum(case((uploading, speed), else_=0)), 0).label("upload_speed_bps"),
    )


def _download_stats(row) -> dict:
    return {
        "counts": {name: getattr(row, name) for name in ("queued", "running", "completed", "failed")},
        "total": row.total,
        "completed_bytes": row.completed_bytes,
        "downloading": row.running - row.uploading,
        "uploading": row.uploading,
        "download_speed_bps": int(row.total_speed_bps - row.upload_speed_bps),
        "upload_speed_bps": int(row.upload_speed_bps),
        "total_speed_bps": int(row.total_speed_bps),
    }


async def get_media_download_stats(session: AsyncSession) -> dict:
    result = await session.execute(_download_stats_query())
    return _download_stats(result.one())


async def get_media_download_overview(session: AsyncSession, status: str | None, limit: int, offset: int):
    """列表与全局统计读取同一个快照，筛选后列表为空时也返回统计。"""
    stats = _download_stats_query().subquery()
    page = aliased(MediaDownload, _download_page(status, limit, offset).subquery())
    stmt = (
        select(page, Bundle("stats", *stats.c))
        .select_from(stats).outerjoin(page, true())
        .options(with_expression(page.speed_bps, _live_speed(page)))
        .order_by(page.id.desc())
    )
    rows = (await session.execute(stmt)).all()
    return [item for item, _ in rows if item is not None], _download_stats(rows[0].stats)


async def fail_stale_media_downloads(session: AsyncSession, error: str) -> int:
    """Mark queued/running rows left over from a previous process run as failed."""
    result = await session.execute(
        update(MediaDownload)
        .where(MediaDownload.status.in_(["pending", "queued", "running"]))
        .values(status="failed", error=error, speed_bps=0, stage="", completed_at=_now_cst(), updated_at=_now_cst())
    )
    await session.commit()
    return result.rowcount or 0


# ──────────────────────── AppSetting ────────────────────────

async def get_setting(session: AsyncSession, key: str) -> str | None:
    result = await session.execute(select(AppSetting).where(AppSetting.key == key))
    setting = result.scalar_one_or_none()
    return setting.value if setting else None


async def get_settings(session: AsyncSession, keys: Sequence[str]) -> dict[str, str]:
    if not keys:
        return {}
    result = await session.execute(select(AppSetting).where(AppSetting.key.in_(keys)))
    return {item.key: item.value for item in result.scalars().all()}


async def set_setting(session: AsyncSession, key: str, value: str) -> AppSetting:
    result = await session.execute(select(AppSetting).where(AppSetting.key == key))
    setting = result.scalar_one_or_none()
    if setting:
        setting.value = value
        setting.updated_at = _now_cst()
    else:
        setting = AppSetting(key=key, value=value)
        session.add(setting)
    await session.commit()
    await session.refresh(setting)
    return setting


async def set_settings(session: AsyncSession, values: dict[str, str]) -> None:
    for key, value in values.items():
        result = await session.execute(select(AppSetting).where(AppSetting.key == key))
        setting = result.scalar_one_or_none()
        if setting:
            setting.value = value
            setting.updated_at = _now_cst()
        else:
            session.add(AppSetting(key=key, value=value))
    await session.commit()
