"""Lifecycle regression tests with fake cloud responses and real local processes."""

import io
import importlib.util
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import bridge
import stream_runtime as runtime


class ProcessTests(unittest.TestCase):
    def test_progress_tracks_advancing_video_not_bytes_or_identical_frames(self):
        tracker = runtime.VideoProgress()
        tracker.feed(b"total_size=200\nfra")
        self.assertIsNone(tracker.last_video)
        tracker.feed(b"me=  11\r\n")
        first = tracker.last_video
        self.assertIsNotNone(first)
        tracker.feed(b"frame=11\ntotal_size=900\n")
        self.assertEqual(tracker.last_video, first)
        self.assertEqual(tracker.bytes_written, 900)
        tracker.feed(b"frame=12\n")
        self.assertEqual(tracker.frames, 12)

    def test_stuck_process_is_reaped_even_if_audio_bytes_continue(self):
        cmd = [sys.executable, "-c", (
            "import sys, time\n"
            "for n in range(150):\n"
            " print('frame=1\\ntotal_size=' + str(n*188), file=sys.stderr, flush=True)\n"
            " time.sleep(0.03)\n"
        )]
        with tempfile.TemporaryFile() as out:
            code, reason, ok = runtime.run_ffmpeg(cmd, out, threading.Event(), None, stall_timeout=0.2)
        self.assertNotEqual(code, 0)
        self.assertEqual(reason, "video stalled")
        self.assertFalse(ok)

    @unittest.skipUnless(importlib.util.find_spec("imageio_ffmpeg"), "optional imageio-ffmpeg")
    def test_real_ffmpeg_transport_stream(self):
        from imageio_ffmpeg import get_ffmpeg_exe

        binary = get_ffmpeg_exe()
        cmd = [binary, "-progress", "pipe:2", "-nostats", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=10",
               "-frames:v", "30", "-c:v", "mpeg2video", "-f", "mpegts", "pipe:1"]
        with tempfile.TemporaryFile() as out:
            code, reason, has_output = runtime.run_ffmpeg(cmd, out, threading.Event(), time.monotonic() + 10)
            self.assertEqual(code, 0, reason)
            self.assertTrue(has_output)
            out.seek(0)
            ts = out.read()
        self.assertGreater(len(ts), 5000)
        self.assertTrue(all(v == 0x47 for v in ts[::188]))
        decoded = subprocess.run(
            [binary, "-loglevel", "error", "-i", "pipe:0", "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1"],
            input=ts, capture_output=True, timeout=10, check=True,
        )
        self.assertEqual(len(decoded.stdout), 160 * 90 * 30)

    def test_large_stderr_and_binary_stdout(self):
        cmd = [sys.executable, "-c", (
            "import sys; sys.stderr.buffer.write(b'sensitive'*250000 + b' timed out');"
            "sys.stdout.buffer.write(b'\\x00\\xffmpeg')"
        )]
        with tempfile.TemporaryFile() as out:
            result = runtime.run_ffmpeg(cmd, out, threading.Event(), time.monotonic() + 8)
            self.assertEqual(result, (0, "timed out", False))
            out.seek(0)
            self.assertEqual(out.read(), b"\x00\xffmpeg")

    def test_deadline_reaps_child(self):
        cmd = [sys.executable, "-c", "import time; time.sleep(60)"]
        start = time.monotonic()
        with tempfile.TemporaryFile() as out:
            code, reason, has_output = runtime.run_ffmpeg(cmd, out, threading.Event(), start + 0.15)
        self.assertEqual(reason, "deadline")
        self.assertFalse(has_output)
        self.assertNotEqual(code, 0)
        self.assertLess(time.monotonic() - start, 4.0)
        self.assertFalse(any(t.name == "ffmpeg-stderr" for t in threading.enumerate()))

    def test_force_kill_if_termination_ignored(self):
        proc = Mock()
        proc.poll.return_value = None
        proc.wait.side_effect = [subprocess.TimeoutExpired("ffmpeg", 2), -9]
        runtime.terminate_and_reap(proc)
        proc.terminate.assert_called_once()
        proc.kill.assert_called_once()
        self.assertEqual(proc.wait.call_count, 2)

    def test_parent_watcher_stops_when_cancelled(self):
        event = threading.Event()
        thread = runtime.watch_parent(event)
        event.set()
        thread.join(2)
        self.assertFalse(thread.is_alive())

    def test_local_listener_and_open_connections_are_closed(self):
        proxy = bridge.TlsRtspProxy("rtsp://localhost:8000/a")
        with socket.socket() as conn:
            self.assertTrue(proxy._track(conn))
            proxy.close()
            proxy.close()
            self.assertFalse(proxy._listener.is_alive())
            self.assertEqual(conn.fileno(), -1)
            self.assertFalse(proxy._connections)
            with socket.socket() as late:
                self.assertFalse(proxy._track(late))
                self.assertEqual(late.fileno(), -1)


