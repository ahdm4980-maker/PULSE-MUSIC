from __future__ import annotations

import asyncio
import logging
import json
import os
import re
from typing import Any
import tempfile
import time
import shutil
import subprocess
import uuid

import yt_dlp
from dotenv import load_dotenv
import sentry_sdk
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters
from telethon import TelegramClient
from telethon.sessions import StringSession

from PULSE_MUSIC.CONFIGURATION.ENVIRONMENT_VARIABLES import read_environment
from PULSE_MUSIC.MEDIA.FFMPEG_STREAM_PARAMETERS import (
    build_media_ffmpeg_parameters,
    media_stream_flags,
    video_output_parameters,
)
from PULSE_MUSIC.MEDIA.MEDIA_FILE_DETECTOR import detect_media_type
from PULSE_MUSIC.MEDIA.MEDIA_FORMAT_PROCESSOR import inspect_media
from PULSE_MUSIC.MEDIA.TELEGRAM_MEDIA_DOWNLOADER import download_telegram_media
from PULSE_MUSIC.PLAYBACK.PLAYBACK_QUEUE_MANAGER import MusicQueueStore, QueueFullError
from PULSE_MUSIC.PLAYBACK.VOICE_CHAT_PLAYBACK_ENGINE import create_media_stream
from PULSE_MUSIC.SERVICES.PLAYBACK_ERROR_HANDLER import telegram_error_handler
from STREAM_DIAGNOSTICS import is_startup_stream_end, stream_source_label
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

# Suppress FFmpeg's frequent per-frame progress output; keep PyTgCalls/NTgCalls warnings and errors.
logging.getLogger("ffmpeg").setLevel(logging.WARNING)
for _logger_name in ("pytgcalls", "ntgcalls", "av"):
    logging.getLogger(_logger_name).setLevel(logging.INFO)
# HTTPX INFO messages contain full Telegram API URLs, including bot credentials.
for _logger_name in ("httpx", "httpcore", "telegram.request", "telegram.ext.ExtBot"):
    logging.getLogger(_logger_name).setLevel(logging.WARNING)

# Sentry is enabled when SENTRY_DSN is configured in the hosting environment.
# Keep the DSN out of the source code and Git history.
def _redact_sensitive(value):
    if isinstance(value, str):
        value = re.sub(
            r"(https?://api\.telegram\.org/bot)[^/\s?]+",
            r"\1[REDACTED]",
            value,
        )
        return re.sub(r"\b[0-9]{6,}:[A-Za-z0-9_-]{20,}\b", "[REDACTED]", value)
    if isinstance(value, list):
        return [_redact_sensitive(item) for item in value]
    if isinstance(value, dict):
        return {key: _redact_sensitive(item) for key, item in value.items()}
    return value


def _redact_sentry_event(event, hint):
    if not isinstance(event, dict):
        return event
    return _redact_sensitive(event)


sentry_sdk.init(
    dsn=os.getenv("SENTRY_DSN") or None,
    environment=os.getenv("SENTRY_ENVIRONMENT", "production"),
    send_default_pii=False,
    traces_sample_rate=0.1,
    enable_logs=True,
    before_send=_redact_sentry_event,
)


class _SecretRedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            rendered = re.sub(
                r"(https?://api\.telegram\.org/bot)[^/\s?]+",
                r"\1[REDACTED]",
                rendered,
            )
            rendered = re.sub(r"\b[0-9]{6,}:[A-Za-z0-9_-]{20,}\b", "[REDACTED]", rendered)
            record.msg = rendered
            record.args = ()
        except Exception:
            record.msg = "[log message redaction failed]"
            record.args = ()
        return True


_redaction_filter = _SecretRedactionFilter()
for _handler in logging.getLogger().handlers:
    _handler.addFilter(_redaction_filter)

ENVIRONMENT = read_environment()
BOT_TOKEN = ENVIRONMENT.bot_token
API_ID = ENVIRONMENT.api_id
API_HASH = ENVIRONMENT.api_hash
SESSION_STRING = ENVIRONMENT.session_string
OWNER_ID = ENVIRONMENT.owner_id

user_client: TelegramClient | None = None
voice_calls: PyTgCalls | None = None
play_locks: dict[int, asyncio.Lock] = {}
player_access_cache: dict[tuple[int, int], tuple[bool, float]] = {}
PLAYER_ACCESS_CACHE_SECONDS = 45.0
prefetched_media: dict[int, tuple[str, dict[str, Any]]] = {}
prefetch_tasks: dict[int, tuple[str, asyncio.Task]] = {}
active_tracks: dict[int, dict[str, Any]] = {}
PLAYER_ADMINS_FILE = os.getenv("PLAYER_ADMINS_FILE", "player_admins.json")
player_admins: dict[str, set[int]] = {}
music_queue = MusicQueueStore(os.getenv("MUSIC_QUEUE_DB", "music_queue.sqlite3"))
queue_locks: dict[int, asyncio.Lock] = {}
telegram_bot = None
suppress_end_until: dict[int, float] = {}
last_stream_end_at: dict[int, float] = {}
try:
    STREAM_STARTUP_GRACE_SECONDS = max(3.0, float(os.getenv("STREAM_STARTUP_GRACE_SECONDS", "10")))
except ValueError:
    STREAM_STARTUP_GRACE_SECONDS = 10.0
    log.warning("Invalid STREAM_STARTUP_GRACE_SECONDS; using 10 seconds")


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
    key = (chat_id, user_id)
    now = time.monotonic()
    cached = player_access_cache.get(key)
    if cached and cached[1] > now:
        return cached[0]
    try:
        member = await context.bot.get_chat_member(chat_id, user_id)
        is_owner = member.status == "creator"
        player_access_cache[key] = (is_owner, now + PLAYER_ACCESS_CACHE_SECONDS)
        return is_owner
    except Exception:
        log.warning("Could not verify group owner status for chat=%s user=%s", chat_id, user_id)
        # A short negative cache prevents repeated slow Telegram API calls on denied commands.
        player_access_cache[key] = (False, now + 5.0)
        return False


async def has_player_access(update: Update, context: ContextTypes.DEFAULT_TYPE, user_id: int | None = None) -> bool:
    chat = update.effective_chat
    actor = user_id or (update.effective_user.id if update.effective_user else 0)
    if not chat or not is_group(update):
        return False
    if OWNER_ID and actor == OWNER_ID:
        return True
    if actor in player_admins.get(str(chat.id), set()):
        return True
    return await is_group_owner(context, chat.id, actor)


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


