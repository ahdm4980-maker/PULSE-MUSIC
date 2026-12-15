"""Telegram media download with a Telethon fallback for Bot API size limits."""
from __future__ import annotations

import os
from typing import Any


async def download_telegram_media(
    *,
    bot: Any,
    user_client: Any,
    chat_id: int,
    message_id: int | None,
    file_id: str,
    destination: str,
) -> dict[str, Any]:
    """Try Bot API first; use the user account only for an explicit size-limit error."""
    try:
        telegram_file = await bot.get_file(file_id)
        await telegram_file.download_to_drive(custom_path=destination)
        return {
            "method": "bot_api",
            "expected_size": getattr(telegram_file, "file_size", None),
            "actual_size": os.path.getsize(destination),
        }
    except Exception as bot_error:
        if "file is too big" not in str(bot_error).lower():
            raise
        if user_client is None or not message_id:
            raise RuntimeError(
                "Bot API rejected this large file and no source message is available "
                "for the Telethon download fallback."
            ) from bot_error

        source_message = await user_client.get_messages(chat_id, ids=message_id)
        if source_message is None or not getattr(source_message, "media", None):
            raise RuntimeError(
                "The original Telegram media message could not be retrieved for fallback download."
            ) from bot_error

        downloaded_path = await user_client.download_media(source_message, file=destination)
        if not downloaded_path or not os.path.isfile(destination):
            raise RuntimeError("Telethon did not produce the requested media file.") from bot_error

        return {
            "method": "telethon",
            "expected_size": None,
            "actual_size": os.path.getsize(destination),
        }
