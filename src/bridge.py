# /// script
# requires-python = ">=3.12"
# dependencies = ["requests", "imageio-ffmpeg"]
# ///
"""小兴看看（中兴智慧生活）纯 Python 云端 RTSP 桥接脚本（无需模拟器、无需 Frida）。

原理：
1. 调用中兴云端 /api/appgw/v1/api/v3/get-stream-token 获取直连云端 RTSP-over-TLS 地址；
2. 在本机起一个极轻量 TLS 透传代理（本地拦截 OPTIONS 返回 200 OK，并把 RTSP 请求行
   中的 127.0.0.1:<port> 改写为云端域名后通过 TLS 转发到 8000 端口）；
3. 用 FFmpeg 以 -rtsp_transport tcp -c copy -f mpegts pipe:1 无转码封装输出到 stdout，
   供 go2rtc 的 exec 源对外发布带认证的标准 RTSP（支持 H.265 视频 + AAC 音频）；
4. 后台定时发送 streaming-notify-heartbeat 维持取流，断线自动重新申请 token 并重连。

用法:
  uv run src/bridge.py                      # 输出主码流（SC50 实测 2880x1620 HEVC + AAC）到 stdout
  uv run src/bridge.py --sub                # 输出子码流（SC50 实测 1280x720 HEVC + AAC）
  uv run src/bridge.py --oid <OID>          # 指定设备 oid（多设备场景）
  uv run src/bridge.py --seconds 8 --discard         # 自测 8 秒，不保存
  uv run src/bridge.py --seconds 8 --output test.ts  # 写入新文件
"""

from __future__ import annotations

import argparse
import math
import os
import signal
import socket
import ssl
import stat
import sys
import threading
import time
from collections.abc import Callable
from contextlib import closing, nullcontext, suppress
from contextvars import ContextVar
from pathlib import Path

LAUNCHER_PID = os.getppid()
HEARTBEAT_JOIN_TIMEOUT = 9.0
_stdout_media = ContextVar("stdout_media", default=True)
HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import zte_client as zte  # noqa: E402
from stream_runtime import (  # noqa: E402
    output_closed, remaining, resolve_stream, retry_delay, run_ffmpeg, watch_parent,
)

from rtsp_protocol import Endpoint, build_options_reply, messages, rewrite_rtsp_header  # noqa: E402,F401


def _shares_stdout(fd: int) -> bool:
    """Detect a launcher merging separate stderr and stdout objects (2>&1)."""
    try:
        other = sys.stdout.fileno()
        if fd == other:
            return True
        if os.name != "nt":
            return os.path.samestat(os.fstat(fd), os.fstat(other))
        # Windows fstat reports zero for both device and inode on pipes,
        # including unrelated pipes. Compare the underlying handle objects.
        import ctypes
        import msvcrt
        from ctypes.wintypes import HANDLE
        a, b = HANDLE(msvcrt.get_osfhandle(fd)), HANDLE(msvcrt.get_osfhandle(other))
        return a.value == b.value or bool(ctypes.windll.kernelbase.CompareObjectHandles(a, b))
    except (AttributeError, OSError, TypeError, ValueError):
        return False


def log(msg: str) -> None:
    stream = sys.stderr
    # print(file=None) falls back to stdout, which carries binary media.
    if stream is None or (stream is sys.stdout and _stdout_media.get()):
        return
    text = f"{time.strftime('%m-%d %H:%M:%S')} {msg}"
    try:
        try:
            fd = stream.fileno()
        except (AttributeError, OSError):
            fd = None
        mode = os.fstat(fd).st_mode if fd is not None else 0
        if _stdout_media.get() and fd is not None and not stat.S_ISCHR(mode) and _shares_stdout(fd):
            return
        if not (stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode)):
            print(text, file=stream, flush=True)
            return

        # A launcher can leave stderr open without reading it. Drop diagnostics
        # when its pipe fills rather than blocking reconnect or shutdown. Use
        # the descriptor directly so no failed write is buffered for exit.
        data = (text + os.linesep).encode(stream.encoding or "utf-8", "backslashreplace")
        blocking = os.get_blocking(fd)
        if blocking:
            os.set_blocking(fd, False)
        try:
            os.write(fd, data)
        finally:
            if blocking:
                os.set_blocking(fd, True)
    except (OSError, ValueError):
        # Logging is best-effort, including when the consumer already left.
        pass


