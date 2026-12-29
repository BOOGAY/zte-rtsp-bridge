"""Check timed self-test output without a camera, real account, or shell redirection."""

import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import bridge


class DestinationTests(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec("imageio_ffmpeg"), "optional imageio-ffmpeg")
    def test_terminal_and_text_only_stdout_never_receive_transport_streams(self):
        terminal = Mock(buffer=Mock(isatty=Mock(return_value=True)))
        terminal.isatty.return_value = True
        for output in (terminal, io.StringIO(), None):
            for argv in ([], ["--seconds", "1"]):
                with self.subTest(argv=argv, output=type(output).__name__), \
                     patch.object(bridge.zte, "load_state", return_value={"oid": "default"}), \
                     patch.object(bridge, "run_session", return_value=0) as run, \
                     patch.object(bridge.sys, "stdout", output), redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(bridge.main(argv), 2)
                    run.assert_not_called()
                    self.assertIn("--discard", err.getvalue())
                    self.assertIn("--output", err.getvalue())

    @unittest.skipUnless(importlib.util.find_spec("imageio_ffmpeg"), "optional imageio-ffmpeg")
    def test_normal_pipe_uses_the_selected_device_or_default_when_omitted(self):
        with tempfile.TemporaryFile() as output, \
             patch.object(bridge.zte, "load_state", return_value={"oid": "default"}), \
             patch.object(bridge, "run_session", return_value=0) as run, \
             patch.object(bridge.sys, "stdout", Mock(buffer=output)):
            for argv, expected in (([], "default"), (["--oid", "second"], "second")):
                self.assertEqual(bridge.main(argv), 0)
                self.assertEqual(run.call_args.args[1], expected)
                self.assertIs(run.call_args.args[4], output)
                self.assertFalse(output.closed)

    @unittest.skipUnless(importlib.util.find_spec("imageio_ffmpeg"), "optional imageio-ffmpeg")
    def test_legacy_pipe_preserves_stream_selection_and_audio_defaults(self):
        cases = (
            ([], 2, False),
            (["--sub"], 1, False),
            (["--sub", "--quality", "2"], 2, False),
            (["--quality", "0", "--sub"], 0, False),
            (["--sub", "--no-audio"], 1, True),
            (["--quality", "1", "--no-audio"], 1, True),
        )
        with tempfile.TemporaryFile() as output, \
             patch.object(bridge.zte, "load_state", return_value={"oid": "default"}), \
             patch.object(bridge.sys, "stdout", Mock(buffer=output)):
            for argv, quality, no_audio in cases:
                with self.subTest(argv=argv), patch.object(bridge, "run_session", return_value=0) as run:
                    self.assertEqual(bridge.main(argv), 0)
                    run.assert_called_once()
                    _, _, selected, _, destination, options = run.call_args.args
                    self.assertEqual(selected, quality)
                    self.assertIs(options.no_audio, no_audio)
                    self.assertIs(destination, output)
                    self.assertEqual(options.seconds, 0)

    def test_timed_destinations_are_exclusive_and_cannot_replace_live_stdout(self):
        for args in (["--output", "sample.ts"], ["--discard"],
                     ["--seconds", "0", "--output", "sample.ts"],
                     ["--seconds", "1", "--discard", "--output", "sample.ts"]):
            with self.subTest(args=args), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as err:
                bridge.parse_args(args)
            self.assertEqual(err.exception.code, 2)

    @unittest.skipUnless(importlib.util.find_spec("imageio_ffmpeg"), "optional imageio-ffmpeg")
    def test_conflicting_output_never_changes_existing_data_or_starts_streaming(self):
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(bridge.zte, "load_state", return_value={"oid": "test"}), \
             patch.object(bridge.zte, "get_stream_token") as fetch, \
             patch.object(bridge.zte, "send_heartbeat") as heartbeat:
            existing = Path(tmp) / "private-existing.ts"
            existing.write_bytes(b"keep")
            for output in [existing, Path(tmp) / "private-missing" / "clip.ts"]:
                with self.subTest(output=output), redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(bridge.main(["--seconds", "1", "--output", str(output)]), 1)
                self.assertNotIn("private-", err.getvalue())
                self.assertNotIn("Traceback", err.getvalue())
            self.assertEqual(existing.read_bytes(), b"keep")
            fetch.assert_not_called()
            heartbeat.assert_not_called()

    @unittest.skipUnless(importlib.util.find_spec("imageio_ffmpeg"), "optional imageio-ffmpeg")
    def test_generated_transport_stream_reaches_file_or_discard_without_stdout(self):
        seen = []

        def generate(state, oid, quality, ffmpeg, out, stop, deadline, **kwargs):
            seen.append(out)
            cmd = [ffmpeg, "-progress", "pipe:2", "-nostats", "-loglevel", "error",
                   "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=10", "-frames:v", "12",
                   "-c:v", "mpeg2video", "-f", "mpegts", "pipe:1"]
            code, reason, ok = bridge.run_ffmpeg(cmd, out, stop, deadline)
            self.assertTrue(ok, reason)
            return code

        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(bridge.zte, "load_state", return_value={"oid": "test"}), \
             patch.object(bridge.zte, "send_heartbeat") as heartbeat, \
             patch.object(bridge, "stream", side_effect=generate), \
             redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()):
            output = Path(tmp) / "测试 片段.ts"
            for args in (["--discard"], ["--output", str(output)]):
                self.assertEqual(bridge.main(["--seconds", "10", *args]), 0)
                self.assertTrue(seen[-1].closed)
                self.assertTrue(heartbeat.call_args.kwargs.get("stop"))
            self.assertEqual(stdout.getvalue(), "")
            self.assertEqual(list(Path(tmp).iterdir()), [output])
            if os.name != "nt":
                self.assertEqual(output.stat().st_mode & 0o077, 0)
            data = output.read_bytes()
            self.assertGreater(len(data), 188)
            self.assertEqual(len(data) % 188, 0)
            self.assertTrue(all(byte == 0x47 for byte in data[::188]))
            from imageio_ffmpeg import get_ffmpeg_exe
            decoded = subprocess.check_output(
                [get_ffmpeg_exe(), "-loglevel", "error", "-i", str(output), "-pix_fmt", "gray",
                 "-f", "rawvideo", "pipe:1"], timeout=10)
            self.assertEqual(len(decoded), 12 * 160 * 90)

    @unittest.skipUnless(importlib.util.find_spec("imageio_ffmpeg"), "optional imageio-ffmpeg")
    def test_failed_file_sync_reports_failure_without_echoing_paths(self):
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(bridge.zte, "load_state", return_value={"oid": "test"}), \
             patch.object(bridge.zte, "send_heartbeat"), patch.object(bridge, "stream", return_value=0), \
             patch.object(bridge.os, "fsync", side_effect=OSError("private-path")) as sync, \
             redirect_stderr(io.StringIO()) as err:
            output = Path(tmp) / "private-clip.ts"
            self.assertEqual(bridge.main(["--seconds", "1", "--output", str(output)]), 1)
            sync.assert_called_once()
            self.assertNotIn("private-", err.getvalue())

    @unittest.skipUnless(importlib.util.find_spec("imageio_ffmpeg"), "optional imageio-ffmpeg")
    def test_self_test_with_less_than_one_packet_does_not_report_success(self):
        def short_output(state, oid, quality, ffmpeg, out, stop, deadline, **kwargs):
            os.write(out.fileno(), b"\x47")
            return 0

        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(bridge.zte, "load_state", return_value={"oid": "test"}), \
             patch.object(bridge.zte, "send_heartbeat"), patch.object(bridge, "stream", side_effect=short_output), \
             redirect_stderr(io.StringIO()):
            output = Path(tmp) / "partial.ts"
            self.assertEqual(bridge.main(["--seconds", "1", "--output", str(output)]), 1)
            self.assertEqual(output.read_bytes(), b"\x47")
