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
  uv run src/bridge.py --seconds 8          # 自测：只拉 8 秒
"""

from __future__ import annotations

import argparse
import math
import os
import signal
import re
import socket
import ssl
import sys
import threading
import time
from contextlib import closing, suppress
from pathlib import Path
from urllib.parse import urlparse

LAUNCHER_PID = os.getppid()
HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import zte_client as zte  # noqa: E402
from stream_runtime import remaining, retry_delay, run_ffmpeg, watch_parent  # noqa: E402

CSEQ_RE = re.compile(rb"CSeq:\s*(\d+)", re.I)


def log(msg: str) -> None:
    print(f"{time.strftime('%m-%d %H:%M:%S')} {msg}", file=sys.stderr, flush=True)


def build_options_reply(hdr: bytes) -> bytes:
    """中兴云端 RTSP 服务端拒绝 OPTIONS（返回 400），由本地代理直接回应标准 200 OK。"""
    m = CSEQ_RE.search(hdr)
    cseq = m.group(1) if m else b"1"
    return (
        b"RTSP/1.0 200 OK\r\n"
        b"CSeq: " + cseq + b"\r\n"
        b"Public: DESCRIBE, SETUP, PLAY, TEARDOWN\r\n\r\n"
    )


def rewrite_rtsp_header(hdr: bytes, local_authority: str, remote_authority: str) -> bytes:
    return hdr.replace(local_authority.encode("ascii"), remote_authority.encode("ascii"))


def build_ffmpeg_cmd(ffmpeg_exe: str, rtsp_url: str, *, no_audio: bool = False) -> list[str]:
    cmd = [
        ffmpeg_exe,
        "-hide_banner",
        "-loglevel",
        "error",
        "-rtsp_transport",
        "tcp",
        "-i",
        rtsp_url,
    ]
    if no_audio:
        cmd += ["-an"]
    cmd += ["-c", "copy", "-f", "mpegts", "pipe:1"]
    return cmd


class TlsRtspProxy:
    """本地明文 RTSP ⇄ 云端 RTSP-over-TLS（使用 rtsp:// 请求行 + 拦截 OPTIONS）轻量代理。"""

    def __init__(self, remote_url: str, *, ca_file: str | None = None, verify_tls: bool = False) -> None:
        u = urlparse(remote_url)
        if not u.hostname:
            raise ValueError("无效的 RTSP 地址")
        self.remote_host = u.hostname
        self.remote_port = u.port or 8000
        self.remote_authority = f"{self.remote_host}:{self.remote_port}"
        self.ca_file = ca_file
        self.verify_tls = verify_tls

        self._lock = threading.Lock()
        self._connections: set[socket.socket] = set()
        self._closed = threading.Event()
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.settimeout(0.25)
        self._srv.listen(4)
        self.local_port = self._srv.getsockname()[1]
        self.local_authority = f"127.0.0.1:{self.local_port}"
        self.local_url = remote_url.replace(self.remote_authority, self.local_authority, 1)
        self._listener = threading.Thread(target=self._accept_loop, name="rtsp-listener", daemon=True)
        self._listener.start()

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

    def _accept_loop(self) -> None:
        while not self._closed.is_set():
            try:
                client, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            if self._track(client):
                threading.Thread(target=self._handle_client, args=(client,), daemon=True).start()

    def _handle_client(self, client: socket.socket) -> None:
        try:
            with socket.create_connection((self.remote_host, self.remote_port), timeout=15) as raw:
                if self._closed.is_set():
                    return
                upstream = self._make_ssl_ctx().wrap_socket(
                    raw, server_hostname=self.remote_host, do_handshake_on_connect=False
                )
            if not self._track(upstream):
                return
            try:
                upstream.do_handshake()
                self._forward(client, upstream)
            finally:
                self._release(upstream)
        except OSError:
            pass
        finally:
            self._release(client)

    def _forward(self, client: socket.socket, upstream: ssl.SSLSocket) -> None:
        def up_to_down() -> None:
            try:
                while True:
                    chunk = upstream.recv(65536)
                    if not chunk:
                        break
                    client.sendall(chunk)
            except OSError:
                pass
            finally:
                with suppress(OSError):
                    client.shutdown(socket.SHUT_RDWR)

        threading.Thread(target=up_to_down, daemon=True).start()

        buf = b""
        while True:
            data = client.recv(65536)
            if not data:
                break
            buf += data
            while buf:
                if buf.startswith(b"$"):
                    if len(buf) < 4:
                        break
                    flen = int.from_bytes(buf[2:4], "big")
                    if len(buf) < 4 + flen:
                        break
                    upstream.sendall(buf[: 4 + flen])
                    buf = buf[4 + flen :]
                else:
                    end = buf.find(b"\r\n\r\n")
                    if end < 0:
                        break
                    hdr = buf[: end + 4]
                    buf = buf[end + 4 :]
                    if hdr.startswith(b"OPTIONS "):
                        client.sendall(build_options_reply(hdr))
                    else:
                        upstream.sendall(
                            rewrite_rtsp_header(hdr, self.local_authority, self.remote_authority)
                        )

    def close(self) -> None:
        self._closed.set()
        self._srv.close()
        with self._lock:
            pending = tuple(self._connections)
        for sock in pending:
            self._release(sock)
        self._listener.join(timeout=1.0)