def build_ffmpeg_cmd(ffmpeg_exe: str, rtsp_url: str, *, no_audio: bool = False) -> list[str]:
    cmd = [
        ffmpeg_exe,
        "-hide_banner",
        "-loglevel",
        "error",
        "-progress", "pipe:2",
        "-stats_period", "0.5",
        "-nostats",
        "-rtsp_transport",
        "tcp",
    ]
    # Output-only -an does not stop the RTSP demuxer from requesting an
    # advertised audio track. A failed audio SETUP can then block video too.
    if no_audio:
        cmd += ["-allowed_media_types", "video"]
    cmd += ["-i", rtsp_url]
    if no_audio:
        cmd += ["-an"]
    cmd += ["-c", "copy", "-f", "mpegts", "pipe:1"]
    return cmd


class TlsRtspProxy:
    """本地明文 RTSP ⇄ 云端 RTSP-over-TLS（使用 rtsp:// 请求行 + 拦截 OPTIONS）轻量代理。"""

    def __init__(self, remote_url: str, *, ca_file: str | None = None, verify_tls: bool = False) -> None:
        self.endpoint = Endpoint(remote_url)
        self.ca_file = ca_file
        self.verify_tls = verify_tls

        self._lock = threading.Lock()
        self._connections: set[socket.socket] = set()
        self._workers: set[threading.Thread] = set()
        self._closed = threading.Event()
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            self._srv.bind(("127.0.0.1", 0))
            self._srv.settimeout(0.25)
            self._srv.listen(4)
            self.local_port = self._srv.getsockname()[1]
            self.local_authority = f"127.0.0.1:{self.local_port}"
            self.local_url = self.endpoint.local_url(self.local_authority)
            self._listener = threading.Thread(target=self._accept_loop, name="rtsp-listener", daemon=True)
            self._listener.start()
        except BaseException:
            self._srv.close()
            raise

    def _make_ssl_ctx(self) -> ssl.SSLContext:
        ctx = ssl.create_default_context(cafile=self.ca_file)
        if not self.verify_tls:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        return ctx

    def _track(self, sock: socket.socket) -> bool:
        with self._lock:
            if not self._closed.is_set():
                self._connections.add(sock)
                return True
        sock.close()
        return False

    def _release(self, sock: socket.socket) -> None:
        with self._lock:
            self._connections.discard(sock)
        with suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)
        with suppress(OSError):
            sock.close()

    def _start_worker(self, name, target, *args) -> bool:
        def run():
            try:
                target(*args)
            finally:
                with self._lock:
                    self._workers.discard(threading.current_thread())

        with self._lock:
            if self._closed.is_set():
                return False
            thread = threading.Thread(target=run, name=name, daemon=True)
            self._workers.add(thread)
            try:
                thread.start()
            except RuntimeError:
                self._workers.discard(thread)
                return False
            return True

    def _accept_loop(self) -> None:
        while not self._closed.is_set():
            try:
                client, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            if self._track(client) and not self._start_worker("rtsp-client", self._handle_client, client):
                self._release(client)

    def _connect(self, deadline: float | None = None) -> ssl.SSLSocket:
        ctx = self._make_ssl_ctx()
        if deadline is None:
            deadline = time.monotonic() + 15
        addresses = resolve_stream(self.endpoint.host, self.endpoint.port, self._closed, deadline)
        for family, kind, proto, _, address in addresses:
            timeout = remaining(deadline, 15)
            if self._closed.is_set() or not timeout:
                break
            try:
                raw = socket.socket(family, kind, proto)
            except OSError:
                continue
            if not self._track(raw):
                break
            try:
                raw.settimeout(timeout)
                raw.connect(address)
                if not remaining(deadline, 15):
                    break
                # Wrapping takes ownership of the descriptor. Swap it under
                # the lock, but never hold the lock across a network wait.
                with self._lock:
                    if self._closed.is_set():
                        break
                    upstream = ctx.wrap_socket(raw, server_hostname=self.endpoint.host,
                                               do_handshake_on_connect=False)
                    self._connections.add(upstream)
                return upstream
            except OSError:
                continue
            finally:
                self._release(raw)
        raise ConnectionError("Upstream unavailable")

    def _handle_client(self, client: socket.socket) -> None:
        try:
            deadline = time.monotonic() + 15
            upstream = self._connect(deadline)
            try:
                # Socket wrapping and lock contention also consume startup time.
                timeout = remaining(deadline, 15)
                if self._closed.is_set() or not timeout:
                    return
                upstream.settimeout(timeout)
                upstream.do_handshake()
                # A slow connection must not shorten all future media reads.
                upstream.settimeout(15)
                self._forward(client, upstream)
            finally:
                self._release(upstream)
        except (OSError, ValueError):
            pass
        finally:
            self._release(client)

    def _forward(self, client: socket.socket, upstream: ssl.SSLSocket) -> None:
        downstream = threading.Lock()

        def up_to_down() -> None:
            try:
                # A local OPTIONS reply may only be inserted between complete
                # interleaved frames, never in the middle of a split TCP read.
                for chunk in messages(upstream):
                    with downstream:
                        client.sendall(chunk)
            except (OSError, ValueError):
                pass
            finally:
                with suppress(OSError):
                    client.shutdown(socket.SHUT_RDWR)

        if not self._start_worker("rtsp-downstream", up_to_down):
            return
        for message in messages(client):
            if message.startswith(b"OPTIONS "):
                with downstream:
                    client.sendall(build_options_reply(message))
            elif message.startswith(b"$"):
                upstream.sendall(message)
            else:
                upstream.sendall(self.endpoint.rewrite(message, self.local_authority))

    def close(self) -> None:
        self._closed.set()
        self._srv.close()
        with self._lock:
            pending = tuple(self._connections)
            workers = tuple(self._workers)
        for sock in pending:
            self._release(sock)
        deadline = time.monotonic() + 1.0
        for worker in (self._listener, *workers):
            if worker is not threading.current_thread():
                worker.join(timeout=remaining(deadline, 1.0))


