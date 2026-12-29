"""Interruptible waits and bounded subprocess supervision, independent of the camera API."""

from __future__ import annotations

import os
import re
import socket
import stat
import subprocess
import threading
import time
from typing import BinaryIO


def watch_parent(stop: threading.Event, parent: int | None = None, *,
                 output: BinaryIO | None = None, monitor_parent: bool = True) -> threading.Thread:
    """Stop even during reconnect waits if the launcher or its pipe reader is gone."""
    if parent is None:
        parent = os.getppid()

    def watch_pipe() -> None:
        while output is not None and not stop.wait(0.5):
            if output_closed(output):
                stop.set()
                return

    def watch() -> None:
        if not monitor_parent:
            watch_pipe()
            return
        if os.name == "nt":
            # On Windows getppid() does not change when the parent exits.
            import _winapi

            try:
                handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, parent)
            except ProcessLookupError:
                stop.set()
                return
            except OSError as exc:
                # ERROR_INVALID_PARAMETER is returned for an already gone process.
                if exc.winerror == 87:
                    stop.set()
                else:
                    watch_pipe()
                return
            try:
                while not stop.is_set():
                    if (_winapi.WaitForSingleObject(handle, 500) == _winapi.WAIT_OBJECT_0
                            or output_closed(output)):
                        stop.set()
                        return
            finally:
                _winapi.CloseHandle(handle)
        else:
            while not stop.wait(0.5):
                if os.getppid() != parent or output_closed(output):
                    stop.set()
                    return

    thread = threading.Thread(target=watch, name="bridge-parent", daemon=True)
    thread.start()
    return thread


def remaining(deadline: float | None, limit: float) -> float:
    return limit if deadline is None else max(0.0, min(limit, deadline - time.monotonic()))


def retry_delay(failures: int, *, setup: bool) -> float:
    base = 5.0 if setup else 1.0
    return min(30.0, base * 2 ** min(5, max(0, failures - 1)))


def output_closed(output: BinaryIO | None) -> bool:
    """Detect a departed pipe reader without writing into the MPEG-TS stream."""
    if output is None:
        return False
    try:
        fd = output.fileno()
        if not stat.S_ISFIFO(os.fstat(fd).st_mode):
            return False
        if os.name == "nt":
            import ctypes
            import msvcrt
            from ctypes import wintypes

            # Anonymous stdout pipes use a single named-pipe server instance.
            # The read handle belongs to that server. A duplicate keeps it alive.
            handle = wintypes.HANDLE(msvcrt.get_osfhandle(fd))
            count = wintypes.DWORD()
            ok = ctypes.windll.kernel32.GetNamedPipeHandleStateW(
                handle, None, ctypes.byref(count), None, None, None, 0)
            return bool(ok) and count.value == 0
        import select

        poll = select.poll()
        poll.register(fd, select.POLLERR | select.POLLHUP)
        return any(flags & (select.POLLERR | select.POLLHUP) for _, flags in poll.poll(0))
    except (AttributeError, OSError, TypeError, ValueError):
        # Some launchers do not expose a queryable pipe. Fall back to FFmpeg.
        return False


# A system resolver cannot be cancelled portably. Do not keep connection
# workers alive waiting for it, or launch unbounded lookups across retries.
_resolver_slots = threading.BoundedSemaphore(2)


