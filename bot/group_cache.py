"""内存缓存活跃监控群组 ID，避免消息热路径每条都查库。

监听器对所有会话的 incoming 消息触发，绝大多数不在监控列表内；
缓存活跃群 ID 集合，仅在群组增删/启停时失效重建。
"""
from __future__ import annotations

import asyncio

from database.engine import async_session
from database import crud

_active_ids: set[int] | None = None
_version = 0
_lock = asyncio.Lock()


async def get_active_group_ids() -> set[int]:
    global _active_ids
    cached = _active_ids
    if cached is not None:
        return cached
    async with _lock:
        if _active_ids is not None:
            return _active_ids
        version = _version
        async with async_session() as session:
            groups = await crud.get_active_groups(session)
        ids = {g.chat_id for g in groups}
        # 加载期间若发生 invalidate，丢弃本次结果，避免陈旧集合驻留缓存
        if version == _version:
            _active_ids = ids
        return ids


def invalidate() -> None:
    """群组增删/启停后调用，下次读取时重建缓存。"""
    global _active_ids, _version
    _active_ids = None
    _version += 1
