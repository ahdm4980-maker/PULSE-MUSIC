from __future__ import annotations

import asyncio
import logging
import json
import os
import re
from typing import Any
import tempfile
import time

import yt_dlp
from dotenv import load_dotenv
import sentry_sdk
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters
from telethon import TelegramClient
from telethon.sessions import StringSession

from music_queue import MusicQueueStore, QueueFullError
from pytgcalls import PyTgCalls
from pytgcalls import filters as pytgcalls_filters
from pytgcalls.types import MediaStream, StreamEnded
from pytgcalls.types.raw import VideoParameters

load_dotenv()
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("pulse-music")

# Temporarily expose FFmpeg video-conversion diagnostics from PyTgCalls.
logging.getLogger("ffmpeg").setLevel(logging.INFO)
# HTTPX INFO messages contain full Telegram API URLs, including bot credentials.
for _logger_name in ("httpx", "httpcore", "telegram.request", "telegram.ext.ExtBot"):
    logging.getLogger(_logger_name).setLevel(logging.WARNING)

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
PLAYER_ADMINS_FILE = os.getenv("PLAYER_ADMINS_FILE", "player_admins.json")
player_admins: dict[str, set[int]] = {}
music_queue = MusicQueueStore(os.getenv("MUSIC_QUEUE_DB", "music_queue.sqlite3"))
queue_locks: dict[int, asyncio.Lock] = {}
telegram_bot = None
suppress_end_until: dict[int, float] = {}


def load_player_admins() -> None:
    global player_admins
    try:
        with open(PLAYER_ADMINS_FILE, "r", encoding="utf-8") as file:
            raw = json.load(file)
        player_admins = {
            str(chat_id): {int(user_id) for user_id in user_ids}
            for chat_id, user_ids in raw.items()
            if isinstance(user_ids, list)
        }
    except FileNotFoundError:
        player_admins = {}
    except Exception:
        log.exception("Could not load player admins; starting with an empty list")
        player_admins = {}


def save_player_admins() -> None:
    temporary = PLAYER_ADMINS_FILE + ".tmp"
    with open(temporary, "w", encoding="utf-8") as file:
        json.dump({chat_id: sorted(ids) for chat_id, ids in player_admins.items()}, file, ensure_ascii=False)
    os.replace(temporary, PLAYER_ADMINS_FILE)


async def is_group_owner(context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int) -> bool:
    try:
        member = await context.bot.get_chat_member(chat_id, user_id)
        return member.status == "creator"
    except Exception:
        log.exception("Could not verify group owner %s in chat %s", user_id, chat_id)
        return False


async def has_player_access(update: Update, context: ContextTypes.DEFAULT_TYPE, user_id: int | None = None) -> bool:
    chat = update.effective_chat
    actor = user_id or (update.effective_user.id if update.effective_user else 0)
    if not chat or not is_group(update):
        return False
    if OWNER_ID and actor == OWNER_ID:
        return True
    if await is_group_owner(context, chat.id, actor):
        return True
    return actor in player_admins.get(str(chat.id), set())


