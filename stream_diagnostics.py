"""Small, dependency-free helpers for diagnosing voice stream startup."""

import json
import os
import shutil
import subprocess
from urllib.parse import urlsplit


def is_startup_stream_end(started_at: float, ended_at: float, grace_seconds: float) -> bool:
    """Return True when a stream ends before its startup grace period elapses."""
    elapsed = max(0.0, float(ended_at) - float(started_at))
    return elapsed < max(0.0, float(grace_seconds))


def classify_media_streams(*, has_audio: bool, has_video: bool) -> str | None:
    """Classify downloaded media from its actual streams, not Telegram MIME hints."""
    if has_video:
        return "video"
    if has_audio:
        return "audio"
    return None


def stream_source_label(url: str, *, local_file: bool = False) -> str:
    """Return a safe source label without query strings, paths, or credentials."""
    if local_file:
        return "local-file"
    try:
        return urlsplit(str(url)).hostname or "resolved-media"
    except (TypeError, ValueError):
        return "resolved-media"


def inspect_local_media(path: str, *, timeout: float = 12.0) -> dict:
    """Probe and briefly decode a local media file without changing playback."""
    ffprobe = shutil.which("ffprobe")
    ffmpeg = shutil.which("ffmpeg")
    result = {
        "available": bool(ffprobe and ffmpeg),
        "size_bytes": None,
        "probe_exit": None,
        "format": None,
        "duration": None,
        "streams": [],
        "has_audio": False,
        "has_video": False,
        "probe_stderr": "",
        "decode_exit": None,
        "decode_stderr": "",
    }
    try:
        result["size_bytes"] = os.path.getsize(path)
    except OSError as exc:
        result["probe_stderr"] = f"file_stat: {type(exc).__name__}: {exc}"
        return result

    if not ffprobe:
        result["probe_stderr"] = "ffprobe executable not found"
        return result
    if not ffmpeg:
        result["probe_stderr"] = "ffmpeg executable not found"
        return result

    try:
        probe = subprocess.run(
            [
                ffprobe, "-v", "error", "-show_entries",
                "format=format_name,duration:stream=codec_type,codec_name,width,height,sample_rate,channels,avg_frame_rate,r_frame_rate,pix_fmt",
                "-of", "json", path,
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        result["probe_exit"] = probe.returncode
        result["probe_stderr"] = (probe.stderr or "")[:1200]
        if probe.stdout:
            try:
                metadata = json.loads(probe.stdout)
                media_format = metadata.get("format") or {}
                result["format"] = media_format.get("format_name")
                result["duration"] = media_format.get("duration")
                result["streams"] = [
                    {
                        key: stream.get(key)
                        for key in ("codec_type", "codec_name", "width", "height", "sample_rate", "channels", "avg_frame_rate", "r_frame_rate", "pix_fmt")
                        if stream.get(key) is not None
                    }
                    for stream in metadata.get("streams", [])
                ]
                stream_types = {stream.get("codec_type") for stream in metadata.get("streams", [])}
                result["has_audio"] = "audio" in stream_types
                result["has_video"] = "video" in stream_types
            except (TypeError, ValueError):
                result["probe_stderr"] = (result["probe_stderr"] + " | invalid ffprobe JSON")[:1200]
    except subprocess.TimeoutExpired:
        result["probe_stderr"] = f"ffprobe timed out after {timeout:g}s"
    except OSError as exc:
        result["probe_stderr"] = f"ffprobe execution failed: {type(exc).__name__}: {exc}"

    try:
        decode = subprocess.run(
            [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-threads", "1",
             "-i", path, "-t", "2", "-f", "null", "-"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        result["decode_exit"] = decode.returncode
        result["decode_stderr"] = (decode.stderr or "")[:1600]
    except subprocess.TimeoutExpired:
        result["decode_stderr"] = f"ffmpeg decode check timed out after {timeout:g}s"
    except OSError as exc:
        result["decode_stderr"] = f"ffmpeg execution failed: {type(exc).__name__}: {exc}"

    return result



def build_media_ffmpeg_parameters(
    *,
    is_video: bool,
    offset: float = 0,
    speed: float = 1.0,
) -> str:
    """Build correctly scoped FFmpeg options for PyTgCalls 3.0.1.

    Input options (thread count and seek position) belong before -i.
    Audio filters and video scaler options belong after -i in their
    respective stream-specific option groups.
    """
    safe_speed = max(0.5, min(2.0, float(speed)))
    parts = ["--base", "-atstart", "-threads", "1"]
    if float(offset) > 0:
        parts.extend(["-ss", f"{float(offset):.2f}"])
    parts.extend(["--audio", "-atmid", "-af", f"atempo={safe_speed:.1f}"])
    if is_video:
        parts.extend(["--video", "-atmid", "-sws_flags", "lanczos"])
    return " ".join(parts)


def video_output_parameters(
    source_width: int | None,
    source_height: int | None,
    source_frame_rate: str | int | float | None,
) -> tuple[int, int, int]:
    """Select the highest Telegram group-call profile without upscaling.

    Telegram group-call video is limited to 720p at up to 30 fps. Preserve
    the source aspect ratio and native dimensions whenever they fit inside
    that limit; downscale larger sources proportionally. Never upscale small
    sources, since that cannot restore detail and only wastes CPU/bandwidth.
    """
    try:
        width = int(source_width or 0)
        height = int(source_height or 0)
    except (TypeError, ValueError):
        width, height = 0, 0

    if width > 0 and height > 0:
        if width >= height:
            max_width, max_height = 1280, 720
        else:
            max_width, max_height = 720, 1280
        scale = min(1.0, max_width / width, max_height / height)
        output_width = max(2, int(width * scale) // 2 * 2)
        output_height = max(2, int(height * scale) // 2 * 2)
    else:
        # Metadata fallback: conservative square canvas within the 720p cap.
        output_width, output_height = 720, 720

    try:
        rate_text = str(source_frame_rate or "").strip()
        if "/" in rate_text:
            numerator, denominator = rate_text.split("/", 1)
            denominator_value = float(denominator)
            frame_rate = float(numerator) / denominator_value if denominator_value else 30.0
        else:
            frame_rate = float(rate_text) if rate_text else 30.0
    except (TypeError, ValueError, ZeroDivisionError):
        frame_rate = 30.0

    if frame_rate <= 0:
        frame_rate = 30.0
    output_fps = max(1, min(30, round(frame_rate)))
    return output_width, output_height, output_fps


def media_stream_flags(*, is_video: bool, has_audio: bool = True) -> tuple[bool, bool]:
    """Return (audio_required, video_required) for a PyTgCalls MediaStream."""
    if is_video:
        return bool(has_audio), True
    return True, False
