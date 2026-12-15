import os
import unittest
from unittest.mock import patch

from PULSE_MUSIC.CONFIGURATION.ENVIRONMENT_VARIABLES import read_environment


class EnvironmentSettingsTests(unittest.TestCase):
    def test_reads_environment_values(self):
        with patch.dict(os.environ, {
            "BOT_TOKEN": "test-token", "API_ID": "123", "API_HASH": "hash",
            "SESSION_STRING": "session", "OWNER_ID": "456",
        }, clear=True):
            settings = read_environment()
        self.assertEqual(settings.bot_token, "test-token")
        self.assertEqual(settings.api_id, "123")
        self.assertEqual(settings.owner_id, 456)

    def test_invalid_owner_id_is_reported(self):
        with patch.dict(os.environ, {"OWNER_ID": "not-a-number"}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "OWNER_ID"):
                read_environment()


if __name__ == "__main__":
    unittest.main()