async def require_player_access(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    if await has_player_access(update, context):
        return True
    message = update.effective_message
    if message:
        await message.reply_text("⛔ فقط مالک گروه، سازنده ربات و مدیران پلیر اجازه کنترل موزیک را دارند.")
    return False


async def manage_player_admin(update: Update, context: ContextTypes.DEFAULT_TYPE, promote: bool) -> None:
    message = update.effective_message
    chat = update.effective_chat
    actor = update.effective_user
    if not message or not chat or not is_group(update):
        if message:
            await message.reply_text("این دستور فقط داخل گروه قابل استفاده است.")
        return
    allowed = bool(actor and OWNER_ID and actor.id == OWNER_ID)
    if not allowed and actor:
        allowed = await is_group_owner(context, chat.id, actor.id)
    if not allowed:
        await message.reply_text("⛔ فقط سازنده ربات یا مالک همین گروه اجازه اجرای این دستور را دارد.")
        return
    replied = message.reply_to_message
    target = replied.from_user if replied else None
    if not target:
        await message.reply_text("برای این دستور باید روی پیام خودِ شخص ریپلای کنی.")
        return
    if target.is_bot:
        await message.reply_text("حساب‌های رباتی نمی‌توانند مدیر پلیر شوند.")
        return
    admins = player_admins.setdefault(str(chat.id), set())
    if promote:
        if target.id in admins:
            await message.reply_text(f"ℹ️ {target.full_name} از قبل مدیر پلیر است.")
            return
        admins.add(target.id)
        result = f"✅ کاربر {target.full_name} به لیست مدیران پلیر افزوده شد."
    else:
        if target.id not in admins:
            await message.reply_text(f"ℹ️ {target.full_name} مدیر پلیر نیست.")
            return
        admins.remove(target.id)
        result = f"✅ دسترسی مدیریت پلیر از {target.full_name} گرفته شد."
    if not admins:
        player_admins.pop(str(chat.id), None)
    save_player_admins()
    await message.reply_text(result)


async def promote_music(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await manage_player_admin(update, context, True)


async def demote_music(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await manage_player_admin(update, context, False)


def format_time(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def playback_panel(track: dict[str, Any]) -> InlineKeyboardMarkup:
    paused = bool(track.get("paused"))
    volume = int(track.get("volume", 100))
    speed = float(track.get("speed", 1.0))
    toggle = InlineKeyboardButton(
        "▶️ ادامه" if paused else "⏸ مکث",
        callback_data="pulse:resume" if paused else "pulse:pause",
    )
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("⏪ ۳۰ ثانیه", callback_data="pulse:seek:-30"),
            InlineKeyboardButton("⏩ ۳۰ ثانیه", callback_data="pulse:seek:30"),
        ],
        [toggle, InlineKeyboardButton("⏹ توقف", callback_data="pulse:stop")],
        [InlineKeyboardButton("⏭ آهنگ بعدی", callback_data="pulse:skip"), InlineKeyboardButton("📜 صف پخش", callback_data="pulse:queue")],
        [
            InlineKeyboardButton("➖ ۵", callback_data="pulse:volume:-5"),
            InlineKeyboardButton(f"🔊 {volume}٪", callback_data="pulse:refresh"),
            InlineKeyboardButton("➕ ۵", callback_data="pulse:volume:5"),
        ],
        [
            InlineKeyboardButton("🐢 سرعت", callback_data="pulse:speed:-0.1"),
            InlineKeyboardButton(f"⚡ {speed:.1f}x", callback_data="pulse:refresh"),
            InlineKeyboardButton("🚀 سرعت", callback_data="pulse:speed:0.1"),
        ],
        [
            InlineKeyboardButton("🔕 بی‌صدا", callback_data="pulse:mute"),
            InlineKeyboardButton("✖️ بستن پنل", callback_data="pulse:close"),
        ],
    ])


async def panel_text(chat_id: int, track: dict[str, Any]) -> str:
    elapsed = float(track.get("offset", 0))
    if not track.get("paused"):
        try:
            elapsed += float(await voice_calls.time(chat_id))
        except Exception:
            pass
    duration = int(track.get("duration", 0))
    if duration:
        elapsed = min(elapsed, duration)
        filled = min(10, int((elapsed / duration) * 10))
        bar = "●" + "━" * filled + "○" + "─" * (9 - filled)
        timing = f"{format_time(elapsed)} {bar} {format_time(duration)}"
    else:
        timing = f"زمان پخش: {format_time(elapsed)}"
    state = "⏸ مکث شده" if track.get("paused") else "🟢 در حال پخش"
    return (
        f"🎵 {track['title']}\n"
        f"{timing}\n"
        f"{state}  •  🔊 {track.get('volume', 100)}٪  •  "
        f"سرعت {track.get('speed', 1.0):.1f}x"
    )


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
    """Resolve a direct media URL, or search SoundCloud before YouTube."""
    options = {
        "quiet": True,
        "no_warnings": True,
        "format": "bestaudio/best",
        "noplaylist": True,
        "skip_download": True,
        "socket_timeout": 20,
        "retries": 1,
    }

    is_url = bool(re.match(r"^https?://", query.strip(), re.IGNORECASE))
    attempts = [query] if is_url else [
        f"scsearch1:{query}",
        f"ytsearch1:{query}",
    ]
    errors: list[str] = []

    for target in attempts:
        try:
            with yt_dlp.YoutubeDL(options) as ydl:
                data = ydl.extract_info(target, download=False)
            if data and data.get("entries") is not None:
                entries = [item for item in data["entries"] if item]
                data = entries[0] if entries else None
            if data and data.get("url"):
                data["pulse_source"] = data.get("extractor_key") or "direct"
                return data
            errors.append(f"{target.split(':', 1)[0]}: نتیجه قابل پخش پیدا نشد")
        except Exception as exc:
            source = "لینک مستقیم" if is_url else target.split(":", 1)[0]
            errors.append(f"{source}: {str(exc)[:220]}")
            log.warning("Audio source %s failed: %s", source, str(exc)[:300])

    if is_url:
        raise ValueError(
            "این لینک قابل دریافت نیست. اگر لینک یوتیوب خطای تأیید می‌دهد، "
            "نام آهنگ و خواننده را به‌جای لینک بفرست تا منبع دیگری جست‌وجو شود."
        )
    raise ValueError(
        "در SoundCloud و YouTube منبع قابل پخش پیدا نشد. "
        + " | ".join(errors)
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "🎵 PULSE-MUSIC روشن است.\nبرای دیدن فرمان‌ها /help را بزن."
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "🎧 راهنمای PULSE-MUSIC\n\n"
        "/music نام آهنگ یا خواننده — جست‌وجو و پخش در ویس‌چت\n"
        "/play عبارت یا لینک — پخش در ویس‌چت\n"
        "روی پیام صوتی/ویدیویی ریپلای کن و «پخش» یا /play بفرست تا همان فایل پخش شود.\n"
        "/pause — مکث پخش\n"
        "/resume — ادامه پخش\n"
        "/stop — توقف پخش\n"
        "/leave — خروج اکانت پخش از ویس‌چت"
    )


async def do_play(update: Update, context: ContextTypes.DEFAULT_TYPE, query: str, media_path: str | None = None, title_override: str | None = None, is_video: bool = False) -> None:
    if not await require_player_access(update, context):
        return
    message = update.effective_message
    chat = update.effective_chat
    if not is_group(update):
        await message.reply_text("این فرمان را داخل گروه دارای Voice Chat اجرا کن.")
        return
    if not query and not media_path:
        await message.reply_text("نام آهنگ یا لینک را بنویس، یا روی پیام آهنگ ریپلای کن و «پخش» بفرست.")
        return

    status = await message.reply_text("🔎 در حال آماده‌سازی آهنگ برای پخش…")
    try:
        if media_path:
            info = {"url": media_path, "title": title_override or "آهنگ ارسالی گروه", "duration": 0}
        else:
            info = await asyncio.to_thread(extract_audio, query)
        lock = play_locks.setdefault(chat.id, asyncio.Lock())
        stream = (
            MediaStream(
                info["url"],
                video_parameters=VideoParameters(width=480, height=854, frame_rate=15),
                video_flags=MediaStream.Flags.REQUIRED,
                ffmpeg_parameters="-atend -threads 1 -sws_flags fast_bilinear",
            )
            if is_video else MediaStream(info["url"])
        )
        async with lock:
            await voice_calls.play(chat.id, stream)
        title = info.get("title") or query
        track = {
            "title": title,
            "url": info["url"],
            "duration": int(info.get("duration") or 0),
            "paused": False,
            "volume": 100,
            "speed": 1.0,
            "offset": 0,
            "muted": False,
            "is_video": is_video,
        }
        old_track = active_tracks.get(chat.id, {})
        old_path = old_track.get("file_path")
        if old_path and old_path != media_path:
            try:
                os.remove(old_path)
            except OSError:
                pass
        if media_path:
            track["file_path"] = media_path
        active_tracks[chat.id] = track
        await status.edit_text(
            await panel_text(chat.id, track),
            reply_markup=playback_panel(track),
        )
    except Exception as exc:
        if media_path:
            try:
                os.remove(media_path)
            except OSError:
                pass
        log.exception("Playback failed for chat %s", chat.id)
        await status.edit_text(
            "❌ پخش شروع نشد. بررسی کن اکانت پخش‌کننده عضو گروه باشد، "
            "Voice Chat فعال باشد و اکانت اجازه اتصال داشته باشد.\n"
            f"جزئیات: {str(exc)[:700]}"
        )


async def play_replied_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_player_access(update, context):
        return
    message = update.effective_message
    replied = message.reply_to_message if message else None
    if not replied:
        await message.reply_text("برای پخش مستقیم، روی پیام آهنگ ریپلای کن و «پخش» یا /play بفرست.")
        return

    media = replied.audio or replied.video or replied.voice
    is_video = replied.video is not None
    if not media and replied.document:
        mime = (replied.document.mime_type or "").lower()
        if mime.startswith(("audio/", "video/")):
            media = replied.document
            is_video = mime.startswith("video/")

    if media:
        local_path = None
        try:
            suffix = os.path.splitext(getattr(media, "file_name", "") or "")[1]
            fd, local_path = tempfile.mkstemp(prefix="pulse_track_", suffix=suffix or ".media")
            os.close(fd)
            telegram_file = await context.bot.get_file(media.file_id)
            await telegram_file.download_to_drive(custom_path=local_path)
            title = (
                getattr(media, "title", None)
                or getattr(media, "file_name", None)
                or replied.caption
                or "آهنگ ارسالی گروه"
            )
            await do_play(update, context, "", media_path=local_path, title_override=title, is_video=is_video)
        except Exception as exc:
            if local_path:
                try:
                    os.remove(local_path)
                except OSError:
                    pass
            log.exception("Could not prepare replied Telegram media")
            await message.reply_text(f"❌ دریافت فایل برای پخش ناموفق بود: {str(exc)[:300]}")
        return

    replied_text = (replied.text or replied.caption or "").strip()
    if replied_text:
        await do_play(update, context, replied_text)
    else:
        await message.reply_text("پیام ریپلای‌شده فایل صوتی، ویدیو یا لینک قابل پخشی ندارد.")


async def music(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = " ".join(context.args).strip()
    if not query and update.effective_message.reply_to_message:
        await play_replied_message(update, context)
    else:
        await do_play(update, context, query)


async def play(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = " ".join(context.args).strip()
    if not query and update.effective_message.reply_to_message:
        await play_replied_message(update, context)
    else:
        await do_play(update, context, query)


async def play_word(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await play_replied_message(update, context)


def normalize_digits(value: str) -> str:
    translation = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
    return value.translate(translation)


async def seek_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_player_access(update, context):
        return
    message = update.effective_message
    chat = update.effective_chat
    match = re.fullmatch(
        r"\s*(جلو|پرش\s+جلو|عقب|پرش\s+عقب|front(?:\s+jump)?|back(?:\s+jump)?)\s+([0-9۰-۹٠-٩]{1,6})\s*",
        message.text or "",
        flags=re.IGNORECASE,
    )
    if not match:
        return
    seconds = int(normalize_digits(match.group(2)))
    if seconds < 1 or seconds > 86400:
        await message.reply_text("⛔ مقدار زمان باید بین ۱ تا ۸۶۴۰۰ ثانیه باشد.")
        return
    if not is_group(update):
        await message.reply_text("این دستور فقط داخل گروه قابل استفاده است.")
        return
    track = active_tracks.get(chat.id)
    if not track:
        await message.reply_text("ℹ️ در حال حاضر رسانه‌ای برای جابه‌جایی وجود ندارد.")
        return
    command = match.group(1).lower()
    forward = command in ("جلو", "پرش جلو", "front", "front jump")
    try:
        try:
            elapsed = float(await voice_calls.time(chat.id))
        except Exception:
            elapsed = 0.0
        current = float(track.get("offset", 0)) + elapsed
        requested = current + seconds if forward else current - seconds
        duration = int(track.get("duration", 0))
        target = max(0.0, requested)
        if duration:
            target = min(target, max(0, duration - 1))
        actual = int(abs(target - current))
        if actual == 0:
            await message.reply_text("ℹ️ زمان پخش در این جهت قابل جابه‌جایی نیست.")
            return
        track["offset"] = target
        ffmpeg_args = f"-ss {target:.2f} -atend -af atempo={float(track.get('speed', 1.0)):.1f}"
        if track.get("is_video"):
            stream = MediaStream(
                track["url"],
                video_parameters=VideoParameters(width=480, height=854, frame_rate=15),
                video_flags=MediaStream.Flags.REQUIRED,
                ffmpeg_parameters=f"{ffmpeg_args} -atend -threads 1 -sws_flags fast_bilinear",
            )
        else:
            stream = MediaStream(track["url"], ffmpeg_parameters=ffmpeg_args)
        await voice_calls.play(chat.id, stream)
        track["paused"] = False
        direction_fa = "جلو" if forward else "عقب"
        direction_en = "forward" if forward else "backward"
        await message.reply_text(
            f"⏩ پخش {actual} ثانیه به {direction_fa} رفت.\n"
            f"⏩ Playback jumped {actual} seconds {direction_en}."
        )
    except Exception as exc:
        log.exception("Seek command failed for chat %s", chat.id)
        await message.reply_text(f"❌ جابه‌جایی زمان پخش ناموفق بود: {str(exc)[:300]}")


async def set_volume_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_player_access(update, context):
        return
    message = update.effective_message
    chat = update.effective_chat
    match = re.fullmatch(r"\s*صدا\s*([0-9۰-۹٠-٩]{1,3})\s*", message.text or "")
    if not match:
        return
    volume = int(normalize_digits(match.group(1)))
    # Ignore values above the supported maximum without replying.
    if volume > 200:
        return
    if not is_group(update):
        await message.reply_text("این فرمان فقط داخل گروه قابل استفاده است.\nThis command is only available in groups.")
        return
    try:
        await voice_calls.change_volume_call(chat.id, volume)
        track = active_tracks.get(chat.id)
        if track is not None:
            track["volume"] = volume
            track["muted"] = volume == 0
            if volume > 0:
                track["last_volume"] = volume
        await message.reply_text(
            f"🔊 میزان صدا روی {volume}٪ تنظیم شد.\n"
            f"🔊 Volume set to {volume}%."
        )
    except Exception as exc:
        log.exception("Volume command failed for chat %s", chat.id)
        await message.reply_text(f"❌ تنظیم صدا ناموفق بود.\nVolume change failed: {str(exc)[:300]}")


async def voice_action(update: Update, context: ContextTypes.DEFAULT_TYPE, action: str) -> None:
    if not await require_player_access(update, context):
        return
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
            old_track = active_tracks.pop(chat.id, {})
            old_path = old_track.get("file_path")
            if old_path:
                try:
                    os.remove(old_path)
                except OSError:
                    pass
            reply = "⏹ پخش متوقف شد و اکانت از ویس‌چت خارج شد."
        await message.reply_text(reply)
    except Exception as exc:
        log.exception("Voice command %s failed", action)
        await message.reply_text(f"❌ اجرای فرمان ناموفق بود: {str(exc)[:500]}")


async def playback_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or query.message is None:
        return
    if not await has_player_access(update, context, query.from_user.id):
        await query.answer("⛔ فقط مالک گروه، سازنده ربات و مدیران پلیر اجازه کنترل دارند.", show_alert=True)
        return
    await query.answer()
    chat_id = query.message.chat.id
    parts = (query.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""
    track = active_tracks.get(chat_id)
    if not track:
        await query.edit_message_text("ℹ️ پخشی برای کنترل وجود ندارد.")
        return
    try:
        if action == "pause":
            try:
                track["offset"] += float(await voice_calls.time(chat_id))
            except Exception:
                pass
            await voice_calls.pause(chat_id)
            track["paused"] = True
        elif action == "resume":
            await voice_calls.resume(chat_id)
            track["paused"] = False
        elif action == "stop":
            await voice_calls.leave_call(chat_id)
            old_track = active_tracks.pop(chat_id, {})
            old_path = old_track.get("file_path")
            if old_path:
                try:
                    os.remove(old_path)
                except OSError:
                    pass
            await query.edit_message_text("⏹ پخش متوقف شد.")
            return
        elif action == "volume":
            delta = int(parts[2])
            new_volume = max(0, min(200, int(track.get("volume", 100)) + delta))
            await voice_calls.change_volume_call(chat_id, new_volume)
            track["volume"] = new_volume
            track["muted"] = new_volume == 0
            if new_volume > 0:
                track["last_volume"] = new_volume
        elif action == "mute":
            if track.get("muted"):
                track["volume"] = int(track.get("last_volume", 100))
                track["muted"] = False
            else:
                track["last_volume"] = int(track.get("volume", 100)) or 100
                track["volume"] = 0
                track["muted"] = True
            await voice_calls.change_volume_call(chat_id, track["volume"])
        elif action in ("seek", "speed"):
            try:
                elapsed = float(await voice_calls.time(chat_id))
            except Exception:
                elapsed = 0
            position = float(track.get("offset", 0)) + elapsed
            if action == "seek":
                position += int(parts[2])
            else:
                track["speed"] = max(0.5, min(2.0, round(
                    float(track.get("speed", 1.0)) + float(parts[2]), 1
                )))
            duration = int(track.get("duration", 0))
            position = max(0, min(position, max(0, duration - 1))) if duration else max(0, position)
            track["offset"] = position
            ffmpeg_args = f"-ss {position:.2f} -atend -af atempo={track['speed']:.1f}"
            if track.get("is_video"):
                stream = MediaStream(
                    track["url"],
                    video_parameters=VideoParameters(width=480, height=854, frame_rate=15),
                    video_flags=MediaStream.Flags.REQUIRED,
                    ffmpeg_parameters=f"{ffmpeg_args} -atend -threads 1 -sws_flags fast_bilinear",
                )
            else:
                stream = MediaStream(track["url"], ffmpeg_parameters=ffmpeg_args)
            await voice_calls.play(chat_id, stream)
            track["paused"] = False
        elif action == "close":
            await query.edit_message_reply_markup(reply_markup=None)
            return
        elif action != "refresh":
            await query.answer("این دکمه شناخته نشد.", show_alert=True)
            return
        await query.edit_message_text(
            await panel_text(chat_id, track),
            reply_markup=playback_panel(track),
        )
    except Exception as exc:
        log.exception("Playback panel action %s failed for chat %s", action, chat_id)
        await query.answer(f"خطا در اجرای فرمان: {str(exc)[:180]}", show_alert=True)


async def pause(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await voice_action(update, context, "pause")


async def resume(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await voice_action(update, context, "resume")


async def stop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await voice_action(update, context, "stop")


async def leave(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await voice_action(update, context, "leave")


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
    app.add_handler(CallbackQueryHandler(playback_callback, pattern=r"^pulse:(pause|resume|stop|refresh|close|mute|volume:-?\d+|seek:-?\d+|speed:-?\d+(?:\.\d+)?)$"))
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.Regex(r"^\s*ترفیع\s+موزیک\s*$"), promote_music))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.Regex(r"^\s*عزل\s+موزیک\s*$"), demote_music))
    app.add_handler(CommandHandler(["music", "m"], music))
    app.add_handler(CommandHandler(["play", "p"], play))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.Regex(r"^\s*پخش\s*$"), play_word))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.Regex(r"^\s*صدا\s*[0-9۰-۹٠-٩]{1,3}\s*$"), set_volume_command))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.Regex(r"(?i)^\s*(?:جلو|پرش\s+جلو|عقب|پرش\s+عقب|front(?:\s+jump)?|back(?:\s+jump)?)\s+[0-9۰-۹٠-٩]{1,6}\s*$"), seek_command))
    app.add_handler(CommandHandler("pause", pause))
    app.add_handler(CommandHandler("resume", resume))
    app.add_handler(CommandHandler("stop", stop))
    app.add_handler(CommandHandler("leave", leave))
    load_player_admins()
    log.info("Starting PULSE-MUSIC polling bot.")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