def resolve_stream(host: str, port: int, stop: threading.Event, deadline: float) -> list:
    addresses = []
    done = threading.Event()

    def lookup():
        try:
            addresses.extend(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
        except (OSError, ValueError):
            pass
        finally:
            _resolver_slots.release()
            done.set()

    if stop.is_set() or not _resolver_slots.acquire(blocking=False):
        return []
    try:
        threading.Thread(target=lookup, name="rtsp-dns", daemon=True).start()
    except RuntimeError:
        _resolver_slots.release()
        return []
    while not stop.is_set() and (wait := remaining(deadline, 0.1)):
        if done.wait(wait):
            return addresses
    return []


def terminate_and_reap(proc: subprocess.Popen, grace: float = 2.0) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            proc.kill()
    proc.wait()


class VideoProgress:
    """Decode FFmpeg progress records mixed with bounded diagnostic output."""

    _write_error = re.compile(
        rb"^(?:\[[^\]\r\n]+\]\s*)?(?:av_interleaved_write_frame\(\)|"
        rb"error submitting a packet to the muxer|error (?:writing trailer|closing file)(?: (?:of )?pipe:1)?)"
        rb":\s*(broken pipe|no space left on device|file too large|disk quota exceeded|input/output error)\s*$", re.I)

    def __init__(self, deadline: float | None = None):
        self.deadline = deadline
        self._line: bytes | None = b""
        self.frames = 0
        self.bytes_written = None
        self.first_video = None
        self.last_video = None
        self.last_output = None
        self.output_error = None

    def stall_deadline(self, started: float, startup_timeout: float, stall_timeout: float) -> float:
        first, last = self.first_video, self.last_video
        if first is None or last is None:
            return started + startup_timeout
        # An early header or audio packet must not shorten the first video's
        # grace period. Some muxers never report a numeric byte count.
        if self.bytes_written is not None:
            last = min(last, max(first, self.last_output or first))
        return last + stall_timeout

    def has_video(self, finished: float, min_video_seconds: float) -> bool:
        return (self.last_output is not None and finished - self.last_output <= 3
                and self.first_video is not None and self.last_video is not None
                and self.last_video - self.first_video >= min_video_seconds
                and finished - self.last_video <= 3)

    def _record_error(self, line: bytes) -> None:
        if self.output_error is not None:
            return
        error = self._write_error.fullmatch(line)
        if error:
            self.output_error = {b"broken pipe": "output closed",
                                 b"input/output error": "output error"}.get(error[1].lower(), "output full")

    def finish(self) -> None:
        # An unterminated diagnostic can still identify a failed output. A
        # partial frame count is not a complete FFmpeg progress record.
        if self._line:
            self._record_error(self._line)
        self._line = b""

    def feed(self, data: bytes) -> None:
        received = time.monotonic()
        if self._line is None:
            _, separator, data = data.partition(b"\n")
            if not separator:
                return
            self._line = b""
        lines = (self._line + data).split(b"\n")
        partial = lines.pop()
        # Never interpret the tail of an oversized line as a new record.
        self._line = partial if len(partial) <= 512 else None
        for line in lines:
            if len(line) > 512:
                continue
            match = re.fullmatch(rb"(frame|total_size)=\s*(\d{1,20})\s*", line)
            if not match:
                self._record_error(line)
                continue
            # FFmpeg may flush progress during termination. Still handle write
            # errors above, but never use late frames or byte counts as evidence.
            if self.deadline is not None and received > self.deadline:
                continue
            name, value = match[1], int(match[2])
            if name == b"frame" and value > self.frames:
                if self.first_video is None:
                    self.first_video = received
                self.frames = value
                self.last_video = received
            elif name == b"total_size" and (self.bytes_written is None or value > self.bytes_written):
                if value > 0:
                    self.last_output = received
                self.bytes_written = value


def run_ffmpeg(cmd: list[str], output: BinaryIO, stop: threading.Event,
               deadline: float | None, *, startup_timeout: float = 30.0,
               stall_timeout: float = 20.0, retry_reset_seconds: float = 0.0) -> tuple[int, str, bool]:
    """At deadline report recent output. On early exit require sustained video to reset backoff."""
    tail = bytearray()
    progress = VideoProgress(deadline)
    stalled = False
    timed_out = False
    disconnected = False

    def drain(pipe: BinaryIO) -> None:
        while chunk := pipe.read1(16384):
            tail.extend(chunk)
            progress.feed(chunk)
            del tail[:-4096]
        progress.finish()

    # Proxy construction may have outlived the consumer or the test budget.
    if stop.is_set():
        return -1, "cancelled", False
    if output_closed(output):
        return -1, "output closed", False
    if not remaining(deadline, 1.0):
        return -1, "deadline", False
    with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.PIPE) as proc:
        reader = threading.Thread(target=drain, args=(proc.stderr,), name="ffmpeg-stderr", daemon=True)
        try:
            started = time.monotonic()
            reader.start()
            while not stop.is_set() and progress.output_error is None:
                if output_closed(output):
                    disconnected = True
                    break
                timeout = remaining(deadline, 0.25)
                if not timeout:
                    timed_out = proc.poll() is None
                    break
                if time.monotonic() >= progress.stall_deadline(started, startup_timeout, stall_timeout):
                    stalled = True
                    break
                try:
                    proc.wait(timeout=timeout)
                    break
                except subprocess.TimeoutExpired:
                    continue
        finally:
            finished = time.monotonic()
            terminate_and_reap(proc)
            if reader.ident is not None:
                reader.join()
        if disconnected or output_closed(output):
            return proc.returncode, "output closed", False
        if progress.output_error:
            return proc.returncode, progress.output_error, False
        if stalled:
            return proc.returncode, "video stalled", False
        # FFmpeg error text can contain an entire signed URL. Return a category only.
        reason = "no diagnostics" if not tail else "stream error"
        lower = tail.lower()
        for signature in (b"timed out", b"connection refused", b"broken pipe", b"invalid data", b"end of file"):
            if signature in lower:
                reason = signature.decode("ascii")
                break
        check_at = deadline if timed_out and deadline is not None else finished
        video_ok = progress.has_video(check_at, 0.0 if timed_out else retry_reset_seconds)
        return proc.returncode, "deadline" if timed_out else reason, video_ok
