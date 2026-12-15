"""PyTgCalls MediaStream construction kept separate from Telegram handlers."""
from __future__ import annotations

import logging

from pytgcalls.types import MediaStream
from pytgcalls.types.raw import VideoParameters

from PULSE_MUSIC.MEDIA.FFMPEG_STREAM_PARAMETERS import (
    build_media_ffmpeg_parameters,
    media_stream_flags,
    video_output_parameters,
)

log = logging.getLogger("pulse-music.playback")


def create_media_stream(
    *,
    url: str,
    is_video: bool,
    offset: float = 0,
    speed: float = 1.0,
    has_audio: bool = True,
    video_width: int | None = None,
    video_height: int | None = None,
    video_frame_rate: str | int | float | None = None,
) -> MediaStream:
    ffmpeg_args = build_media_ffmpeg_parameters(is_video=is_video, offset=offset, speed=speed)
    audio_required, video_required = media_stream_flags(is_video=is_video, has_audio=has_audio)
    audio_flag = MediaStream.Flags.REQUIRED if audio_required else MediaStream.Flags.IGNORE
    video_flag = MediaStream.Flags.REQUIRED if video_required else MediaStream.Flags.IGNORE

    if is_video:
        output_width, output_height, output_fps = video_output_parameters(
            video_width, video_height, video_frame_rate,
        )
        log.info(
            "Video stream parameters: source=%sx%s source_fps=%s output_limit=%sx%s output_fps=%s",
            video_width, video_height, video_frame_rate,
            output_width, output_height, output_fps,
        )
        return MediaStream(
            url,
            audio_flags=audio_flag,
            video_parameters=VideoParameters(
                width=output_width,
                height=output_height,
                frame_rate=output_fps,
            ),
            video_flags=video_flag,
            ffmpeg_parameters=ffmpeg_args,
        )

    return MediaStream(
        url,
        audio_flags=audio_flag,
        video_flags=video_flag,
        ffmpeg_parameters=ffmpeg_args,
    )
