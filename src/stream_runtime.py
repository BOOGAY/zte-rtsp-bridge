"""Interruptible waits and bounded subprocess supervision, independent of the camera API."""

from __future__ import annotations

import os
import re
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


def terminate_and_reap(proc: subprocess.Popen, grace: float = 2.0) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            proc.kill()
    proc.wait()


def run_ffmpeg(cmd: list[str], output: BinaryIO, stop: threading.Event,
               deadline: float | None) -> tuple[int, str, bool]:
    """Forward stdout directly. Drain stderr even while waiting, keeping at most 4 KiB."""
    tail = bytearray()
    has_output = False

    def drain(pipe: BinaryIO) -> None:
        nonlocal has_output
        while chunk := pipe.read1(16384):
            tail.extend(chunk)
            if deadline is not None and not has_output:
                has_output = bool(re.search(rb"(?m)^total_size=\s*[1-9]", tail))
            del tail[:-4096]

    with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.PIPE) as proc:
        reader = threading.Thread(target=drain, args=(proc.stderr,), name="ffmpeg-stderr", daemon=True)
        try:
            reader.start()
            while not stop.is_set():
                timeout = remaining(deadline, 0.25)
                if not timeout:
                    break
                try:
                    proc.wait(timeout=timeout)
                    break
                except subprocess.TimeoutExpired:
                    continue
        finally:
            terminate_and_reap(proc)
            if reader.ident is not None:
                reader.join()
        # FFmpeg error text can contain an entire signed URL. Return a category only.
        reason = "no diagnostics" if not tail else "stream error"
        lower = tail.lower()
        for signature in (b"timed out", b"connection refused", b"broken pipe", b"invalid data", b"end of file"):
            if signature in lower:
                reason = signature.decode("ascii")
                break
        return proc.returncode, reason, has_output
