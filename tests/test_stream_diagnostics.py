import json
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from stream_diagnostics import inspect_local_media, is_startup_stream_end, stream_source_label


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


    def test_local_media_probe_and_decode_success(self):
        with tempfile.NamedTemporaryFile() as media:
            probe_output = json.dumps({
                "format": {"format_name": "mov,mp4", "duration": "12.5"},
                "streams": [{"codec_type": "audio", "codec_name": "aac", "sample_rate": "48000"}],
            })
            with patch("stream_diagnostics.shutil.which", side_effect=["/usr/bin/ffprobe", "/usr/bin/ffmpeg"]), patch(
                "stream_diagnostics.subprocess.run",
                side_effect=[
                    CompletedProcess([], 0, stdout=probe_output, stderr=""),
                    CompletedProcess([], 0, stdout="", stderr=""),
                ],
            ):
                result = inspect_local_media(media.name)
        self.assertEqual(result["probe_exit"], 0)
        self.assertEqual(result["decode_exit"], 0)
        self.assertEqual(result["format"], "mov,mp4")
        self.assertEqual(result["streams"][0]["codec_name"], "aac")

    def test_local_media_probe_failure_is_reported(self):
        with tempfile.NamedTemporaryFile() as media:
            with patch("stream_diagnostics.shutil.which", side_effect=["/usr/bin/ffprobe", "/usr/bin/ffmpeg"]), patch(
                "stream_diagnostics.subprocess.run",
                side_effect=[
                    CompletedProcess([], 1, stdout="", stderr="Invalid data found"),
                    CompletedProcess([], 1, stdout="", stderr="decode failed"),
                ],
            ):
                result = inspect_local_media(media.name)
        self.assertEqual(result["probe_exit"], 1)
        self.assertEqual(result["decode_exit"], 1)
        self.assertIn("Invalid data", result["probe_stderr"])
        self.assertIn("decode failed", result["decode_stderr"])


if __name__ == "__main__":
    unittest.main()
