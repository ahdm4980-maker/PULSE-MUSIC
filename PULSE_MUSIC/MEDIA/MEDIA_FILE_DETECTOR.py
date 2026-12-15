"""Media stream classification based on probed codecs, not MIME labels."""
from __future__ import annotations


def detect_media_type(*, has_audio: bool, has_video: bool) -> str | None:
    if has_video:
        return "video"
    if has_audio:
        return "audio"
    return None
