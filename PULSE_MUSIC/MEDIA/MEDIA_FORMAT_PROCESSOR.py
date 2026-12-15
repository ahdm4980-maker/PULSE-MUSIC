"""Media inspection facade used by the playback preparation pipeline."""
from __future__ import annotations

from typing import Any

from STREAM_DIAGNOSTICS import inspect_local_media


def inspect_media(path: str, *, timeout: float = 12.0) -> dict[str, Any]:
    return inspect_local_media(path, timeout=timeout)