def start_heartbeat_loop(state: dict, oid: str, stop_evt: threading.Event, interval: float = 20.0,
                         *, stop_timeout: Callable[[], float] | None = None) -> threading.Thread:
    def loop() -> None:
        first = True
        try:
            while not stop_evt.is_set():
                zte.send_heartbeat(state, oid, first=first, timeout=5.0, headers_only=True)
                first = False
                if stop_evt.wait(interval):
                    break
        finally:
            if not first:
                # A new viewer may already be connected when a stalled pulse returns.
                budget = 3.0 if stop_timeout is None else stop_timeout()
                if budget >= 0.1:
                    zte.send_heartbeat(state, oid, stop=True, timeout=budget, headers_only=True)
                elif budget > 0:
                    log("心跳剩余时间不足，跳过停播通知")

    t = threading.Thread(target=loop, name="bridge-heartbeat", daemon=True)
    t.start()
    return t


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = zte.CliParser(description="小兴看看云端纯 Python 实时流 → MPEG-TS (stdout)", allow_abbrev=False)
    parser.add_argument("--oid", type=zte.device_argument, help="设备 oid（省略则使用 src/state.json 默认 oid）")
    parser.add_argument("--sub", action="store_true", help="拉子码流（quality=1，实测 1280x720）")
    parser.add_argument("--quality", type=int, default=None, help="显式指定 quality（2=3K主码流, 1=720p子码流）")
    parser.add_argument("--no-audio", action="store_true", help="只请求和转发视频，不建立音频轨道")
    parser.add_argument("--seconds", type=float, default=0, help="只拉 N 秒用于自测；0 表示常驻")
    destination = parser.add_mutually_exclusive_group()
    destination.add_argument("--output", type=Path, help="限时自测直接写入新的 MPEG-TS 文件，不覆盖已有文件")
    destination.add_argument("--discard", action="store_true", help="限时自测时丢弃音视频，不保存或写到终端")
    parser.add_argument("--state", type=Path, default=zte.STATE_FILE, help="会话文件路径（默认 src/state.json）")
    args = parser.parse_args(argv)
    if not math.isfinite(args.seconds) or args.seconds < 0:
        parser.exit(2, "--seconds 必须为非负有限数\n")
    if (args.output is not None or args.discard) and not args.seconds:
        parser.exit(2, "--output 或 --discard 仅适用于 --seconds 大于零的限时自测\n")
    return args


