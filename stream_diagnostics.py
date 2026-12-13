"""Small, dependency-free helpers for diagnosing voice stream startup."""

from urllib.parse import urlsplit


def is_startup_stream_end(started_at: float, ended_at: float, grace_seconds: float) -> bool:
    """Return True when a stream ends before its startup grace period elapses."""
    elapsed = max(0.0, float(ended_at) - float(started_at))
    return elapsed < max(0.0, float(grace_seconds))


def stream_source_label(url: str, *, local_file: bool = False) -> str:
    """Return a safe source label without query strings, paths, or credentials."""
    if local_file:
        return "local-file"
    try:
        return urlsplit(str(url)).hostname or "resolved-media"
    except (TypeError, ValueError):
        return "resolved-media"