def start_heartbeat_loop(state: dict, oid: str, stop_evt: threading.Event, interval: float = 20.0) -> threading.Thread:
    def loop() -> None:
        try:
            first = True
            while not stop_evt.is_set():
                zte.send_heartbeat(state, oid, first=first, timeout=5.0)
                first = False
                if stop_evt.wait(interval):
                    break
        finally:
            # Keep stop ordered after the last in-flight heartbeat.
            zte.send_heartbeat(state, oid, stop=True, timeout=3.0)

    t = threading.Thread(target=loop, name="bridge-heartbeat", daemon=True)
    t.start()
    return t


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="小兴看看云端纯 Python 实时流 → MPEG-TS (stdout)")
    parser.add_argument("--oid", default=None, help="设备 oid（省略则使用 src/state.json 默认 oid）")
    parser.add_argument("--sub", action="store_true", help="拉子码流（quality=1，实测 1280x720）")
    parser.add_argument("--quality", type=int, default=None, help="显式指定 quality（2=3K主码流, 1=720p子码流）")
    parser.add_argument("--no-audio", action="store_true", help="仅转发视频，去掉 AAC 音轨")
    parser.add_argument("--seconds", type=float, default=0, help="只拉 N 秒用于自测；0 表示常驻")
    parser.add_argument("--state", type=Path, default=zte.STATE_FILE, help="会话文件路径（默认 src/state.json）")
    args = parser.parse_args(argv)
    if not math.isfinite(args.seconds) or args.seconds < 0:
        parser.error("--seconds 必须为非负有限数")
    return args


def stream(state, oid, quality, ffmpeg, out, stop, deadline, *, no_audio=False) -> int:
    failures = 0
    completed = False
    while not stop.is_set() and (timeout := remaining(deadline, 15.0)) > 0:
        attempt_start = time.monotonic()
        try:
            result = zte.get_stream_token(state, oid=oid, quality=quality, timeout=timeout)
            if stop.is_set() or not remaining(deadline, 1.0):
                break
            proxy = TlsRtspProxy(result["reqserver"])
        except Exception as exc:
            # Requests exceptions can include credentials in the query string.
            failures += 1
            delay = retry_delay(failures, setup=True)
            reason = f"获取流地址或建立代理失败 ({type(exc).__name__})"
        else:
            with closing(proxy):
                cmd = build_ffmpeg_cmd(ffmpeg, proxy.local_url, no_audio=no_audio)
                if deadline is not None:
                    # Only timed self-tests need positive evidence of bytes written.
                    cmd[1:1] = ["-progress", "pipe:2", "-stats_period", "0.2", "-nostats"]
                try:
                    code, reason, has_output = run_ffmpeg(cmd, out, stop, deadline)
                except OSError as exc:
                    log(f"无法启动 FFmpeg ({type(exc).__name__})")
                    return 1
                completed |= has_output
            if stop.is_set() or not remaining(deadline, 1.0):
                break
            failures = 1 if time.monotonic() - attempt_start >= 20 else failures + 1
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
        log("自测结束，未收到 FFmpeg 有效输出的进度记录")
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    import imageio_ffmpeg

    state = zte.load_state(args.state)
    oid = args.oid or state.get("oid")
    if not oid:
        log("缺少设备 oid，请传 --oid 或先在 src/state.json 配置默认 oid")
        return 1

    quality = args.quality if args.quality is not None else (1 if args.sub else 2)
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    out = sys.stdout.buffer
    deadline = time.monotonic() + args.seconds if args.seconds else None

    stop = threading.Event()
    monitor = watch_parent(stop, LAUNCHER_PID) if deadline is None else None
    heartbeat = start_heartbeat_loop(state, oid, stop)
    try:
        return stream(state, oid, quality, ffmpeg, out, stop, deadline, no_audio=args.no_audio)
    except KeyboardInterrupt:
        return 130
    finally:
        stop.set()
        heartbeat.join(timeout=9.0)
        if monitor:
            monitor.join(timeout=1.0)
        log("桥接结束")


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    sys.exit(main())