# Requests timeouts do not bound resolver hangs or a trickling response.
# A returning worker can only deliver its result to the original waiter.
_request_slots = threading.BoundedSemaphore(2)


def _request_stream(state, oid, quality, stop, deadline):
    if stop.is_set() or not remaining(deadline, 1.0):
        return None
    # Allow the original 15 s per connect/read phase while bounding the
    # entire operation. A shorter user deadline always takes precedence.
    expires = time.monotonic() + 30.0
    if deadline is not None:
        expires = min(expires, deadline)
    done = threading.Event()
    result = error = None

    def request():
        nonlocal result, error
        try:
            if not stop.is_set() and (budget := remaining(expires, 15.0)):
                result = zte.get_stream_token(state, oid=oid, quality=quality, timeout=budget)
        except Exception as exc:
            error = exc
        finally:
            _request_slots.release()
            done.set()

    if not _request_slots.acquire(blocking=False):
        raise TimeoutError("Previous stream requests are still pending")
    try:
        threading.Thread(target=request, name="bridge-url", daemon=True).start()
    except RuntimeError:
        _request_slots.release()
        raise
    while not stop.is_set() and (wait := remaining(expires, 0.1)):
        if done.wait(wait):
            if not remaining(expires, 1.0):
                break
            if error is not None:
                raise error
            return result
    if stop.is_set() or not remaining(deadline, 1.0):
        return None
    raise TimeoutError("Stream request timed out")


def stream(state, oid, quality, ffmpeg, out, stop, deadline, *, no_audio=False) -> int:
    failures = 0
    completed = False
    while not stop.is_set() and remaining(deadline, 15.0) > 0:
        if output_closed(out):
            log("下游已关闭，停止取流")
            return 0 if deadline is None else 1
        try:
            result = _request_stream(state, oid, quality, stop, deadline)
            if stop.is_set() or output_closed(out) or not remaining(deadline, 1.0):
                break
            if result is None:
                raise TimeoutError("Stream request expired")
            proxy = TlsRtspProxy(result["reqserver"])
        except Exception as exc:
            # Requests exceptions can include credentials in the query string.
            failures += 1
            delay = retry_delay(failures, setup=True)
            reason = f"获取流地址或建立代理失败 ({type(exc).__name__})"
        else:
            with closing(proxy):
                cmd = build_ffmpeg_cmd(ffmpeg, proxy.local_url, no_audio=no_audio)
                try:
                    code, reason, video_ok = run_ffmpeg(
                        cmd, out, stop, deadline, retry_reset_seconds=20)
                except OSError as exc:
                    log(f"无法启动 FFmpeg ({type(exc).__name__})")
                    return 1
                if reason == "output closed":
                    log("下游已关闭，停止取流")
                    return 0 if deadline is None else 1
                if reason == "output full":
                    log("输出空间不足或已达文件大小上限，停止取流")
                    return 1
                if reason == "output error":
                    log("写入输出时发生 I/O 错误，停止取流")
                    return 1
                # An early failed attempt cannot make the rest of a timed check successful.
                completed = video_ok and reason == "deadline"
            if stop.is_set() or not remaining(deadline, 1.0):
                break
            failures = 1 if video_ok else failures + 1
            delay = retry_delay(failures, setup=False)
            reason = f"FFmpeg 退出 rc={code} ({reason})"
        # A Windows timed wait can wake a fraction early. If the next attempt
        # cannot fit, do not start a request with a near-zero network timeout.
        if deadline is not None and time.monotonic() + delay >= deadline:
            log(f"{reason}，剩余自测时间不足以重试")
            break
        log(f"{reason}，{delay:g} 秒后重试")
        stop.wait(delay)
    if deadline is not None and not completed:
        log("自测结束，未能在截止时确认有效视频帧和输出字节")
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    mode = _stdout_media.set(not args.discard and args.output is None)
    try:
        return _main(args)
    finally:
        _stdout_media.reset(mode)


