from __future__ import annotations

import asyncio
import logging
import os
import re
from typing import Any

import yt_dlp
from dotenv import load_dotenv
import sentry_sdk
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes
from telethon import TelegramClient
from telethon.sessions import StringSession
from pytgcalls import PyTgCalls
from pytgcalls.types import MediaStream

load_dotenv()
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("pulse-music")

# Sentry is enabled when SENTRY_DSN is configured in the hosting environment.
# Keep the DSN out of the source code and Git history.
sentry_sdk.init(
    dsn=os.getenv("SENTRY_DSN") or None,
    environment=os.getenv("SENTRY_ENVIRONMENT", "production"),
    send_default_pii=False,
    traces_sample_rate=0.1,
    enable_logs=True,
)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
API_ID = os.getenv("API_ID", "").strip()
API_HASH = os.getenv("API_HASH", "").strip()
SESSION_STRING = os.getenv("SESSION_STRING", "").strip()
OWNER_ID = int(os.getenv("OWNER_ID", "0") or 0)

user_client: TelegramClient | None = None
voice_calls: PyTgCalls | None = None
play_locks: dict[int, asyncio.Lock] = {}
active_tracks: dict[int, dict[str, Any]] = {}


def playback_panel(paused: bool = False) -> InlineKeyboardMarkup:
    toggle = InlineKeyboardButton(
        "▶️ ادامه" if paused else "⏸ مکث",
        callback_data="pulse:resume" if paused else "pulse:pause",
    )
    return InlineKeyboardMarkup([
        [toggle, InlineKeyboardButton("⏹ توقف", callback_data="pulse:stop")],
    ])


def validate_config() -> None:
    missing = [
        key for key, value in {
            "BOT_TOKEN": BOT_TOKEN,
            "API_ID": API_ID,
            "API_HASH": API_HASH,
            "SESSION_STRING": SESSION_STRING,
        }.items() if not value
    ]
    if missing:
        raise RuntimeError("متغیرهای محیطی تنظیم نشده‌اند: " + ", ".join(missing))


def is_group(update: Update) -> bool:
    chat = update.effective_chat
    return bool(chat and chat.type in (ChatType.GROUP, ChatType.SUPERGROUP))


def extract_audio(query: str) -> dict[str, Any]:
    options = {
        "quiet": True,
        "no_warnings": True,
        "format": "bestaudio/best",
        "noplaylist": True,
        "default_search": "ytsearch1",
        "skip_download": True,
    }
    with yt_dlp.YoutubeDL(options) as ydl:
        data = ydl.extract_info(query, download=False)
    if data and data.get("entries") is not None:
        entries = [item for item in data["entries"] if item]
        if not entries:
            raise ValueError("نتیجه‌ای برای این جست‌وجو پیدا نشد.")
        data = entries[0]
    if not data or not data.get("url"):
        raise ValueError("آدرس پخش برای این آهنگ پیدا نشد.")
    return data


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "🎵 PULSE-MUSIC روشن است.\nبرای دیدن فرمان‌ها /help را بزن."
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "🎧 راهنمای PULSE-MUSIC\n\n"
        "/music نام آهنگ یا خواننده — جست‌وجو و پخش در ویس‌چت\n"
        "/play عبارت یا لینک — پخش در ویس‌چت\n"
        "/pause — مکث پخش\n"
        "/resume — ادامه پخش\n"
        "/stop — توقف پخش\n"
        "/leave — خروج اکانت پخش از ویس‌چت"
    )


async def do_play(update: Update, query: str) -> None:
    message = update.effective_message
    chat = update.effective_chat
    if not is_group(update):
        await message.reply_text("این فرمان را داخل گروه دارای Voice Chat اجرا کن.")
        return
    if not query:
        await message.reply_text("نام آهنگ یا لینک را بعد از فرمان بنویس.")
        return

    status = await message.reply_text("🔎 در حال پیدا کردن آهنگ و آماده‌سازی پخش…")
    try:
        info = await asyncio.to_thread(extract_audio, query)
        lock = play_locks.setdefault(chat.id, asyncio.Lock())
        async with lock:
            await voice_calls.play(chat.id, MediaStream(info["url"]))
        title = info.get("title") or query
        active_tracks[chat.id] = {"title": title, "paused": False}
        await status.edit_text(
            f"🎵 اکنون در ویس‌چت در حال پخش است\n\n{title}\n\n"
            "🟢 وضعیت: در حال پخش\n🔊 محل پخش: گروه",
            reply_markup=playback_panel(),
        )
    except Exception as exc:
        log.exception("Playback failed for chat %s", chat.id)
        await status.edit_text(
            "❌ پخش شروع نشد. بررسی کن اکانت پخش‌کننده عضو گروه باشد، "
            "Voice Chat فعال باشد و اکانت اجازه اتصال داشته باشد.\n"
            f"جزئیات: {str(exc)[:700]}"
        )


