import json
import tempfile
import unittest
from subprocess import CompletedProcess
from unittest.mock import patch

from stream_diagnostics import build_media_ffmpeg_parameters, classify_media_streams, inspect_local_media, is_startup_stream_end, media_stream_flags, stream_source_label, video_output_parameters


class StreamDiagnosticsTests(unittest.TestCase):
    def test_audio_document_is_classified_as_audio(self):
        self.assertEqual(classify_media_streams(has_audio=True, has_video=False), "audio")

    def test_video_document_with_audio_is_classified_as_video(self):
        self.assertEqual(classify_media_streams(has_audio=True, has_video=True), "video")

    def test_silent_video_document_is_classified_as_video(self):
        self.assertEqual(classify_media_streams(has_audio=False, has_video=True), "video")

    def test_document_without_audio_or_video_is_rejected(self):
        self.assertIsNone(classify_media_streams(has_audio=False, has_video=False))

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

    def test_audio_ffmpeg_options_disable_video_and_scope_audio_filter_after_input(self):
        command = build_media_ffmpeg_parameters(is_video=False, speed=1.2)
        self.assertIn("--base -atstart -threads 1", command)
        self.assertIn("--audio -atmid -af atempo=1.2", command)
        self.assertNotIn("--video", command)
        self.assertNotIn("--mid", command)
        self.assertNotIn("--start", command)
        self.assertNotIn("-ss", command)

    def test_video_ffmpeg_options_include_video_scaler_and_audio_filter(self):
        command = build_media_ffmpeg_parameters(is_video=True, offset=31.25, speed=0.9)
        self.assertIn("-ss 31.25", command)
        self.assertIn("--audio -atmid -af atempo=0.9", command)
        self.assertIn("--video -atmid -sws_flags lanczos", command)

    def test_video_output_parameters_preserve_portrait_720p_at_30fps(self):
        self.assertEqual(video_output_parameters(720, 1280, "30000/1001"), (720, 1280, 30))

    def test_video_output_parameters_preserve_landscape_720p_at_30fps(self):
        self.assertEqual(video_output_parameters(1280, 720, "30/1"), (1280, 720, 30))

    def test_video_output_parameters_downscale_high_resolution_to_720p(self):
        self.assertEqual(video_output_parameters(1920, 1080, "60/1"), (1280, 720, 30))
        self.assertEqual(video_output_parameters(1080, 1920, "60/1"), (720, 1280, 30))

    def test_video_output_parameters_do_not_upscale_small_sources(self):
        self.assertEqual(video_output_parameters(360, 640, "24/1"), (360, 640, 24))
        self.assertEqual(video_output_parameters(640, 360, "15/1"), (640, 360, 15))

    def test_video_output_parameters_preserve_aspect_ratio_and_even_dimensions(self):
        width, height, fps = video_output_parameters(1080, 1440, "29.97")
        self.assertEqual((width, height, fps), (720, 960, 30))
        self.assertEqual(width % 2, 0)
        self.assertEqual(height % 2, 0)

    def test_video_output_parameters_fallback_for_missing_metadata(self):
        self.assertEqual(video_output_parameters(None, None, None), (720, 720, 30))

    def test_stream_flags_for_audio_only_media(self):
        self.assertEqual(media_stream_flags(is_video=False, has_audio=True), (True, False))

    def test_stream_flags_for_video_with_audio(self):
        self.assertEqual(media_stream_flags(is_video=True, has_audio=True), (True, True))

    def test_stream_flags_for_gif_or_silent_video(self):
        self.assertEqual(media_stream_flags(is_video=True, has_audio=False), (False, True))

    def test_audio_speed_is_clamped(self):
        command = build_media_ffmpeg_parameters(is_video=False, speed=9.0)
        self.assertIn("atempo=2.0", command)


    def test_local_media_probe_and_decode_success(self):
        with tempfile.NamedTemporaryFile() as media:
            probe_output = json.dumps({
                "format": {"format_name": "mov,mp4", "duration": "12.5"},
                "streams": [{"codec_type": "audio", "codec_name": "aac", "sample_rate": "48000", "avg_frame_rate": "0/0"}],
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
        self.assertTrue(result["has_audio"])
        self.assertFalse(result["has_video"])

    def test_local_media_probe_captures_video_frame_rate(self):
        with tempfile.NamedTemporaryFile() as media:
            probe_output = json.dumps({
                "format": {"format_name": "mov,mp4", "duration": "22.5"},
                "streams": [{
                    "codec_type": "video", "codec_name": "h264",
                    "width": 720, "height": 1280,
                    "avg_frame_rate": "30/1", "r_frame_rate": "30/1",
                    "pix_fmt": "yuv420p",
                }],
            })
            with patch("stream_diagnostics.shutil.which", side_effect=["/usr/bin/ffprobe", "/usr/bin/ffmpeg"]), patch(
                "stream_diagnostics.subprocess.run",
                side_effect=[
                    CompletedProcess([], 0, stdout=probe_output, stderr=""),
                    CompletedProcess([], 0, stdout="", stderr=""),
                ],
            ):
                result = inspect_local_media(media.name)
        self.assertEqual(result["streams"][0]["width"], 720)
        self.assertEqual(result["streams"][0]["height"], 1280)
        self.assertEqual(result["streams"][0]["avg_frame_rate"], "30/1")
        self.assertEqual(result["streams"][0]["pix_fmt"], "yuv420p")

    def test_local_media_probe_detects_silent_animation(self):
        with tempfile.NamedTemporaryFile() as media:
            probe_output = json.dumps({
                "format": {"format_name": "mov,mp4", "duration": "4.0"},
                "streams": [{"codec_type": "video", "codec_name": "h264", "width": 480, "height": 480}],
            })
            with patch("stream_diagnostics.shutil.which", side_effect=["/usr/bin/ffprobe", "/usr/bin/ffmpeg"]), patch(
                "stream_diagnostics.subprocess.run",
                side_effect=[
                    CompletedProcess([], 0, stdout=probe_output, stderr=""),
                    CompletedProcess([], 0, stdout="", stderr=""),
                ],
            ):
                result = inspect_local_media(media.name)
        self.assertTrue(result["has_video"])
        self.assertFalse(result["has_audio"])
        self.assertEqual(media_stream_flags(is_video=True, has_audio=result["has_audio"]), (False, True))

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
