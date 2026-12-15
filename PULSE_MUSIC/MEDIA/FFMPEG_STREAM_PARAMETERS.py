"""Single source of truth for PyTgCalls FFmpeg stream parameters."""
from STREAM_DIAGNOSTICS import (
    build_media_ffmpeg_parameters,
    media_stream_flags,
    video_output_parameters,
)

__all__ = [
    "build_media_ffmpeg_parameters",
    "media_stream_flags",
    "video_output_parameters",
]
