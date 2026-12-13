import unittest

from stream_diagnostics import is_startup_stream_end, stream_source_label


class StreamDiagnosticsTests(unittest.TestCase):
    def test_very_early_end_is_startup_failure(self):
        self.assertTrue(is_startup_stream_end(100.0, 102.0, 10.0))

    def test_end_after_grace_is_normal_completion(self):
        self.assertFalse(is_startup_stream_end(100.0, 111.0, 10.0))

    def test_future_start_time_is_clamped_to_zero_elapsed(self):
        self.assertTrue(is_startup_stream_end(105.0, 100.0, 10.0))

    def test_source_label_hides_credentials_path_and_query(self):
        self.assertEqual(
            stream_source_label("https://user:secret@media.example/audio?id=private"),
            "media.example",
        )

    def test_local_file_label(self):
        self.assertEqual(stream_source_label("/tmp/track.media", local_file=True), "local-file")


if __name__ == "__main__":
    unittest.main()