class SessionTests(unittest.TestCase):
    def test_backoff_is_bounded(self):
        self.assertEqual([runtime.retry_delay(n, setup=True) for n in range(1, 6)],
                         [5, 10, 20, 30, 30])
        self.assertEqual(runtime.retry_delay(1, setup=False), 1)
        self.assertEqual(runtime.retry_delay(100000, setup=False), 30)

    @patch.object(bridge.zte, "get_stream_token", side_effect=ValueError("sensitive"))
    def test_setup_failure_does_not_leak_or_overrun_retry_window(self, get):
        start = time.monotonic()
        with redirect_stderr(io.StringIO()) as log:
            rc = bridge.stream({}, "oid", 2, "", None, threading.Event(), start + 0.15)
        self.assertEqual(rc, 1)
        self.assertLess(time.monotonic() - start, 2)
        self.assertNotIn("sensitive", log.getvalue())
        self.assertEqual(get.call_count, 1)
        self.assertLessEqual(get.call_args.kwargs["timeout"], (start + 0.15) - start)

    @patch.object(bridge.zte, "get_stream_token", side_effect=ValueError("sensitive"))
    def test_deadline_at_retry_time_never_starts_a_second_request(self, get):
        for budget in (0.0001, 4.999, 5.0):
            with self.subTest(budget=budget):
                stop = threading.Event()
                get.reset_mock()
                with patch.object(bridge.time, "monotonic", return_value=100.0), \
                     patch.object(stop, "wait", side_effect=AssertionError("unreachable retry")), \
                     redirect_stderr(io.StringIO()) as log:
                    rc = bridge.stream({}, "oid", 2, "", None, stop, 100.0 + budget)
                self.assertEqual(rc, 1)
                get.assert_called_once()
                self.assertNotIn("sensitive", log.getvalue())

    @patch.object(bridge, "run_ffmpeg", side_effect=[(1, "stream error", False), FileNotFoundError()])
    @patch.object(bridge, "TlsRtspProxy")
    @patch.object(bridge.zte, "get_stream_token", return_value={"reqserver": "test"})
    def test_session_retries_and_closes_proxy_even_on_spawn_error(self, get, proxy, run):
        stop = Mock()
        stop.is_set.return_value = False
        with redirect_stderr(io.StringIO()):
            rc = bridge.stream({}, "oid", 2, "ffmpeg", None, stop, None)
        self.assertEqual(rc, 1)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(get.call_count, 2)
        self.assertEqual(proxy.return_value.close.call_count, 2)
        stop.wait.assert_called_once_with(1.0)

    @patch.object(bridge, "TlsRtspProxy")
    @patch.object(bridge.zte, "get_stream_token", return_value={"reqserver": "test"})
    def test_timed_run_requires_progress(self, get, proxy):
        for evidence in (False, True):
            stop = threading.Event()
            def end_session(cmd, *args):
                self.assertIn("-progress", cmd)
                stop.set()
                return -1, "deadline", evidence
            with patch.object(bridge, "run_ffmpeg", side_effect=end_session), redirect_stderr(io.StringIO()):
                rc = bridge.stream({}, "oid", 2, "ffmpeg", None, stop, time.monotonic() + 10)
            self.assertEqual(rc, 0 if evidence else 1)

    @patch.object(bridge, "TlsRtspProxy")
    @patch.object(bridge.zte, "get_stream_token", return_value={"reqserver": "test"})
    def test_early_video_then_failure_is_not_a_successful_timed_run(self, get, proxy):
        with patch.object(bridge, "run_ffmpeg", return_value=(1, "stream error", True)), \
             redirect_stderr(io.StringIO()):
            rc = bridge.stream({}, "oid", 2, "ffmpeg", None, threading.Event(), time.monotonic() + 0.5)
        self.assertEqual(rc, 1)

    @patch.object(bridge, "TlsRtspProxy")
    @patch.object(bridge.zte, "get_stream_token", return_value={"reqserver": "test"})
    def test_reaping_an_early_exit_after_deadline_does_not_count_as_success(self, get, proxy):
        clock = Mock(return_value=10.0)
        def exit_while_reaping(*args):
            clock.return_value = 13.0
            return 1, "stream error", True
        with patch.object(bridge.time, "monotonic", clock), \
             patch.object(bridge, "run_ffmpeg", side_effect=exit_while_reaping), \
             redirect_stderr(io.StringIO()):
            self.assertEqual(bridge.stream({}, "oid", 2, "ffmpeg", None, threading.Event(), 12.0), 1)

    @patch.object(bridge, "TlsRtspProxy")
    def test_cancel_while_obtaining_url(self, proxy):
        event = threading.Event()

        def fetch(*args, **kwargs):
            event.set()
            return {"reqserver": "test"}

        with patch.object(bridge.zte, "get_stream_token", side_effect=fetch):
            self.assertEqual(bridge.stream({}, "oid", 2, "", None, event, None), 0)
        proxy.assert_not_called()

    def test_in_flight_heartbeat_finishes_before_stop(self):
        calls = []
        sent, release, stop = threading.Event(), threading.Event(), threading.Event()

        def notify(*args, **kwargs):
            if not kwargs.get("stop"):
                sent.set()
                release.wait(2)
            calls.append(kwargs)

        with patch.object(bridge.zte, "send_heartbeat", side_effect=notify):
            worker = bridge.start_heartbeat_loop({}, "oid", stop, 0.01)
            self.assertTrue(sent.wait(1))
            stop.set()
            release.set()
            worker.join(timeout=2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0]["first"])
        self.assertTrue(calls[1]["stop"])

    def test_reject_invalid_deadlines(self):
        for value in ("-1", "nan", "inf"):
            with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                bridge.parse_args(["--seconds", value])
