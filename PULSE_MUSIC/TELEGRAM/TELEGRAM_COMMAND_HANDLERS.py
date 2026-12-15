"""Telegram slash-command and Persian command handler exports.

These exports provide a stable modular API while legacy callbacks are migrated
without changing the existing Telegram update behavior.
"""
from __future__ import annotations

_EXPORTS = ["start","help_command","music","play","pause","resume","stop","leave","queue_command","skip_command","clear_queue_command","shuffle_command","repeat_command","resume_queue_command","now_playing_command","promote_music","demote_music"]


def __getattr__(name: str):
    if name not in _EXPORTS:
        raise AttributeError(name)
    from BOT import __dict__ as runtime
    return runtime[name]


__all__ = list(_EXPORTS)