def _main(args: argparse.Namespace) -> int:
    import imageio_ffmpeg

    try:
        state = zte.load_state(args.state)
    except (OSError, ValueError) as exc:
        log(zte.state_error_message(exc))
        return 1
    oid = state.get("oid") if args.oid is None else args.oid
    if not oid:
        log("缺少设备 oid，请传 --oid 或先在 src/state.json 配置默认 oid")
        return 1

    quality = args.quality if args.quality is not None else (1 if args.sub else 2)
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    try:
        if args.output is not None:
            destination = open(args.output, "xb", buffering=0, opener=lambda path, flags: os.open(path, flags, 0o600))
        elif args.discard:
            destination = open(os.devnull, "wb", buffering=0)
        else:
            binary = getattr(sys.stdout, "buffer", None)
            if binary is None or binary.isatty():
                log("请将二进制流接到管道。限时自测请使用 --seconds 8 --discard 或 --seconds 8 --output test.ts")
                return 2
            destination = nullcontext(binary)
    except FileExistsError:
        log("输出文件已存在，请换一个新文件名")
        return 1
    except (OSError, ValueError):
        log("无法打开输出，请检查目录和写入权限")
        return 1

    with destination as out:
        result = run_session(state, oid, quality, ffmpeg, out, args)
        if result == 0 and args.output is not None:
            try:
                os.fsync(out.fileno())
                if os.fstat(out.fileno()).st_size < 188:
                    log("自测文件不足一个 MPEG-TS 包，请检查输出")
                    return 1
            except OSError:
                log("无法确认自测文件已写入，请检查存储空间和设备状态")
                return 1
        return result


def run_session(state, oid, quality, ffmpeg, out, args) -> int:
    deadline = time.monotonic() + args.seconds if args.seconds else None
    stop = threading.Event()
    if output_closed(out):
        log("下游已关闭，未启动取流")
        return 0 if deadline is None else 1
    monitor = heartbeat = None
    join_by = None

    def stop_timeout() -> float:
        # Requests applies the timeout to connect and read separately. Reserve
        # time for both phases. The outer join still limits DNS/header stalls.
        return remaining(join_by, 6.0) / 2

    try:
        try:
            monitor = watch_parent(stop, LAUNCHER_PID, output=out, monitor_parent=deadline is None)
            if stop.is_set():
                return 0 if deadline is None else 1
            heartbeat = start_heartbeat_loop(state, oid, stop, stop_timeout=stop_timeout)
        except (RuntimeError, OSError) as exc:
            log(f"无法启动桥接监控或心跳 ({type(exc).__name__})")
            return 1
        return stream(state, oid, quality, ffmpeg, out, stop, deadline, no_audio=args.no_audio)
    except KeyboardInterrupt:
        return 130
    finally:
        join_by = time.monotonic() + HEARTBEAT_JOIN_TIMEOUT
        stop.set()
        if heartbeat is not None:
            heartbeat.join(timeout=remaining(join_by, HEARTBEAT_JOIN_TIMEOUT))
            if heartbeat.is_alive():
                log("等待心跳线程退出超时，无法确认停播通知")
        if monitor is not None:
            monitor.join(timeout=1.0)
        log("桥接结束")


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    sys.exit(main())
