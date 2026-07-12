from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from telethon.errors import (
    FloodWaitError,
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberBannedError,
    PhoneNumberInvalidError,
)

from api.deps import verify_api_key
from api.models import (
    TelegramAuthStatusOut,
    TelegramPasswordIn,
    TelegramSendCodeIn,
    TelegramSignInIn,
    TelegramSignInOut,
)
from bot.client import userbot
from bot.runtime import start_runtime
from config import settings

router = APIRouter(prefix="/telegram-auth", tags=["Telegram Auth"], dependencies=[Depends(verify_api_key)])


@router.get("/status", response_model=TelegramAuthStatusOut)
async def telegram_auth_status():
    await userbot.connect()
    authorized = await userbot.client.is_user_authorized()
    if not authorized:
        return TelegramAuthStatusOut(
            connected=userbot.is_connected,
            authorized=False,
            phone=settings.tg_phone,
        )

    me = await userbot.client.get_me()
    return TelegramAuthStatusOut(
        connected=userbot.is_connected,
        authorized=True,
        user_id=me.id,
        username=me.username,
        first_name=me.first_name,
        phone=settings.tg_phone,
    )


@router.post("/send-code")
async def send_code(body: TelegramSendCodeIn):
    try:
        await userbot.send_login_code(body.phone.strip())
    except FloodWaitError as e:
        raise HTTPException(429, f"发送验证码过于频繁，请等待 {e.seconds} 秒后重试")
    except PhoneNumberBannedError:
        raise HTTPException(400, "该手机号已被 Telegram 封禁")
    except PhoneNumberInvalidError:
        raise HTTPException(400, "手机号格式无效")
    return {"detail": "sent"}


@router.post("/sign-in", response_model=TelegramSignInOut)
async def sign_in(body: TelegramSignInIn):
    try:
        status = await userbot.sign_in_with_code(body.code.strip())
    except FloodWaitError as e:
        raise HTTPException(429, f"操作过于频繁，请等待 {e.seconds} 秒后重试")
    except PhoneCodeInvalidError:
        raise HTTPException(400, "验证码错误")
    except PhoneCodeExpiredError:
        raise HTTPException(400, "验证码已过期，请重新发送")
    except RuntimeError as e:
        raise HTTPException(400, str(e))
    if status == "authorized":
        await start_runtime()
    return TelegramSignInOut(status=status)


@router.post("/password", response_model=TelegramSignInOut)
async def sign_in_password(body: TelegramPasswordIn):
    try:
        await userbot.sign_in_with_password(body.password)
    except FloodWaitError as e:
        raise HTTPException(429, f"操作过于频繁，请等待 {e.seconds} 秒后重试")
    except PasswordHashInvalidError:
        raise HTTPException(400, "两步验证密码错误")
    await start_runtime()
    return TelegramSignInOut(status="authorized")
