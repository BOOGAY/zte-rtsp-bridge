"""Lifecycle regression tests with fake cloud responses and real local processes."""

import io
import importlib.util
import os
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
    def test_pipe_checks_do_not_add_bytes_and_wait_for_the_last_reader(self):
        read_fd, write_fd = os.pipe()
        with os.fdopen(write_fd, "wb", buffering=0) as output:
            with os.fdopen(read_fd, "rb", buffering=0) as consumer:
                with os.fdopen(os.dup(read_fd), "rb"):
                    self.assertFalse(runtime.output_closed(output))
                self.assertFalse(runtime.output_closed(output))
                output.write(b"mpegts")
                self.assertEqual(consumer.read(6), b"mpegts")
            self.assertTrue(runtime.output_closed(output))

    def test_consumer_disconnect_interrupts_retry_while_launcher_is_alive(self):
        read_fd, write_fd = os.pipe()
        stop = threading.Event()
        with os.fdopen(write_fd, "wb") as output:
            with os.fdopen(read_fd, "rb"):
                watcher = runtime.watch_parent(stop, output=output)
                self.assertFalse(stop.is_set())
            try:
                self.assertTrue(stop.wait(3))
            finally:
                stop.set()
                watcher.join(2)
            self.assertFalse(watcher.is_alive())

    @unittest.skipUnless(os.name == "nt", "Windows process handles")
    def test_inaccessible_launcher_does_not_disable_pipe_checks(self):
        read_fd, write_fd = os.pipe()
        stop = threading.Event()
        error = PermissionError()
        error.winerror = 5
        with os.fdopen(write_fd, "wb") as output, patch("_winapi.OpenProcess", side_effect=error):
            with os.fdopen(read_fd, "rb"):
                watcher = runtime.watch_parent(stop, output=output)
            try:
                self.assertTrue(stop.wait(3))
            finally:
                stop.set()
                watcher.join(2)
        self.assertFalse(watcher.is_alive())

    @unittest.skipUnless(importlib.util.find_spec("imageio_ffmpeg"), "optional imageio-ffmpeg")
    def test_real_consumer_disappears_without_signalling_the_launcher(self):
        from imageio_ffmpeg import get_ffmpeg_exe

        cmd = [get_ffmpeg_exe(), "-loglevel", "error", "-progress", "pipe:2",
               "-nostats", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=10",
               "-frames:v", "100", "-c:v", "mpeg2video", "-f", "mpegts", "pipe:1"]
        read_fd, write_fd = os.pipe()
        first = []
        def receive():
            with os.fdopen(read_fd, "rb", buffering=0) as reader:
                first.append(reader.read(188))
        consumer = threading.Thread(target=receive, daemon=True)
        consumer.start()
        with os.fdopen(write_fd, "wb") as output:
            code, reason, ok = runtime.run_ffmpeg(cmd, output, threading.Event(), time.monotonic() + 10)
        consumer.join(timeout=2)
        self.assertFalse(consumer.is_alive())
        self.assertTrue(first and first[0].startswith(b"\x47"), "expected a real MPEG-TS sync byte before disconnect")
        self.assertNotEqual(code, 0)
        self.assertEqual(reason, "output closed")
        self.assertFalse(ok)

    def test_output_error_survives_a_large_diagnostic_tail_but_input_errors_are_retryable(self):
        for line, expected in (
            ("[out#0/mpegts @ 0x123] Error writing trailer: Broken pipe", "output closed"),
            ("av_interleaved_write_frame(): No space left on device", "output full"),
            ("[out#0/mpegts @ 0x123] Error closing file pipe:1: Disk quota exceeded", "output full"),
            ("Error submitting a packet to the muxer: Input/output error", "output error"),
            ("Error writing trailer of pipe:1: Input/output error", "output error"),
            ("[in#0/rtsp @ 0x123] Error during demuxing: Input/output error", "stream error"),
            ("[in#0/rtsp @ 0x123] Error during demuxing: Broken pipe", "stream error"),
        ):
            with self.subTest(line=line), tempfile.TemporaryFile() as output:
                script = ("import sys; print(" + repr(line) + ",file=sys.stderr);"
                          "print('private'*800,file=sys.stderr); sys.exit(1)")
                result = runtime.run_ffmpeg([sys.executable, "-c", script], output, threading.Event(), None)
                self.assertEqual(result, (1, expected, False))

    def test_terminal_output_error_interrupts_a_process_still_reporting_frames(self):
        script = """
import sys, time
print("Error writing trailer: No space left on device", file=sys.stderr, flush=True)
for i in range(60):
    print("frame=" + str(i + 1), file=sys.stderr, flush=True)
    time.sleep(.05)
sys.stdout.buffer.write(b"continued")
"""
        with tempfile.TemporaryFile() as output:
            code, reason, ok = runtime.run_ffmpeg([sys.executable, "-c", script], output, threading.Event(), None)
            self.assertEqual(reason, "output full")
            self.assertFalse(ok)
            self.assertNotEqual(code, 0)
            output.seek(0)
            self.assertEqual(output.read(), b"")

    def test_unterminated_final_diagnostic_is_handled_without_inventing_progress(self):
        for line, reason in (
            ("av_interleaved_write_frame(): No space left on device", "output full"),
            ("Error writing trailer: Input/output error", "output error"),
            ("[in#0] Error during demuxing: Input/output error", "stream error"),
            ("frame=3", "stream error"),
        ):
            with self.subTest(line=line), tempfile.TemporaryFile() as output:
                script = "import sys; sys.stderr.write('total_size=188\\n' + " + repr(line) + "); sys.exit(1)"
                result = runtime.run_ffmpeg([sys.executable, "-c", script], output, threading.Event(), None)
                self.assertEqual(result, (1, reason, False))

    def test_preserves_the_initial_write_failure_during_shutdown(self):
        tracker = runtime.VideoProgress()
        tracker.feed(b"av_interleaved_write_frame(): No space left on device\nError closing file pipe:1: Broken pipe\n")
        self.assertEqual(tracker.output_error, "output full")

    def test_long_partial_lines_cannot_turn_a_suffix_into_progress(self):
        tracker = runtime.VideoProgress()
        tracker.feed(b"ignored" * 90 + b"frame=42".ljust(512))
        tracker.feed(b"\ntotal_size=188\n")
        self.assertEqual(tracker.frames, 0)
        self.assertEqual(tracker.bytes_written, 188)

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

    def test_progress_only_reported_during_termination_cannot_pass_a_deadline(self):
        terminated = threading.Event()
        proc = Mock()
        proc.__enter__ = Mock(return_value=proc)
        proc.__exit__ = Mock(return_value=False)
        proc.returncode = -1
        proc.poll.return_value = None
        proc.terminate.side_effect = terminated.set

        def drain_on_exit(size):
            if not terminated.wait(2):
                return b""
            proc.stderr.read1.side_effect = None
            proc.stderr.read1.return_value = b""
            return b"frame=1\ntotal_size=188\n"

        proc.stderr.read1.side_effect = drain_on_exit
        with patch.object(runtime.time, "monotonic", return_value=10) as clock:
            def spawn(*args, **kwargs):
                clock.return_value = 12
                return proc
            with patch.object(runtime.subprocess, "Popen", side_effect=spawn):
                result = runtime.run_ffmpeg([], None, threading.Event(), 11)
        proc.terminate.assert_called_once()
        self.assertTrue(terminated.is_set())
        self.assertGreaterEqual(proc.stderr.read1.call_count, 2)
        self.assertEqual(result, (-1, "deadline", False))

    def test_video_duration_excludes_setup_and_progress_after_deadline(self):
        tracker = runtime.VideoProgress(deadline=40.0)
        with patch.object(runtime.time, "monotonic") as clock:
            clock.return_value = 19
            tracker.feed(b"frame=0\ntotal_size=188\n")
            clock.return_value = 20
            tracker.feed(b"frame=1\n")
            clock.return_value = 39.99
            tracker.feed(b"frame=2\ntotal_size=376\n")
            self.assertFalse(tracker.has_video(40, 20))
            clock.return_value = 40
            tracker.feed(b"frame=3\n")
            self.assertTrue(tracker.has_video(40, 20))
            clock.return_value = 41
            tracker.feed(b"frame=4\ntotal_size=0\n")
            self.assertTrue(tracker.has_video(40, 20))
            self.assertEqual(tracker.frames, 3)
            self.assertFalse(tracker.has_video(44, 20))

    def test_a_late_first_frame_can_be_followed_by_a_separate_output_report(self):
        clock = Mock(return_value=0)
        tracker = runtime.VideoProgress()
        proc = Mock()
        proc.__enter__ = Mock(return_value=proc)
        proc.__exit__ = Mock(return_value=False)
        proc.stderr.read1.return_value = b""
        proc.returncode = 0
        proc.poll.return_value = 0
        reports = iter([(1,b"total_size=188\n"),(25,b"frame=1\n"),(25.1,b"total_size=376\n")])
        def advance(*,timeout=None):
            if timeout is None:
                return 0
            report = next(reports,None)
            if not report:
                return 0
            clock.return_value, data = report
            tracker.feed(data)
            raise runtime.subprocess.TimeoutExpired([],timeout)
        proc.wait.side_effect = advance
        with patch.object(runtime.time,"monotonic",clock), \
             patch.object(runtime,"VideoProgress",return_value=tracker), \
             patch.object(runtime.subprocess,"Popen",return_value=proc):
            code, reason, ok = runtime.run_ffmpeg([],None,threading.Event(),None)
        self.assertNotEqual(reason,"video stalled")
        self.assertTrue(ok)

    def test_stall_window_starts_at_the_first_frame_not_a_header_or_audio_packet(self):
        tracker = runtime.VideoProgress()
        with patch.object(runtime.time, "monotonic") as clock:
            clock.return_value = 1
            tracker.feed(b"frame=0\ntotal_size=188\n")
            self.assertEqual(tracker.stall_deadline(0,30,20),30)
            clock.return_value = 25
            tracker.feed(b"frame=1\n")
            self.assertEqual(tracker.stall_deadline(0,30,20),45)
            clock.return_value = 26
            tracker.feed(b"total_size=376\nframe=2\n")
            self.assertEqual(tracker.stall_deadline(0,30,20),46)

    def test_video_stall_timer_still_runs_before_first_output(self):
        tracker = runtime.VideoProgress()
        with patch.object(runtime.time, "monotonic", return_value=1):
            tracker.feed(b"frame=1\ntotal_size=0\n")
        self.assertEqual(tracker.stall_deadline(0,30,20),21)

    def test_unknown_output_size_never_confirms_output_or_force_restarts_live_video(self):
        tracker = runtime.VideoProgress()
        with patch.object(runtime.time, "monotonic") as clock:
            clock.return_value = 1
            tracker.feed(b"frame=1\ntotal_size=N/A\n")
            clock.return_value = 40
            tracker.feed(b"frame=800\ntotal_size=N/A\n")
        self.assertEqual(tracker.stall_deadline(0,30,20),60)
        self.assertFalse(tracker.has_video(40,0))

    def test_frames_alone_do_not_refresh_a_stale_output_count(self):
        tracker = runtime.VideoProgress(deadline=40.0)
        with patch.object(runtime.time, "monotonic") as clock:
            clock.return_value = 10
            tracker.feed(b"frame=1\ntotal_size=188\n")
            clock.return_value = 12
            tracker.feed(b"frame=2\ntotal_size=188\n")
            self.assertTrue(tracker.has_video(12, 0))
            clock.return_value = 39
            tracker.feed(b"frame=30\ntotal_size=188\n")
            self.assertFalse(tracker.has_video(40, 0))
            self.assertFalse(tracker.has_video(40, 20))
            tracker.feed(b"total_size=376\n")
            self.assertTrue(tracker.has_video(40, 20))

    def test_stuck_process_is_reaped_even_if_frames_continue(self):
        cmd = [sys.executable, "-c", (
            "import sys, time\n"
            "for n in range(60):\n"
            " print('frame=' + str(n+1) + '\\ntotal_size=188', file=sys.stderr, flush=True)\n"
            " time.sleep(0.03)\n"
        )]
        with tempfile.TemporaryFile() as out:
            code, reason, ok = runtime.run_ffmpeg(cmd, out, threading.Event(), None, stall_timeout=0.2)
        self.assertNotEqual(code, 0)
        self.assertEqual(reason, "video stalled")
        self.assertFalse(ok)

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
    def test_missing_and_broken_diagnostics_do_not_write_into_the_media_stream(self):
        output = io.StringIO()
        with patch.object(bridge.sys, "stdout", output):
            with patch.object(bridge.sys, "stderr", None):
                bridge.log("private diagnostic")
            self.assertEqual(output.getvalue(), "")
            sink = io.StringIO()
            sink.close()
            with redirect_stderr(sink):
                bridge.log("closed")
            with redirect_stderr(io.StringIO()) as log:
                bridge.log("next diagnostic")
            self.assertIn("next diagnostic", log.getvalue())
        self.assertEqual(output.getvalue(), "")

    def test_unread_diagnostics_pipe_cannot_block_shutdown(self):
        script = """
import os, sys
import bridge
before = os.get_blocking(2)
bridge.log('first diagnostic')
for _ in range(8192):
    bridge.log('x' * 256)
assert os.get_blocking(2) == before
"""
        with subprocess.Popen([sys.executable, "-B", "-c", script], cwd=Path(bridge.__file__).parent,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                code = proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                self.fail("unread stderr kept the process alive")
            output, diagnostics = proc.communicate()
            self.assertEqual(code, 0, diagnostics[:250])
            self.assertIn(b"first diagnostic", diagnostics)
            self.assertEqual(output, b"")

    def test_merged_stderr_never_adds_text_to_a_binary_pipe(self):
        code = "import bridge,sys; bridge.log('not media'); sys.stdout.buffer.write(b'\\x47\\xff')"
        data = subprocess.check_output([sys.executable, "-B", "-c", code], cwd=Path(bridge.__file__).parent,
                                       stderr=subprocess.STDOUT, timeout=5)
        self.assertEqual(data, b"\x47\xff")

    @unittest.skipUnless(importlib.util.find_spec("imageio_ffmpeg"), "optional imageio-ffmpeg")
    def test_merged_pipe_still_reports_diagnostics_when_discarding_media(self):
        script = """
import bridge
bridge.zte.load_state = lambda path: {}
assert bridge.main(['--seconds', '1', '--discard']) == 1
bridge.log('after session')
"""
        diagnostics = subprocess.check_output([sys.executable, "-B", "-c", script], cwd=Path(bridge.__file__).parent,
                                              stderr=subprocess.STDOUT, timeout=5)
        self.assertIn(b"--oid", diagnostics)
        self.assertNotIn(b"after session", diagnostics)

    @unittest.skipIf(os.name == "nt", "Unix socket descriptor")
    def test_unread_socket_stderr_does_not_block_exit(self):
        code = "import bridge\nfor _ in range(8192): bridge.log('x' * 256)"
        reader, writer = socket.socketpair()
        with reader, writer:
            result = subprocess.run([sys.executable, "-B", "-c", code], cwd=Path(bridge.__file__).parent,
                                    stdout=subprocess.PIPE, stderr=writer, timeout=5, check=True)
            self.assertEqual(result.stdout, b"")
            reader.settimeout(1)
            self.assertTrue(reader.recv(256))

    def test_diagnostics_respect_a_nonblocking_pipe_and_survive_a_closed_reader(self):
        reader, writer = os.pipe()
        with os.fdopen(writer, "w", encoding="utf-8") as output, redirect_stderr(output):
            os.set_blocking(writer, False)
            with os.fdopen(reader, "rb", buffering=0) as consumer:
                os.set_blocking(reader, False)
                bridge.log("恢复正常")
                self.assertIn("恢复正常".encode(), consumer.read(256) or b"")
            bridge.log("consumer closed")
            self.assertFalse(os.get_blocking(writer))

    @patch.object(bridge.zte, "get_stream_token", return_value={"reqserver": "test"})
    def test_cancellation_during_proxy_setup_does_not_spawn_a_child(self, fetch):
        for mode in ("stop", "reader", "deadline"):
            with self.subTest(mode=mode):
                stop = threading.Event()
                proxy = Mock(local_url="rtsp://127.0.0.1/test")
                read_fd, write_fd = os.pipe()
                now = time.monotonic()
                with os.fdopen(read_fd, "rb") as consumer, os.fdopen(write_fd, "wb") as output, \
                     patch.object(bridge.time, "monotonic", return_value=now) as clock:
                    def setup(*args):
                        if mode == "stop":
                            stop.set()
                        if mode == "reader":
                            consumer.close()
                        if mode == "deadline":
                            clock.return_value = now + 30
                        return proxy
                    with patch.object(bridge, "TlsRtspProxy", side_effect=setup), \
                         patch.object(runtime.subprocess, "Popen", side_effect=OSError("unexpected launch")) as spawn, \
                         redirect_stderr(io.StringIO()):
                        code = bridge.stream({}, "oid", 1, "", output, stop, now + 20 if mode == "deadline" else None)
                    proxy.close.assert_called_once()
                    spawn.assert_not_called()
                    self.assertEqual(code, int(mode == "deadline"))

    @patch.object(bridge, "TlsRtspProxy")
    def test_disconnected_consumer_cancels_between_fetch_and_proxy(self, proxy):
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb") as consumer, os.fdopen(write_fd, "wb") as output:
            def fetch(*args, **kwargs):
                consumer.close()
                return {"reqserver": "test"}
            with patch.object(bridge.zte, "get_stream_token", side_effect=fetch), \
                 redirect_stderr(io.StringIO()):
                rc = bridge.stream({}, "oid", 2, "", output, threading.Event(), time.monotonic() + 8)
            self.assertEqual(rc, 1)
            proxy.assert_not_called()

    @unittest.skipUnless(importlib.util.find_spec("imageio_ffmpeg"), "optional imageio-ffmpeg")
    def test_timed_main_stops_during_reconnect_wait_when_consumer_disappears(self):
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb") as consumer, os.fdopen(write_fd, "wb") as output:
            def unavailable(*args, **kwargs):
                consumer.close()
                raise TimeoutError()
            with patch.object(bridge.zte, "load_state", return_value={"oid": "test"}), \
                 patch.object(bridge.zte, "get_stream_token", side_effect=unavailable) as fetch, \
                 patch.object(bridge.zte, "send_heartbeat") as heartbeat, \
                 patch.object(bridge.sys, "stdout", Mock(buffer=output)), redirect_stderr(io.StringIO()):
                start = time.monotonic()
                rc = bridge.main(["--seconds", "8"])
                self.assertLess(time.monotonic() - start, 4)
            self.assertEqual(rc, 1)
            fetch.assert_called_once()
            self.assertTrue(heartbeat.call_args.kwargs.get("stop"))

    @patch.object(bridge, "TlsRtspProxy")
    @patch.object(bridge.zte, "get_stream_token", return_value={"reqserver": "test"})
    def test_terminal_output_errors_do_not_request_another_stream(self, get, proxy):
        for reason, duration, expected in (("output closed", None, 0), ("output closed", 15, 1),
                                            ("output full", None, 1), ("output error", None, 1)):
            with self.subTest(reason=reason, duration=duration):
                get.reset_mock()
                proxy.return_value.close.reset_mock()
                stop = threading.Event()
                deadline = time.monotonic() + duration if duration else None
                with patch.object(bridge, "run_ffmpeg", return_value=(1, reason, False)), \
                     patch.object(stop, "wait", side_effect=AssertionError("unexpected reconnect")), \
                     redirect_stderr(io.StringIO()):
                    rc = bridge.stream({}, "oid", 2, "", None, stop, deadline)
                self.assertEqual(rc, expected)
                get.assert_called_once()
                proxy.return_value.close.assert_called_once()

    @patch.object(bridge, "TlsRtspProxy")
    @patch.object(bridge.zte, "get_stream_token", return_value={"reqserver": "test"})
    def test_slow_startup_failures_increase_backoff_until_video_works(self, get, proxy):
        stop = threading.Event()
        now = 10.0
        delays = []
        def fail_or_stream(*args, retry_reset_seconds=0):
            nonlocal now
            now += 31
            # Each attempt takes 31s, but only the last sustains video for 20s.
            duration = [0, 0.5, 19.9, 20][len(delays)]
            return 1, "stream error", duration >= retry_reset_seconds
        def wait(seconds):
            delays.append(seconds)
            if len(delays) == 4:
                stop.set()
        with patch.object(bridge, "run_ffmpeg", side_effect=fail_or_stream), \
             patch.object(bridge.time, "monotonic", side_effect=lambda: now), \
             patch.object(stop, "wait", side_effect=wait), redirect_stderr(io.StringIO()):
            for deadline, rc in ((None, 0), (1000.0, 1)):
                with self.subTest(deadline=deadline):
                    stop.clear()
                    delays.clear()
                    self.assertEqual(bridge.stream({}, "oid", 2, "", None, stop, deadline), rc)
                    self.assertEqual(delays, [1, 2, 4, 1])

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
            def end_session(cmd, *args, **kwargs):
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
        def exit_while_reaping(*args, **kwargs):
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

    def test_blocked_url_lookup_cannot_keep_a_cancelled_or_timed_session_alive(self):
        for timed in (False, True):
            with self.subTest(timed=timed):
                entered, release, finished = threading.Event(), threading.Event(), threading.Event()
                stop = threading.Event()
                results = []
                def blocked(*args, **kwargs):
                    entered.set()
                    release.wait(5)
                    finished.set()
                    return {"reqserver": "test"}
                def run():
                    deadline = time.monotonic() + 0.35 if timed else None
                    results.append(bridge.stream({}, "oid", 2, "", None, stop, deadline))
                with patch.object(bridge.zte, "get_stream_token", side_effect=blocked) as fetch, \
                     patch.object(bridge, "TlsRtspProxy") as proxy, redirect_stderr(io.StringIO()):
                    worker = threading.Thread(target=run, daemon=True)
                    worker.start()
                    try:
                        self.assertTrue(entered.wait(2))
                        if not timed:
                            stop.set()
                        worker.join(timeout=1.5)
                        self.assertFalse(worker.is_alive())
                        self.assertEqual(results, [1 if timed else 0])
                        self.assertFalse(finished.is_set())
                        fetch.assert_called_once()
                    finally:
                        release.set()
                        self.assertTrue(finished.wait(2))
                        worker.join(timeout=2)
                    proxy.assert_not_called()

    def test_live_lookup_allows_separate_connect_and_read_budgets_but_rejects_a_late_result(self):
        for duration in (16, 31):
            with self.subTest(duration=duration):
                clock = Mock(return_value=10.0)
                def fetch(*args, **kwargs):
                    clock.return_value += duration
                    return {"reqserver": "test"}
                with patch.object(bridge.time, "monotonic", clock), \
                     patch.object(bridge.zte, "get_stream_token", side_effect=fetch) as get:
                    if duration == 16:
                        result = bridge._request_stream({}, "oid", 1, threading.Event(), None)
                        self.assertEqual(result, {"reqserver": "test"})
                    else:
                        with self.assertRaises(TimeoutError):
                            bridge._request_stream({}, "oid", 1, threading.Event(), None)
                self.assertEqual(get.call_args.kwargs["timeout"],15)

    def test_url_lookup_workers_are_bounded_and_slots_recover(self):
        slots = threading.BoundedSemaphore(2)
        release, stop = threading.Event(), threading.Event()
        workers = []
        entered = threading.Event()
        def blocked(*args, **kwargs):
            workers.append(threading.current_thread())
            entered.set()
            release.wait(5)
            return {"reqserver": "test"}
        with patch.object(bridge, "_request_slots", slots), \
             patch.object(bridge.zte, "get_stream_token", side_effect=blocked) as fetch:
            try:
                for _ in range(2):
                    entered.clear()
                    self.assertIsNone(bridge._request_stream({}, "oid", 1, stop, time.monotonic() + 0.3))
                    self.assertTrue(entered.is_set())
                for _ in range(10):
                    with self.assertRaises(TimeoutError):
                        bridge._request_stream({}, "oid", 1, stop, None)
                self.assertEqual(fetch.call_count, 2)
            finally:
                release.set()
                for worker in list(workers):
                    worker.join(2)
                    self.assertFalse(worker.is_alive())
            with patch.object(threading.Thread, "start", side_effect=RuntimeError):
                for _ in range(3):
                    with self.assertRaises(RuntimeError):
                        bridge._request_stream({}, "oid", 1, stop, None)
            self.assertEqual(bridge._request_stream({}, "oid", 1, stop, None), {"reqserver": "test"})
            self.assertEqual(fetch.call_count, 3)

    def test_cancelled_before_heartbeat_does_not_send_a_lone_stop(self):
        stop = threading.Event()
        stop.set()
        with patch.object(bridge.zte, "send_heartbeat") as notify:
            worker = bridge.start_heartbeat_loop({}, "oid", stop)
            worker.join(timeout=2)
            self.assertFalse(worker.is_alive())
            notify.assert_not_called()

    def test_interrupt_or_failure_while_starting_heartbeat_stops_monitor(self):
        for failure, expected in [(KeyboardInterrupt(), 130), (RuntimeError("private-value"), 1)]:
            with self.subTest(expected=expected), \
                 patch.object(bridge, "watch_parent") as monitor, \
                 patch.object(bridge, "start_heartbeat_loop", side_effect=failure), \
                 patch.object(bridge, "stream") as stream, redirect_stderr(io.StringIO()) as log:
                try:
                    rc = bridge.run_session({}, "oid", 2, "", None, bridge.parse_args([]))
                except (KeyboardInterrupt, RuntimeError):
                    self.fail("startup exception escaped the session boundary")
                self.assertEqual(rc, expected)
                self.assertTrue(monitor.call_args.args[0].is_set())
                monitor.return_value.join.assert_called_once()
                stream.assert_not_called()
                self.assertNotIn("private-value", log.getvalue())

    def test_parent_already_gone_skips_startup_and_reaps_monitor(self):
        monitor = Mock()
        def cancelled(stop, *args, **kwargs):
            stop.set()
            return monitor
        with patch.object(bridge, "watch_parent", side_effect=cancelled), \
             patch.object(bridge, "start_heartbeat_loop") as heartbeat, \
             patch.object(bridge, "stream") as stream, redirect_stderr(io.StringIO()):
            self.assertEqual(bridge.run_session({}, "oid", 2, "", None, bridge.parse_args([])), 0)
            heartbeat.assert_not_called()
            stream.assert_not_called()
            monitor.join.assert_called_once()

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
            try:
                self.assertTrue(sent.wait(1))
            finally:
                stop.set()
                release.set()
                worker.join(timeout=2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0]["first"])
        self.assertTrue(calls[1]["stop"])

    def test_session_does_not_queue_a_late_stop_after_heartbeat_join_timeout(self):
        sent, release = threading.Event(), threading.Event()
        threads, calls = [], []

        def blocked(*args, **kwargs):
            calls.append(kwargs)
            threads.append(threading.current_thread())
            sent.set()
            release.wait(3)

        def end(*args, **kwargs):
            self.assertTrue(sent.wait(1))
            return 0

        with patch.object(bridge.zte, "send_heartbeat", side_effect=blocked), \
             patch.object(bridge, "watch_parent", return_value=None), \
             patch.object(bridge, "stream", side_effect=end), \
             patch.object(bridge, "HEARTBEAT_JOIN_TIMEOUT", 0.03, create=True), \
             redirect_stderr(io.StringIO()) as log:
            try:
                self.assertEqual(bridge.run_session({}, "oid", 2, "", None, bridge.parse_args([])), 0)
            finally:
                release.set()
                for worker in list(threads):
                    worker.join(2)
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0]["first"])
        self.assertIn("心跳", log.getvalue())
        self.assertIn("超时", log.getvalue())

    def test_heartbeat_does_not_begin_a_stop_with_a_nearly_spent_join_budget(self):
        sent = threading.Event()
        calls = []
        stop = None

        def notify(*args, **kwargs):
            calls.append(kwargs)
            sent.set()
            stop.wait(2)

        def monitor(event, *args, **kwargs):
            nonlocal stop
            stop = event

        def end(*args, **kwargs):
            self.assertTrue(sent.wait(1))
            return 0

        with patch.object(bridge.zte, "send_heartbeat", side_effect=notify), \
             patch.object(bridge, "watch_parent", side_effect=monitor), \
             patch.object(bridge, "stream", side_effect=end), \
             patch.object(bridge, "HEARTBEAT_JOIN_TIMEOUT", 0.08), \
             redirect_stderr(io.StringIO()):
            self.assertEqual(bridge.run_session({}, "oid", 2, "", None, bridge.parse_args([])), 0)
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0]["first"])

    def test_background_stop_does_not_post_again_after_a_redirect(self):
        requests = bridge.zte.requests
        state = {"uid": "fake", "clientid": "fake", "access_token": "fake", "host": "https://camera.invalid"}
        for status in (307, 308):
            with self.subTest(status=status), requests.Session() as session:
                session.trust_env = False
                urls = []

                def respond(request, **kwargs):
                    urls.append(request.url)
                    response = requests.Response()
                    response.request = request
                    response.url = request.url
                    response.status_code = status if len(urls) == 1 else 200
                    response.headers["Location"] = "/late"
                    response._content = b'{"status":"ok"}'
                    response._content_consumed = True
                    return response

                with patch.object(session.get_adapter("https://"), "send", side_effect=respond):
                    result = bridge.zte.send_heartbeat(state, "fake", stop=True, session=session, headers_only=True)
                self.assertEqual(len(urls), 1)
                self.assertFalse(result)

    def test_heartbeat_loop_releases_the_response_without_waiting_for_json(self):
        stop = threading.Event()
        response = Mock(status_code=200)
        response.json.side_effect = AssertionError("heartbeat loop must not read the response body")

        def post(*args, **kwargs):
            stop.set()
            return response

        state = {"uid": "fake", "clientid": "fake", "access_token": "fake"}
        with patch.object(bridge.zte.requests, "post", side_effect=post) as send:
            worker = bridge.start_heartbeat_loop(state, "synthetic", stop)
            worker.join(timeout=2)

        self.assertFalse(worker.is_alive())
        self.assertEqual(send.call_count, 2)
        self.assertTrue(all(call.kwargs.get("stream") for call in send.call_args_list))
        self.assertEqual(response.close.call_count, 2)
        response.json.assert_not_called()

    def test_reject_invalid_deadlines(self):
        for value in ("-1", "nan", "inf"):
            with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                bridge.parse_args(["--seconds", value])
