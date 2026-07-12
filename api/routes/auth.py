from __future__ import annotations

import asyncio
import hmac
import json
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from fastapi import APIRouter, HTTPException, Request as FastAPIRequest

from api.deps import create_access_token
from api.models import WebAuthConfigOut, WebLoginIn, WebLoginOut
from config import settings

router = APIRouter(prefix="/auth", tags=["Auth"])

# 内存级登录失败限流：不依赖 Turnstile 是否启用，防暴力猜密码
_MAX_FAILURES = 5
_WINDOW_SECONDS = 60.0
_failed_attempts: dict[str, list[float]] = {}


def _prune_failures(now: float) -> None:
    for ip in list(_failed_attempts):
        recent = [t for t in _failed_attempts[ip] if now - t < _WINDOW_SECONDS]
        if recent:
            _failed_attempts[ip] = recent
        else:
            del _failed_attempts[ip]


def _is_rate_limited(ip: str) -> bool:
    now = time.monotonic()
    _prune_failures(now)
    return len(_failed_attempts.get(ip, [])) >= _MAX_FAILURES


def _record_failure(ip: str) -> None:
    _failed_attempts.setdefault(ip, []).append(time.monotonic())


def _verify_turnstile(token: str, remote_ip: str | None = None) -> bool:
    if not settings.turnstile_secret_key:
        return True
    if not token:
        return False

    data = {
        "secret": settings.turnstile_secret_key,
        "response": token,
    }
    if remote_ip:
        data["remoteip"] = remote_ip

    req = Request(
        "https://challenges.cloudflare.com/turnstile/v0/siteverify",
        data=urlencode(data).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urlopen(req, timeout=15) as resp:
        body = json.loads(resp.read().decode())
    return bool(body.get("success"))


@router.get("/config", response_model=WebAuthConfigOut)
async def get_auth_config():
    return WebAuthConfigOut(
        turnstile_site_key=settings.turnstile_site_key,
        turnstile_required=bool(settings.turnstile_secret_key),
    )


@router.post("/login", response_model=WebLoginOut)
async def login(body: WebLoginIn, request: FastAPIRequest):
    remote_ip = request.client.host if request.client else "unknown"
    if _is_rate_limited(remote_ip):
        raise HTTPException(status_code=429, detail="尝试次数过多，请稍后再试")

    # 先过人机校验，防止无 Turnstile 令牌的自动化暴力猜密码
    if not await asyncio.to_thread(_verify_turnstile, body.turnstile_token, remote_ip if remote_ip != "unknown" else None):
        raise HTTPException(status_code=403, detail="Turnstile 校验失败")

    expected_password = settings.web_password or settings.api_secret_key
    user_ok = hmac.compare_digest(body.username.encode(), settings.web_username.encode())
    pass_ok = hmac.compare_digest(body.password.encode(), expected_password.encode())
    if not (user_ok and pass_ok):
        _record_failure(remote_ip)
        raise HTTPException(status_code=401, detail="用户名或密码错误")

    token, expires_in = create_access_token(body.username)
    return WebLoginOut(
        access_token=token,
        expires_in=expires_in,
        turnstile_site_key=settings.turnstile_site_key,
    )
