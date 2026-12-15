"""Create a Telethon StringSession locally; never commit its output."""
import asyncio
from telethon import TelegramClient
from telethon.sessions import StringSession


async def main() -> None:
    api_id = int(input("API_ID: ").strip())
    api_hash = input("API_HASH: ").strip()
    client = TelegramClient(StringSession(), api_id, api_hash)
    await client.start()
    print("\nاین مقدار محرمانه است؛ فقط در متغیر SESSION_STRING هاست قرار بده:\n")
    print(client.session.save())
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
