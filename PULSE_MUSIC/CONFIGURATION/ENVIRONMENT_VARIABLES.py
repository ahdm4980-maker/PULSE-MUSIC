"""Typed access to PULSE-MUSIC environment configuration."""
from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class EnvironmentSettings:
    bot_token: str
    api_id: str
    api_hash: str
    session_string: str
    owner_id: int


def read_environment() -> EnvironmentSettings:
    owner_raw = (os.getenv("OWNER_ID") or "0").strip()
    try:
        owner_id = int(owner_raw or "0")
    except ValueError as exc:
        raise RuntimeError("OWNER_ID باید یک عدد صحیح باشد.") from exc

    return EnvironmentSettings(
        bot_token=(os.getenv("BOT_TOKEN") or "").strip(),
        api_id=(os.getenv("API_ID") or "").strip(),
        api_hash=(os.getenv("API_HASH") or "").strip(),
        session_string=(os.getenv("SESSION_STRING") or "").strip(),
        owner_id=owner_id,
    )