def check_ffmpeg_runtime() -> None:
    """Record whether the host has a usable FFmpeg executable before playback."""
    ffmpeg_path = shutil.which("ffmpeg")
    if not ffmpeg_path:
        log.error("FFmpeg executable not found on PATH; media streams may fail before playback.")
        return
    try:
        result = subprocess.run(
            [ffmpeg_path, "-hide_banner", "-version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        version_line = next((line.strip() for line in result.stdout.splitlines() if line.strip()), "version output unavailable")
        if result.returncode == 0:
            log.info("FFmpeg runtime ready: %s (%s)", ffmpeg_path, version_line[:140])
        else:
            log.error("FFmpeg version check failed (exit=%s): %s", result.returncode, (result.stderr or version_line)[:300])
    except Exception:
        log.exception("Could not verify FFmpeg runtime")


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


def extract_audio(query: str, is_video: bool = False) -> dict[str, Any]:
    """Resolve a playable audio-only or combined audio/video source."""
    options = {
        "quiet": True,
        "no_warnings": True,
        # A single combined format is required because PyTgCalls receives one
        # input URL. Do not select separate DASH audio/video URLs here.
        "format": "best[acodec!=none][vcodec!=none]" if is_video else "bestaudio/best",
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
                audio_codec = str(data.get("acodec") or "").lower()
                video_codec = str(data.get("vcodec") or "").lower()
                data["pulse_has_audio"] = bool(audio_codec and audio_codec != "none")
                data["pulse_has_video"] = bool(video_codec and video_codec != "none")
                if is_video and not data["pulse_has_video"]:
                    raise ValueError("منبع پیدا شد، اما فایل ترکیبیِ دارای تصویر برای پخش ویدیو ندارد.")
                if not is_video and not data["pulse_has_audio"]:
                    raise ValueError("منبع پیدا شد، اما ترک صوتی قابل پخش ندارد.")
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
        "🎧 راهنمای فارسی PULSE-MUSIC\n\n"
        "🎵 پخش آهنگ: «پخش آهنگ نام خواننده» یا /play نام آهنگ\n"
        "🎬 پخش ویدیو: «پخش ویدیو نام»\n"
        "📎 پخش فایل تلگرام: روی فایل ریپلای کن و «پخش» را بفرست.\n"
        "⏸ مکث | ▶️ ادامه | ⏭ بعدی | ⏹ توقف\n"
        "📜 صف | 🧹 پاک کردن صف | 🔀 تصادفی\n"
        "🔁 تکرار آهنگ | تکرار صف | تکرار خاموش\n"
        "🔊 صدا ۱۰۰ | جلو ۳۰ | عقب ۳۰\n"
        "دستورهای انگلیسی /play /pause /resume /skip /queue نیز فعال‌اند."
    )


def _queue_lock(chat_id: int) -> asyncio.Lock:
    return queue_locks.setdefault(chat_id, asyncio.Lock())


def _requester(update: Update) -> tuple[str, int]:
    user = update.effective_user
    if not user:
        return "ناشناس", 0
    return (user.full_name or user.username or str(user.id), int(user.id))


def _cleanup_track(track: dict[str, Any] | None) -> None:
    if not track:
        return
    path = track.get("file_path")
    if path:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError:
            log.warning("Could not remove temporary media file")


def _media_stream(
    url: str,
    is_video: bool,
    offset: float = 0,
    speed: float = 1.0,
    has_audio: bool = True,
    video_width: int | None = None,
    video_height: int | None = None,
    video_frame_rate: str | int | float | None = None,
) -> MediaStream:
    return create_media_stream(
        url=url,
        is_video=is_video,
        offset=offset,
        speed=speed,
        has_audio=has_audio,
        video_width=video_width,
        video_height=video_height,
        video_frame_rate=video_frame_rate,
    )

async def _prepare_request(chat_id: int, request: dict[str, Any]) -> dict[str, Any]:
    """Resolve and validate media without starting playback; safe to prefetch."""
    prepare_started = time.monotonic()
    file_path = None
    try:
        if request.get("kind") == "telegram":
            if telegram_bot is None:
                raise RuntimeError("Telegram bot client is not ready")
            fd, file_path = tempfile.mkstemp(prefix="pulse_track_", suffix=".media")
            os.close(fd)
            log.info(
                "Telegram download starting: chat=%s message_id=%s media_class=%s media_type=%s mime=%s declared_size=%s duration_hint=%s",
                chat_id, request.get("message_id"), request.get("media_class"),
                request.get("media_type"), request.get("mime_type"),
                request.get("file_size"), request.get("duration"),
            )
            download_info = await download_telegram_media(
                bot=telegram_bot,
                user_client=user_client,
                chat_id=chat_id,
                message_id=request.get("message_id"),
                file_id=request["file_id"],
                destination=file_path,
            )
            downloaded_size = os.path.getsize(file_path)
            telegram_size = download_info.get("expected_size")
            log.info(
                "Telegram download complete: chat=%s message_id=%s method=%s expected=%s actual=%s",
                chat_id, request.get("message_id"), download_info.get("method"),
                telegram_size or request.get("file_size"), downloaded_size,
            )
            diagnostic = await asyncio.to_thread(inspect_media, file_path)
            video_stream = next(
                (
                    stream for stream in diagnostic.get("streams", [])
                    if stream.get("codec_type") == "video"
                ),
                {},
            )
            request["video_width"] = video_stream.get("width")
            request["video_height"] = video_stream.get("height")
            request["video_frame_rate"] = (
                video_stream.get("avg_frame_rate")
                or video_stream.get("r_frame_rate")
            )
            if diagnostic.get("probe_exit") == 0:
                request["has_audio"] = bool(diagnostic.get("has_audio"))
                request["has_video"] = bool(diagnostic.get("has_video"))
                detected_type = detect_media_type(
                    has_audio=request["has_audio"],
                    has_video=request["has_video"],
                )
                if detected_type is None:
                    raise ValueError("فایل تلگرام هیچ ترک صوتی یا تصویری قابل پخشی ندارد.")
                if (
                    request.get("media_type") == "audio"
                    and detected_type == "video"
                    and not request["has_audio"]
                ):
                    log.error(
                        "Telegram media type mismatch: chat=%s message_id=%s declared=audio actual=video-only duration=%s size=%s",
                        chat_id, request.get("message_id"), diagnostic.get("duration"),
                        diagnostic.get("size_bytes"),
                    )
                    raise ValueError(
                        "این پیام به‌عنوان فایل صوتی دریافت شد، اما فایل دانلودشده فقط تصویر دارد و ترک صدا ندارد."
                    )
                request["is_video"] = detected_type == "video"
                request["media_type"] = detected_type
                probed_duration = diagnostic.get("duration")
                if not request.get("duration") and probed_duration:
                    try:
                        request["duration"] = max(0, int(float(probed_duration)))
                    except (TypeError, ValueError):
                        pass
                if request["is_video"] and not request["has_audio"]:
                    log.info(
                        "Silent video/animation detected; audio stream disabled: chat=%s media_type=%s",
                        chat_id, request.get("media_type", "video"),
                    )
            else:
                request.setdefault("has_audio", True)
                log.warning(
                    "Telegram media probe unavailable; using Telegram metadata hints: chat=%s media_type=%s video_hint=%s",
                    chat_id, request.get("media_type"), bool(request.get("is_video")),
                )
            diagnostic["probe_stderr"] = str(diagnostic.get("probe_stderr") or "").replace(file_path, "[temporary-media]")
            diagnostic["decode_stderr"] = str(diagnostic.get("decode_stderr") or "").replace(file_path, "[temporary-media]")
            log.info(
                "Local media probe: chat=%s message_id=%s media_class=%s declared_type=%s mime=%s declared_size=%s actual_size=%s format=%s duration=%s has_audio=%s has_video=%s streams=%s probe_exit=%s decode_exit=%s tools_available=%s",
                chat_id, request.get("message_id"), request.get("media_class"),
                request.get("media_type"), request.get("mime_type"), request.get("file_size"),
                diagnostic.get("size_bytes"), diagnostic.get("format"), diagnostic.get("duration"),
                diagnostic.get("has_audio"), diagnostic.get("has_video"),
                json.dumps(diagnostic.get("streams", []), ensure_ascii=False),
                diagnostic.get("probe_exit"), diagnostic.get("decode_exit"), diagnostic.get("available"),
            )
            if diagnostic.get("probe_exit") not in (0, None) or diagnostic.get("decode_exit") not in (0, None):
                log.error(
                    "Local media FFmpeg diagnostic failed: chat=%s probe_exit=%s probe_error=%s decode_exit=%s decode_error=%s",
                    chat_id, diagnostic.get("probe_exit"), diagnostic.get("probe_stderr"),
                    diagnostic.get("decode_exit"), diagnostic.get("decode_stderr"),
                )
            elif diagnostic.get("probe_stderr") or diagnostic.get("decode_stderr"):
                log.warning(
                    "Local media FFmpeg diagnostic warnings: chat=%s probe=%s decode=%s",
                    chat_id, diagnostic.get("probe_stderr"), diagnostic.get("decode_stderr"),
                )
            url = file_path
            title = request.get("title") or "رسانهٔ تلگرام"
            duration = int(request.get("duration") or 0)
        else:
            info = await asyncio.to_thread(
                extract_audio,
                request["query"],
                bool(request.get("is_video")),
            )
            url = info["url"]
            request["has_audio"] = bool(info.get("pulse_has_audio", True))
            request["has_video"] = bool(info.get("pulse_has_video", request.get("is_video")))
            request["video_width"] = info.get("width")
            request["video_height"] = info.get("height")
            request["video_frame_rate"] = info.get("fps")
            title = info.get("title") or request["query"]
            duration = int(info.get("duration") or 0)
        source_label = stream_source_label(url, local_file=bool(file_path))
        log.info(
            "Media preparation complete: chat=%s request_id=%s kind=%s elapsed=%.3fs source=%s",
            chat_id, request.get("_request_id"), request.get("kind"),
            time.monotonic() - prepare_started, source_label,
        )
        return {
            "url": url,
            "title": title,
            "duration": duration,
            "file_path": file_path,
            "source_label": source_label,
            "request_metadata": {
                key: request.get(key)
                for key in (
                    "is_video", "has_audio", "has_video", "media_type",
                    "video_width", "video_height", "video_frame_rate", "duration",
                )
            },
        }
    except BaseException:
        if file_path:
            _cleanup_track({"file_path": file_path})
        raise


async def _prefetch_worker(chat_id: int, request: dict[str, Any]) -> None:
    request_id = str(request.get("_request_id") or "")
    prepared_ok = False
    try:
        prepared = await _prepare_request(chat_id, request)
        previous = prefetched_media.pop(chat_id, None)
        if previous:
            _cleanup_track(previous[1])
        prefetched_media[chat_id] = (request_id, prepared)
        prepared_ok = True
        log.info(
            "Next track prefetched: chat=%s request_id=%s kind=%s",
            chat_id, request_id, request.get("kind"),
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Next track prefetch failed: chat=%s request_id=%s", chat_id, request_id)
    finally:
        current = asyncio.current_task()
        entry = prefetch_tasks.get(chat_id)
        if entry and entry[1] is current:
            prefetch_tasks.pop(chat_id, None)
        if prepared_ok and active_tracks.get(chat_id):
            _schedule_prefetch(chat_id)


def _schedule_prefetch(chat_id: int) -> None:
    """Prepare the next queue item in the background while the current track plays."""
    if not active_tracks.get(chat_id):
        return
    request = music_queue.peek(chat_id)
    if not request:
        return
    request_id = str(request.get("_request_id") or "")
    if not request_id:
        return
    cached = prefetched_media.get(chat_id)
    if cached and cached[0] == request_id:
        return
    running = prefetch_tasks.get(chat_id)
    if running:
        if running[0] == request_id:
            return
        return
    if cached:
        prefetched_media.pop(chat_id, None)
        _cleanup_track(cached[1])
    task = asyncio.create_task(_prefetch_worker(chat_id, request))
    prefetch_tasks[chat_id] = (request_id, task)


def _discard_prefetch(chat_id: int) -> None:
    running = prefetch_tasks.pop(chat_id, None)
    if running:
        running[1].cancel()
    cached = prefetched_media.pop(chat_id, None)
    if cached:
        _cleanup_track(cached[1])


async def _take_prefetched_request(chat_id: int, request: dict[str, Any]) -> dict[str, Any] | None:
    request_id = str(request.get("_request_id") or "")
    if not request_id:
        return None
    running = prefetch_tasks.get(chat_id)
    if running and running[0] == request_id:
        await running[1]
    cached = prefetched_media.get(chat_id)
    if not cached:
        return None
    if cached[0] == request_id:
        prefetched_media.pop(chat_id, None)
        return cached[1]
    prefetched_media.pop(chat_id, None)
    _cleanup_track(cached[1])
    return None


async def _start_request(chat_id: int, request: dict[str, Any]) -> dict[str, Any]:
    """Start a request, consuming a prefetched source when available."""
    prepared = await _take_prefetched_request(chat_id, request)
    if prepared is None:
        prepared = await _prepare_request(chat_id, request)
    request.update(prepared.get("request_metadata") or {})
    file_path = prepared.get("file_path")
    url = prepared["url"]
    title = prepared["title"]
    duration = int(prepared.get("duration") or 0)
    source_label = prepared["source_label"]
    old_track = active_tracks.get(chat_id)
    if old_track:
        suppress_end_until[chat_id] = time.monotonic() + 2.5
    started_at = time.monotonic()
    track = {
        "title": title, "url": url, "duration": duration,
        "paused": False, "volume": 100, "speed": 1.0, "offset": 0,
        "muted": False, "is_video": bool(request.get("is_video")),
        "has_audio": bool(request.get("has_audio", True)),
        "media_type": request.get("media_type", "video" if request.get("is_video") else "audio"),
        "file_path": file_path, "request": request,
        "requester": request.get("requester", "ناشناس"),
        "started_at": started_at, "source_label": source_label,
        "startup_pending": True, "startup_failed": False,
        "panel_message_id": None,
    }
    log.info(
        "Submitting voice stream: chat=%s message_id=%s kind=%s media_class=%s media_type=%s source=%s video=%s has_audio=%s duration=%s",
        chat_id, request.get("message_id"), request.get("kind", "query"),
        request.get("media_class"), request.get("media_type"), source_label,
        bool(request.get("is_video")), bool(request.get("has_audio", True)), duration,
    )
    active_tracks[chat_id] = track
    stream_start_started = time.monotonic()
    try:
        await voice_calls.play(
            chat_id,
            _media_stream(
                url,
                bool(request.get("is_video")),
                has_audio=bool(request.get("has_audio", True)),
                video_width=request.get("video_width"),
                video_height=request.get("video_height"),
                video_frame_rate=request.get("video_frame_rate"),
            ),
        )
    except Exception:
        if active_tracks.get(chat_id) is track:
            if old_track is not None:
                active_tracks[chat_id] = old_track
            else:
                active_tracks.pop(chat_id, None)
        log.exception(
            "PyTgCalls rejected voice stream: chat=%s kind=%s source=%s",
            chat_id, request.get("kind", "query"), source_label,
        )
        if file_path:
            _cleanup_track({"file_path": file_path})
        raise
    track["startup_pending"] = False
    _cleanup_track(old_track)
    if track.get("startup_failed"):
        return track
    log.info(
        "PyTgCalls accepted voice stream: chat=%s request_id=%s source=%s start_elapsed=%.3fs",
        chat_id, request.get("_request_id"), source_label,
        time.monotonic() - stream_start_started,
    )
    _schedule_prefetch(chat_id)
    return track


async def _start_next_locked(chat_id: int) -> dict[str, Any] | None:
    while True:
        pending_head = music_queue.peek(chat_id)
        if pending_head is None:
            return None
        log.info(
            "Selecting queue head: chat=%s message_id=%s kind=%s media_class=%s media_type=%s title=%s startup_retry=%s",
            chat_id, pending_head.get("message_id"), pending_head.get("kind"),
            pending_head.get("media_class"), pending_head.get("media_type"),
            pending_head.get("title") or pending_head.get("query"),
            bool(pending_head.get("_startup_retry")),
        )
        request = music_queue.pop_next(chat_id)
        if request is None:
            return None
        try:
            return await _start_request(chat_id, request)
        except Exception as exc:
            log.exception("Queued track failed for chat %s", chat_id)
            if telegram_bot is not None:
                try:
                    await telegram_bot.send_message(chat_id, f"⚠️ این مورد از صف پخش نشد: {str(exc)[:220]}")
                except Exception:
                    log.warning("Could not send queue failure notice to chat %s", chat_id)


async def _advance_after_end(chat_id: int) -> None:
    async with _queue_lock(chat_id):
        current = active_tracks.pop(chat_id, None)
        _cleanup_track(current)
        mode = music_queue.get_repeat_mode(chat_id)
        if current and current.get("request"):
            try:
                if mode == "track":
                    music_queue.add(chat_id, current["request"], front=True)
                elif mode == "queue":
                    music_queue.add(chat_id, current["request"])
            except QueueFullError:
                log.warning("Repeat skipped because queue is full for chat %s", chat_id)
        next_track = await _start_next_locked(chat_id)
        if next_track and next_track.get("startup_failed"):
            next_track["panel_message_id"] = current.get("panel_message_id") if current else None
            if telegram_bot is not None and next_track.get("panel_message_id"):
                try:
                    await telegram_bot.edit_message_text(
                        chat_id=chat_id,
                        message_id=next_track["panel_message_id"],
                        text="⚠️ شروع آهنگ بعدی ناموفق بود. اکانت در ویس باقی ماند و درخواست در ابتدای صف قرار گرفت؛ برای تلاش دوباره «ادامه صف» را بفرست.",
                    )
                except Exception:
                    log.exception("Could not update panel after early stream failure in chat %s", chat_id)
            return
        if next_track and telegram_bot is not None:
            next_track["panel_message_id"] = current.get("panel_message_id") if current else None
            try:
                if next_track.get("panel_message_id"):
                    await telegram_bot.edit_message_text(
                        chat_id=chat_id,
                        message_id=next_track["panel_message_id"],
                        text=await panel_text(chat_id, next_track),
                        reply_markup=playback_panel(next_track),
                    )
                else:
                    await telegram_bot.send_message(chat_id, f"▶️ آهنگ بعدی: {next_track['title']}")
            except Exception:
                log.exception("Could not update panel for next track in chat %s", chat_id)
        elif telegram_bot is not None:
            try:
                await voice_calls.leave_call(chat_id)
                await telegram_bot.send_message(chat_id, "✅ صف پخش به پایان رسید.")
            except Exception:
                log.warning("Could not finish empty voice call in chat %s", chat_id)


async def _stream_end_handler(_: PyTgCalls, update: StreamEnded) -> None:
    chat_id = int(update.chat_id)
    now = time.monotonic()
    track = active_tracks.get(chat_id)
    if track is None:
        return
    if now < suppress_end_until.get(chat_id, 0):
        return
    # Video streams may emit separate audio/video end updates for one track.
    if now - last_stream_end_at.get(chat_id, 0.0) < 3.0:
        return
    last_stream_end_at[chat_id] = now

    elapsed = max(0.0, now - float(track.get("started_at", now)))
    if is_startup_stream_end(float(track.get("started_at", now)), now, STREAM_STARTUP_GRACE_SECONDS):
        # A stream ending almost immediately is a startup failure, not a finished song.
        # Keep the user account in the voice chat and retain the request for a manual retry.
        track["startup_failed"] = True
        active_tracks.pop(chat_id, None)
        _cleanup_track(track)
        request = track.get("request")
        if request:
            request["_startup_retry"] = True
            try:
                music_queue.add(chat_id, request, front=True)
            except QueueFullError:
                log.exception("Could not preserve early-ended track in queue for chat %s", chat_id)
        log.error(
            "Voice stream ended during startup: chat=%s elapsed=%.2fs grace=%.2fs source=%s kind=%s video=%s duration=%s; userbot kept in call",
            chat_id, elapsed, STREAM_STARTUP_GRACE_SECONDS,
            track.get("source_label", "unknown"),
            (request or {}).get("kind", "unknown"),
            bool(track.get("is_video")), track.get("duration", 0),
        )
        failure_text = (
            "⚠️ پخش قبل از شروع صدا متوقف شد. اکانت را از ویس خارج نکردم و درخواست را در ابتدای صف نگه داشتم. "
            "خطای شروع استریم در گزارش برنامه ثبت شد؛ برای تلاش دوباره «ادامه صف» را بفرست."
        )
        if telegram_bot is not None and not track.get("startup_pending"):
            try:
                panel_message_id = track.get("panel_message_id")
                if panel_message_id:
                    await telegram_bot.edit_message_text(
                        chat_id=chat_id, message_id=panel_message_id, text=failure_text,
                    )
                else:
                    await telegram_bot.send_message(chat_id, failure_text)
            except Exception:
                log.exception("Could not report early stream failure in chat %s", chat_id)
        return

    await _advance_after_end(chat_id)


async def now_playing_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_player_access(update, context):
        return
    chat_id = update.effective_chat.id
    track = active_tracks.get(chat_id)
    if not track:
        await update.effective_message.reply_text("ℹ️ اکنون آهنگی در حال پخش نیست.")
        return
    await update.effective_message.reply_text(
        await panel_text(chat_id, track),
        reply_markup=playback_panel(track),
    )


async def queue_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_player_access(update, context):
        return
    chat_id = update.effective_chat.id
    current = active_tracks.get(chat_id)
    pending = music_queue.list(chat_id)
    lines = [f"🎧 اکنون: {current['title']}" if current else "🎧 اکنون چیزی در حال پخش نیست."]
    if pending:
        lines.append("\n📜 آهنگ‌های بعدی:")
        for index, item in enumerate(pending[:20], 1):
            title = item.get("title") or item.get("query") or "رسانهٔ تلگرام"
            lines.append(f"{index}. {title}")
        if len(pending) > 20:
            lines.append(f"و {len(pending) - 20} مورد دیگر…")
    else:
        lines.append("صف انتظار خالی است.")
    mode = music_queue.get_repeat_mode(chat_id)
    labels = {"off": "خاموش", "track": "تکرار آهنگ", "queue": "تکرار صف"}
    lines.append(f"🔁 حالت تکرار: {labels.get(mode, 'خاموش')}")
    await update.effective_message.reply_text("\n".join(lines))


async def skip_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_player_access(update, context):
        return
    chat_id = update.effective_chat.id
    async with _queue_lock(chat_id):
        if not active_tracks.get(chat_id):
            await update.effective_message.reply_text("ℹ️ آهنگی در حال پخش نیست.")
            return
        old = active_tracks.get(chat_id)
        next_track = await _start_next_locked(chat_id)
        if next_track:
            await update.effective_message.reply_text(f"⏭ آهنگ قبلی رد شد.\n▶️ اکنون: {next_track['title']}")
        else:
            active_tracks.pop(chat_id, None)
            _cleanup_track(old)
            try:
                await voice_calls.leave_call(chat_id)
            except Exception:
                log.exception("Could not leave empty voice chat %s", chat_id)
            await update.effective_message.reply_text("⏹ صف خالی شد و پخش پایان یافت.")


async def clear_queue_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_player_access(update, context):
        return
    chat_id = update.effective_chat.id
    async with _queue_lock(chat_id):
        _discard_prefetch(chat_id)
        count = music_queue.clear(chat_id)
    await update.effective_message.reply_text(f"🧹 {count} آهنگ از صف انتظار پاک شد.")


async def shuffle_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_player_access(update, context):
        return
    chat_id = update.effective_chat.id
    async with _queue_lock(chat_id):
        _discard_prefetch(chat_id)
        count = music_queue.shuffle(chat_id)
        _schedule_prefetch(chat_id)
    await update.effective_message.reply_text(f"🔀 ترتیب {count} آهنگ صف به‌صورت تصادفی تغییر کرد.")


def normalize_fa(value: str) -> str:
    return (value or "").replace("ي", "ی").replace("ك", "ک").replace("\u200c", " ").strip().lower()


async def repeat_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_player_access(update, context):
        return
    chat_id = update.effective_chat.id
    text = normalize_fa(update.effective_message.text or "")
    if text.startswith("/repeat"):
        text = " ".join(context.args).strip().lower()
    mode = "track" if "آهنگ" in text or "track" in text else "queue" if "صف" in text or "queue" in text else "off"
    music_queue.set_repeat_mode(chat_id, mode)
    label = {"off": "خاموش", "track": "تکرار آهنگ جاری", "queue": "تکرار صف"}[mode]
    await update.effective_message.reply_text(f"🔁 حالت تکرار: {label}")


async def resume_queue_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_player_access(update, context):
        return
    chat_id = update.effective_chat.id
    async with _queue_lock(chat_id):
        if active_tracks.get(chat_id):
            await update.effective_message.reply_text("ℹ️ پخش در حال اجراست.")
            return
        track = await _start_next_locked(chat_id)
    if track:
        await update.effective_message.reply_text(f"▶️ پخش صف از سر گرفته شد: {track['title']}")
    else:
        await update.effective_message.reply_text("صف انتظار خالی است.")


async def persian_text_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if not message or not message.text:
        return
    raw = message.text.strip()
    text = normalize_fa(raw)
    if text in {"پخش", "بذار", "بنداز"}:
        await play_replied_message(update, context)
    elif text.startswith(("پخش آهنگ ", "پخش اهنگ ", "پخش موزیک ", "پخش موسیقی ")):
        await do_play(update, context, raw.split(maxsplit=2)[-1])
    elif text.startswith(("پخش ویدیو ", "پخش ویدئو ", "پخش فیلم ", "پخش کلیپ ")):
        await do_play(update, context, raw.split(maxsplit=2)[-1], is_video=True)
    elif text.startswith(("پخش ", "بذار ", "بنداز ")):
        await do_play(update, context, raw.split(maxsplit=1)[1])
    elif text in {"مکث", "توقف موقت"}:
        await voice_action(update, context, "pause")
    elif text in {"ادامه", "ادامه پخش", "شروع"}:
        await voice_action(update, context, "resume")
    elif text in {"توقف", "اتمام", "قطع"}:
        await voice_action(update, context, "stop")
    elif text in {"خروج", "خروج از ویس", "ترک ویس"}:
        await voice_action(update, context, "leave")
    elif text in {"بعدی", "رد", "آهنگ بعدی", "اهنگ بعدی"}:
        await skip_command(update, context)
    elif text in {"الان چی پخش میشه", "آهنگ فعلی", "در حال پخش"}:
        await now_playing_command(update, context)
    elif text in {"صف", "صف پخش", "لیست پخش"}:
        await queue_command(update, context)
    elif text in {"پاک کردن صف", "خالی کردن صف"}:
        await clear_queue_command(update, context)
    elif text in {"تصادفی", "مخلوط کردن صف"}:
        await shuffle_command(update, context)
    elif text in {"تکرار آهنگ", "تکرار اهنگ", "تکرار صف", "تکرار خاموش"}:
        await repeat_command(update, context)
    elif text in {"ادامه صف", "پخش صف"}:
        await resume_queue_command(update, context)
    elif re.fullmatch(r"صدا\s*[0-9۰-۹٠-٩]{1,3}", text):
        await set_volume_command(update, context)
    elif re.fullmatch(r"(?:جلو|پرش جلو|عقب|پرش عقب)\s+[0-9۰-۹٠-٩]{1,6}", text):
        await seek_command(update, context)

async def do_play(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    query: str,
    media_file_id: str | None = None,
    title_override: str | None = None,
    duration: int = 0,
    is_video: bool = False,
    media_type: str | None = None,
    telegram_message_id: int | None = None,
    telegram_media_class: str | None = None,
    mime_type: str | None = None,
    file_size: int | None = None,
    file_name: str | None = None,
) -> None:
    if not await require_player_access(update, context):
        return
    message, chat = update.effective_message, update.effective_chat
    if not is_group(update):
        await message.reply_text("این فرمان فقط داخل گروه دارای گفت‌وگوی صوتی قابل استفاده است.")
        return
    if not query and not media_file_id:
        await message.reply_text("نام آهنگ یا لینک را بنویس، یا روی فایل ریپلای کن و «پخش» را بفرست.")
        return
    requester, requester_id = _requester(update)
    request = {
        "_request_id": uuid.uuid4().hex,
        "kind": "telegram" if media_file_id else "query",
        "query": query,
        "file_id": media_file_id,
        "title": title_override or query,
        "duration": int(duration or 0),
        "is_video": bool(is_video),
        "media_type": media_type or ("video" if is_video else "audio"),
        "has_audio": True,
        "message_id": telegram_message_id,
        "media_class": telegram_media_class,
        "mime_type": mime_type,
        "file_size": file_size,
        "file_name": file_name,
        "requester": requester,
        "requester_id": requester_id,
    }
    status = await message.reply_text("🔎 درخواست موزیک دریافت شد…")
    async with _queue_lock(chat.id):
        is_active = bool(active_tracks.get(chat.id))
        removed_retries = 0
        removed_legacy_head = False
        if not is_active and media_file_id:
            removed_retries = music_queue.discard_startup_retries(chat.id)
            removed_legacy_head = music_queue.discard_legacy_head_telegram(chat.id)
        pending_before = music_queue.list(chat.id)
        try:
            # A newly selected item must play before a saved failed retry.
            # While a track is active, preserve normal FIFO queue behavior.
            position = music_queue.add(chat.id, request, front=not is_active)
        except QueueFullError as exc:
            await status.edit_text(f"⚠️ {exc}")
            return
        log.info(
            "Playback request queued: chat=%s message_id=%s kind=%s media_class=%s media_type=%s active=%s inserted_front=%s pending_before=%s removed_startup_retries=%s removed_legacy_head=%s head_before=%s",
            chat.id, request.get("message_id"), request.get("kind"),
            request.get("media_class"), request.get("media_type"), is_active,
            not is_active, len(pending_before), removed_retries, removed_legacy_head,
            (pending_before[0].get("title") if pending_before else None),
        )
        if is_active:
            _schedule_prefetch(chat.id)
            await status.edit_text(f"➕ به صف اضافه شد (جایگاه {position}).\n🎵 {request['title']}")
            return
        track = await _start_next_locked(chat.id)
    if track:
        track["panel_message_id"] = status.message_id
        if track.get("startup_failed"):
            await status.edit_text(
                "⚠️ پخش قبل از شروع صدا متوقف شد. درخواست در ابتدای صف نگه داشته شد؛ برای تلاش دوباره «ادامه صف» را بفرست."
            )
            return
        await status.edit_text(
            await panel_text(chat.id, track),
            reply_markup=playback_panel(track),
        )
    else:
        await status.edit_text("❌ این درخواست پخش نشد. خطا در گزارش برنامه ثبت شد.")

async def play_replied_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_player_access(update, context):
        return
    message = update.effective_message
    replied = message.reply_to_message if message else None
    if not replied:
        await message.reply_text("برای پخش مستقیم، روی پیام صوتی یا ویدیو ریپلای کن و «پخش» را بفرست.")
        return
    media = replied.animation or replied.audio or replied.video or replied.video_note or replied.voice
    is_animation = replied.animation is not None
    is_video = is_animation or replied.video is not None or replied.video_note is not None
    media_type = (
        "animation" if is_animation else
        "video" if is_video else
        "audio" if (replied.audio or replied.voice) else
        None
    )
    if not media and replied.document:
        # Telegram may expose a gallery-selected song as Document with a generic
        # MIME type. Accept the document and let ffprobe inspect its real streams.
        mime = (replied.document.mime_type or "").lower()
        filename = (replied.document.file_name or "").lower()
        media = replied.document
        is_animation = mime == "image/gif" or filename.endswith((".gif", ".webp"))
        is_video = (
            mime.startswith("video/")
            or is_animation
            or filename.endswith((".mp4", ".m4v", ".mov", ".webm", ".mkv", ".avi", ".3gp"))
        )
        media_type = "animation" if is_animation else "video" if is_video else "audio"
    if media:
        title = (
            getattr(media, "title", None)
            or getattr(media, "file_name", None)
            or replied.caption
            or "رسانهٔ تلگرام"
        )
        media_class = (
            "animation" if replied.animation else
            "video" if replied.video else
            "video_note" if replied.video_note else
            "voice" if replied.voice else
            "audio" if replied.audio else
            "document" if replied.document else
            "unknown"
        )
        mime_type = getattr(media, "mime_type", None)
        file_size = getattr(media, "file_size", None)
        file_name = getattr(media, "file_name", None)
        log.info(
            "Telegram reply media received: chat=%s command_message_id=%s replied_message_id=%s media_class=%s inferred_type=%s mime=%s size=%s duration=%s filename_ext=%s",
            update.effective_chat.id, message.message_id, replied.message_id,
            media_class, media_type, mime_type, file_size,
            getattr(media, "duration", 0),
            os.path.splitext(file_name or "")[1].lower() or None,
        )
        await do_play(
            update, context, "", media_file_id=media.file_id,
            title_override=title,
            duration=int(getattr(media, "duration", 0) or 0),
            is_video=is_video,
            media_type=media_type,
            telegram_message_id=replied.message_id,
            telegram_media_class=media_class,
            mime_type=mime_type,
            file_size=file_size,
            file_name=file_name,
        )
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
    chat = update.effective_chat
    if chat:
        async with _queue_lock(chat.id):
            await _seek_command_impl(update, context)


async def _seek_command_impl(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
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
        stream = _media_stream(
            track["url"],
            bool(track.get("is_video")),
            offset=target,
            speed=float(track.get("speed", 1.0)),
            has_audio=bool(track.get("has_audio", True)),
        )
        suppress_end_until[chat.id] = time.monotonic() + 2.5
        await voice_calls.play(chat.id, stream)
        track["paused"] = False
        direction_fa = "جلو" if forward else "عقب"
        await message.reply_text(f"⏩ پخش {actual} ثانیه به {direction_fa} رفت.")
    except Exception as exc:
        log.exception("Seek command failed for chat %s", chat.id)
        await message.reply_text(f"❌ جابه‌جایی زمان پخش ناموفق بود: {str(exc)[:300]}")


async def set_volume_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    if chat:
        async with _queue_lock(chat.id):
            await _set_volume_command_impl(update, context)


async def _set_volume_command_impl(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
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
        await message.reply_text("این فرمان فقط داخل گروه قابل استفاده است.")
        return
    if chat.id not in active_tracks:
        await message.reply_text("ℹ️ آهنگی در حال پخش نیست.")
        return
    try:
        await voice_calls.change_volume_call(chat.id, volume)
        track = active_tracks.get(chat.id)
        if track is not None:
            track["volume"] = volume
            track["muted"] = volume == 0
            if volume > 0:
                track["last_volume"] = volume
        await message.reply_text(f"🔊 میزان صدا روی {volume}٪ تنظیم شد.")
    except Exception as exc:
        log.exception("Volume command failed for chat %s", chat.id)
        await message.reply_text(f"❌ تنظیم صدا ناموفق بود: {str(exc)[:300]}")


async def voice_action(update: Update, context: ContextTypes.DEFAULT_TYPE, action: str) -> None:
    if not await require_player_access(update, context):
        return
    message, chat = update.effective_message, update.effective_chat
    if not is_group(update):
        await message.reply_text("این فرمان فقط داخل گروه قابل استفاده است.")
        return
    try:
        async with _queue_lock(chat.id):
            current = active_tracks.get(chat.id)
            if action == "pause":
                if not current:
                    await message.reply_text("ℹ️ آهنگی در حال پخش نیست.")
                    return
                if not current.get("paused"):
                    try:
                        current["offset"] += float(await voice_calls.time(chat.id))
                    except Exception:
                        pass
                await voice_calls.pause(chat.id)
                current["paused"] = True
                reply = "⏸ پخش مکث شد."
            elif action == "resume":
                if not current:
                    await message.reply_text("ℹ️ آهنگی برای ادامه وجود ندارد. برای ادامه صف «ادامه صف» را بفرست.")
                    return
                await voice_calls.resume(chat.id)
                current["paused"] = False
                reply = "▶️ پخش ادامه پیدا کرد."
            elif action == "leave":
                if current and current.get("request"):
                    try:
                        music_queue.add(chat.id, current["request"], front=True)
                    except QueueFullError:
                        log.warning("Could not preserve current track because queue is full in chat %s", chat.id)
                suppress_end_until[chat.id] = time.monotonic() + 10.0
                await voice_calls.leave_call(chat.id)
                _cleanup_track(active_tracks.pop(chat.id, None))
                reply = "👋 اکانت پخش از ویس‌چت خارج شد؛ صف حفظ شد."
            else:
                suppress_end_until[chat.id] = time.monotonic() + 10.0
                await voice_calls.leave_call(chat.id)
                _cleanup_track(active_tracks.pop(chat.id, None))
                _discard_prefetch(chat.id)
                count = music_queue.clear(chat.id)
                reply = f"⏹ پخش متوقف شد و {count} مورد صف پاک شد."
        await message.reply_text(reply)
    except Exception as exc:
        log.exception("Voice command %s failed for chat %s", action, chat.id)
        await message.reply_text(f"❌ اجرای فرمان ناموفق بود: {str(exc)[:300]}")

async def playback_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or query.message is None:
        return
    # Acknowledge the Telegram callback immediately; access checks and playback work follow.
    await query.answer()
    if not await has_player_access(update, context, query.from_user.id):
        await query.message.reply_text("⛔ فقط مالک گروه، سازنده ربات و مدیران پلیر اجازه کنترل دارند.")
        return
    async with _queue_lock(query.message.chat.id):
        await _playback_callback_impl(update, context)


async def _playback_callback_impl(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or query.message is None:
        return
    chat_id = query.message.chat.id
    parts = (query.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""
    track = active_tracks.get(chat_id)
    if action == "queue":
        pending = music_queue.list(chat_id)
        body = "📜 صف پخش خالی است." if not pending else "📜 صف پخش:\n" + "\n".join(f"{i}. {item.get('title') or item.get('query') or 'رسانهٔ تلگرام'}" for i, item in enumerate(pending[:20], 1))
        await query.message.reply_text(body)
        return
    if action == "skip":
        if not active_tracks.get(chat_id):
            await query.message.reply_text("ℹ️ آهنگی در حال پخش نیست.")
            return
        old = active_tracks.get(chat_id)
        next_track = await _start_next_locked(chat_id)
        if next_track:
            await query.message.reply_text(f"⏭ آهنگ بعدی: {next_track['title']}")
        else:
            active_tracks.pop(chat_id, None)
            _cleanup_track(old)
            await voice_calls.leave_call(chat_id)
            await query.message.reply_text("⏹ صف خالی شد.")
        return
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
            suppress_end_until[chat_id] = time.monotonic() + 10.0
            await voice_calls.leave_call(chat_id)
            _cleanup_track(active_tracks.pop(chat_id, None))
            _discard_prefetch(chat_id)
            cleared = music_queue.clear(chat_id)
            await query.edit_message_text(f"⏹ پخش متوقف شد؛ {cleared} مورد صف پاک شد.")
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
            stream = _media_stream(
                track["url"],
                bool(track.get("is_video")),
                offset=position,
                speed=float(track.get("speed", 1.0)),
                has_audio=bool(track.get("has_audio", True)),
            )
            suppress_end_until[chat_id] = time.monotonic() + 2.5
            await voice_calls.play(chat_id, stream)
            track["paused"] = False
        elif action == "close":
            await query.edit_message_reply_markup(reply_markup=None)
            return
        elif action != "refresh":
            await query.message.reply_text("این دکمه شناخته نشد.")
            return
        await query.edit_message_text(
            await panel_text(chat_id, track),
            reply_markup=playback_panel(track),
        )
    except Exception as exc:
        log.exception("Playback panel action %s failed for chat %s", action, chat_id)
        await query.message.reply_text(f"❌ خطا در اجرای فرمان: {str(exc)[:180]}")


async def pause(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await voice_action(update, context, "pause")


async def resume(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await voice_action(update, context, "resume")


async def stop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await voice_action(update, context, "stop")


async def leave(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await voice_action(update, context, "leave")


async def post_init(application: Application) -> None:
    global user_client, voice_calls, telegram_bot
    telegram_bot = application.bot
    user_client = TelegramClient(StringSession(SESSION_STRING), int(API_ID), API_HASH)
    await user_client.connect()
    if not await user_client.is_user_authorized():
        raise RuntimeError("SESSION_STRING معتبر نیست؛ نشست اکانت پخش باید دوباره ساخته شود.")
    check_ffmpeg_runtime()
    voice_calls = PyTgCalls(user_client)
    voice_calls.on_update(pytgcalls_filters.stream_end())(_stream_end_handler)
    await voice_calls.start()
    log.info("PULSE-MUSIC voice account connected; stream-end queue handler registered.")


async def post_shutdown(application: Application) -> None:
    for _, task in list(prefetch_tasks.values()):
        task.cancel()
    if prefetch_tasks:
        await asyncio.gather(
            *(task for _, task in prefetch_tasks.values()),
            return_exceptions=True,
        )
    for chat_id in list(prefetched_media):
        _discard_prefetch(chat_id)

    if voice_calls is not None:
        stop_method = getattr(voice_calls, "stop", None)
        if callable(stop_method):
            try:
                stop_result = stop_method()
                if asyncio.iscoroutine(stop_result):
                    await stop_result
            except Exception:
                log.exception("Error stopping PyTgCalls")
        else:
            # PyTgCalls 3.0.1 may not expose stop(); close active group calls safely.
            for chat_id in tuple(active_tracks):
                try:
                    await voice_calls.leave_call(chat_id)
                except Exception:
                    log.debug(
                        "Voice call already closed during shutdown: chat=%s",
                        chat_id,
                        exc_info=True,
                    )

    for track in list(active_tracks.values()):
        _cleanup_track(track)
    active_tracks.clear()

    if user_client is not None and user_client.is_connected():
        try:
            await user_client.disconnect()
        except Exception:
            log.exception("Error disconnecting the voice account")


def main() -> None:
    validate_config()
    app = Application.builder().token(BOT_TOKEN).concurrent_updates(16).post_init(post_init).post_shutdown(post_shutdown).build()
    app.add_error_handler(telegram_error_handler)
    app.add_handler(CallbackQueryHandler(playback_callback, pattern=r"^pulse:(pause|resume|stop|refresh|close|mute|skip|queue|volume:-?\d+|seek:-?\d+|speed:-?\d+(?:\.\d+)?)$"))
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
    app.add_handler(CommandHandler("queue", queue_command))
    app.add_handler(CommandHandler(["np", "nowplaying"], now_playing_command))
    app.add_handler(CommandHandler("skip", skip_command))
    app.add_handler(CommandHandler("clear", clear_queue_command))
    app.add_handler(CommandHandler("shuffle", shuffle_command))
    app.add_handler(CommandHandler("repeat", repeat_command))
    app.add_handler(CommandHandler("next", resume_queue_command))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, persian_text_command))
    load_player_admins()
    log.info("Starting PULSE-MUSIC polling bot.")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
