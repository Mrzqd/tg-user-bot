from __future__ import annotations

from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from api.deps import verify_api_key
from api.models import MediaDownloadOut, MediaDownloadOverviewOut, MediaDownloadStatsOut
from bot.downloads import (
    DownloadRetryConflict,
    finish_on_cancel,
    get_download_limiter,
    queue_media_download_retry,
    spawn_media_download_retry,
)
from database import crud
from database.engine import async_session

router = APIRouter(prefix="/downloads", tags=["Media Downloads"], dependencies=[Depends(verify_api_key)])
_submitting_retries: set[int] = set()


@router.get("", response_model=list[MediaDownloadOut])
async def list_downloads(
    status: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    async with async_session() as session:
        items = await crud.get_media_downloads(session, status=status, limit=limit, offset=offset)
    return [MediaDownloadOut.model_validate(item) for item in items]


async def _stats_out(data: dict) -> MediaDownloadStatsOut:
    limiter = await get_download_limiter()
    counts = data.pop("counts")
    return MediaDownloadStatsOut(max_concurrent=limiter.limit, **counts, **data)


@router.get("/stats", response_model=MediaDownloadStatsOut)
async def download_stats():
    async with async_session() as session:
        data = await crud.get_media_download_stats(session)
    return await _stats_out(data)


@router.get("/overview", response_model=MediaDownloadOverviewOut)
async def download_overview(
    status: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    async with async_session() as session:
        items, data = await crud.get_media_download_overview(session, status, limit, offset)
    return MediaDownloadOverviewOut(items=items, stats=await _stats_out(data))


@router.post("/{download_id}/retry", response_model=MediaDownloadOut)
async def retry_download(download_id: int, retry_count: Annotated[int | None, Query(ge=0)] = None):
    # 同一批请求可能在数据库锁上等待到首个任务已经完成。先拦截同进程的重叠提交。
    if download_id in _submitting_retries:
        raise HTTPException(status_code=409, detail="正在提交该任务的重试")

    async def enqueue():
        item = await queue_media_download_retry(download_id, retry_count)
        if item:
            spawn_media_download_retry(download_id, item.retry_count)
        return item

    _submitting_retries.add(download_id)
    try:
        item = await finish_on_cancel(enqueue())
    except DownloadRetryConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    finally:
        _submitting_retries.discard(download_id)
    if not item:
        raise HTTPException(status_code=404, detail="下载记录不存在")

    return MediaDownloadOut.model_validate(item)
