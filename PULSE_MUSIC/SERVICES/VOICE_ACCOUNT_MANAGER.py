"""Telethon/PyTgCalls voice-account lifecycle exports.

These exports provide a stable modular API while legacy callbacks are migrated
without changing the existing Telegram update behavior.
"""
from __future__ import annotations

_EXPORTS = ["post_init","post_shutdown"]


def __getattr__(name: str):
    if name not in _EXPORTS:
        raise AttributeError(name)
    from BOT import __dict__ as runtime
    return runtime[name]


__all__ = list(_EXPORTS)
