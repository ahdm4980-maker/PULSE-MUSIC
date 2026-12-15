"""Centralized, privacy-conscious Telegram application error reporting."""
from __future__ import annotations

import logging
from typing import Any

import sentry_sdk

log = logging.getLogger("pulse-music.errors")


async def telegram_error_handler(update: Any, context: Any) -> None:
    error = getattr(context, "error", None)
    if error is None:
        log.error("Telegram application reported an error without exception details.")
        return

    log.error(
        "Unhandled Telegram application error: %s",
        type(error).__name__,
        exc_info=(type(error), error, error.__traceback__),
    )
    sentry_sdk.capture_exception(error)