async def music(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await do_play(update, " ".join(context.args).strip())


async def play(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await do_play(update, " ".join(context.args).strip())


async def voice_action(update: Update, action: str) -> None:
    message = update.effective_message
    chat = update.effective_chat
    if not is_group(update):
        await message.reply_text("این فرمان فقط داخل گروه قابل استفاده است.")
        return
    try:
        if action == "pause":
            await voice_calls.pause(chat.id)
            reply = "⏸ پخش مکث شد."
        elif action == "resume":
            await voice_calls.resume(chat.id)
            reply = "▶️ پخش ادامه پیدا کرد."
        else:
            await voice_calls.leave_call(chat.id)
            reply = "⏹ پخش متوقف شد و اکانت از ویس‌چت خارج شد."
        await message.reply_text(reply)
    except Exception as exc:
        log.exception("Voice command %s failed", action)
        await message.reply_text(f"❌ اجرای فرمان ناموفق بود: {str(exc)[:500]}")


async def playback_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or query.message is None:
        return
    await query.answer()
    chat_id = query.message.chat.id
    action = (query.data or "").split(":", 1)[-1]
    track = active_tracks.get(chat_id)
    if not track:
        await query.edit_message_text("ℹ️ پخشی برای کنترل وجود ندارد.")
        return
    try:
        if action == "pause":
            await voice_calls.pause(chat_id)
            track["paused"] = True
            await query.edit_message_text(
                f"🎵 {track['title']}\\n\\n⏸ وضعیت: مکث شده",
                reply_markup=playback_panel(paused=True),
            )
        elif action == "resume":
            await voice_calls.resume(chat_id)
            track["paused"] = False
            await query.edit_message_text(
                f"🎵 {track['title']}\\n\\n🟢 وضعیت: در حال پخش",
                reply_markup=playback_panel(),
            )
        elif action == "stop":
            await voice_calls.leave_call(chat_id)
            active_tracks.pop(chat_id, None)
            await query.edit_message_text("⏹ پخش متوقف شد.")
        else:
            await query.answer("این دکمه شناخته نشد.", show_alert=True)
    except Exception as exc:
        log.exception("Playback panel action %s failed for chat %s", action, chat_id)
        await query.answer(f"خطا در اجرای فرمان: {str(exc)[:180]}", show_alert=True)


async def pause(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await voice_action(update, "pause")


async def resume(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await voice_action(update, "resume")


async def stop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await voice_action(update, "stop")


async def leave(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await voice_action(update, "leave")


async def post_init(application: Application) -> None:
    global user_client, voice_calls
    user_client = TelegramClient(StringSession(SESSION_STRING), int(API_ID), API_HASH)
    await user_client.connect()
    if not await user_client.is_user_authorized():
        raise RuntimeError("SESSION_STRING معتبر نیست؛ نشست اکانت پخش باید دوباره ساخته شود.")
    voice_calls = PyTgCalls(user_client)
    await voice_calls.start()
    log.info("PULSE-MUSIC voice account connected.")


async def post_shutdown(application: Application) -> None:
    if voice_calls is not None:
        try:
            await voice_calls.stop()
        except Exception:
            log.exception("Error stopping PyTgCalls")
    if user_client is not None and user_client.is_connected():
        await user_client.disconnect()


def main() -> None:
    validate_config()
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).post_shutdown(post_shutdown).build()
    app.add_handler(CallbackQueryHandler(playback_callback, pattern=r"^pulse:(pause|resume|stop)$"))
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler(["music", "m"], music))
    app.add_handler(CommandHandler(["play", "p"], play))
    app.add_handler(CommandHandler("pause", pause))
    app.add_handler(CommandHandler("resume", resume))
    app.add_handler(CommandHandler("stop", stop))
    app.add_handler(CommandHandler("leave", leave))
    log.info("Starting PULSE-MUSIC polling bot.")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
