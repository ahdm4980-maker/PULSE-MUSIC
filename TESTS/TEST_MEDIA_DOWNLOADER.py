import os
import tempfile
import unittest

from PULSE_MUSIC.MEDIA.TELEGRAM_MEDIA_DOWNLOADER import download_telegram_media


class FakeTelegramFile:
    file_size = 5

    async def download_to_drive(self, custom_path):
        with open(custom_path, "wb") as output:
            output.write(b"small")


class FakeBot:
    async def get_file(self, file_id):
        return FakeTelegramFile()


class FakeLargeBot:
    async def get_file(self, file_id):
        raise RuntimeError("BadRequest: File is too big")


class FakeUserClient:
    async def get_messages(self, chat_id, ids):
        return type("Message", (), {"media": object()})()

    async def download_media(self, message, file):
        with open(file, "wb") as output:
            output.write(b"large-media")
        return file


class TelegramMediaDownloaderTests(unittest.IsolatedAsyncioTestCase):
    async def test_regular_files_use_bot_api(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "media.bin")
            result = await download_telegram_media(
                bot=FakeBot(), user_client=None, chat_id=-100, message_id=10,
                file_id="regular", destination=path,
            )
            self.assertEqual(result["method"], "bot_api")
            self.assertEqual(os.path.getsize(path), 5)

    async def test_large_files_fall_back_to_telethon(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "media.bin")
            result = await download_telegram_media(
                bot=FakeLargeBot(), user_client=FakeUserClient(), chat_id=-100,
                message_id=10, file_id="large", destination=path,
            )
            self.assertEqual(result["method"], "telethon")
            self.assertEqual(os.path.getsize(path), len(b"large-media"))

    async def test_unrelated_bot_api_errors_are_not_hidden(self):
        class BrokenBot:
            async def get_file(self, file_id):
                raise RuntimeError("network unavailable")

        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "media.bin")
            with self.assertRaisesRegex(RuntimeError, "network unavailable"):
                await download_telegram_media(
                    bot=BrokenBot(), user_client=FakeUserClient(), chat_id=-100,
                    message_id=10, file_id="id", destination=path,
                )


if __name__ == "__main__":
    unittest.main()
