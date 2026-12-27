"""Interruptible waits and bounded subprocess supervision, independent of the camera API."""

from __future__ import annotations

import os
import re
import socket
import subprocess
import threading
import time
from typing import BinaryIO


def watch_parent(stop: threading.Event, parent: int | None = None) -> threading.Thread:
    """Ask the main loop to clean up when its launcher exits, including on Windows."""
    if parent is None:
        parent = os.getppid()

    def watch() -> None:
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
                return
            try:
                while not stop.is_set():
                    if _winapi.WaitForSingleObject(handle, 500) == _winapi.WAIT_OBJECT_0:
                        stop.set()
                        return
            finally:
                _winapi.CloseHandle(handle)
        else:
            while not stop.wait(0.5):
                if os.getppid() != parent:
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

    def __init__(self):
        self._line = b""
        self.frames = 0
        self.bytes_written = 0
        self.last_video = None

    def feed(self, data: bytes) -> None:
        lines = (self._line + data).split(b"\n")
        self._line = lines.pop()[-128:]
        for line in lines:
            match = re.fullmatch(rb"(frame|total_size)=\s*(\d{1,20})\s*", line)
            if not match:
                continue
            name, value = match[1], int(match[2])
            if name == b"frame" and value > self.frames:
                self.frames = value
                self.last_video = time.monotonic()
            elif name == b"total_size":
                self.bytes_written = value


def run_ffmpeg(cmd: list[str], output: BinaryIO, stop: threading.Event,
               deadline: float | None, *, startup_timeout: float = 30.0,
               stall_timeout: float = 20.0) -> tuple[int, str, bool]:
    """Forward stdout directly. Drain stderr even while waiting, keeping at most 4 KiB."""
    tail = bytearray()
    progress = VideoProgress()
    stalled = False
    timed_out = False

    def drain(pipe: BinaryIO) -> None:
        while chunk := pipe.read1(16384):
            tail.extend(chunk)
            progress.feed(chunk)
            del tail[:-4096]

    with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.PIPE) as proc:
        reader = threading.Thread(target=drain, args=(proc.stderr,), name="ffmpeg-stderr", daemon=True)
        try:
            started = time.monotonic()
            reader.start()
            while not stop.is_set():
                timeout = remaining(deadline, 0.25)
                if not timeout:
                    timed_out = proc.poll() is None
                    break
                last = progress.last_video
                limit = started + startup_timeout if last is None else last + stall_timeout
                if time.monotonic() >= limit:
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
        if stalled:
            return proc.returncode, "video stalled", False
        # FFmpeg error text can contain an entire signed URL. Return a category only.
        reason = "no diagnostics" if not tail else "stream error"
        lower = tail.lower()
        for signature in (b"timed out", b"connection refused", b"broken pipe", b"invalid data", b"end of file"):
            if signature in lower:
                reason = signature.decode("ascii")
                break
        recent_video = progress.last_video is not None and finished - progress.last_video <= 3
        return proc.returncode, "deadline" if timed_out else reason, recent_video and progress.bytes_written > 0
