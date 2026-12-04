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
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import zte_client as zte  # noqa: E402

CSEQ_RE = re.compile(rb"CSeq:\s*(\d+)", re.I)


def log(msg: str) -> None:
    print(f"{time.strftime('%m-%d %H:%M:%S')} {msg}", file=sys.stderr, flush=True)


def exit_with_parent() -> None:
    """go2rtc 结束 uv 时可能不会连带结束子 Python 进程，监听父 PID 变化自退避免孤儿占流。"""
    parent = os.getppid()

    def watch() -> None:
        while os.getppid() == parent:
            time.sleep(1)
        os._exit(0)

    threading.Thread(target=watch, daemon=True).start()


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
            raise ValueError(f"无效的 RTSP 地址: {remote_url}")
        self.remote_host = u.hostname
        self.remote_port = u.port or 8000
        self.remote_authority = f"{self.remote_host}:{self.remote_port}"
        self.ca_file = ca_file
        self.verify_tls = verify_tls

        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(4)
        self.local_port = self._srv.getsockname()[1]
        self.local_authority = f"127.0.0.1:{self.local_port}"
        self.local_url = remote_url.replace(self.remote_authority, self.local_authority, 1)
        self._closed = False
        threading.Thread(target=self._accept_loop, daemon=True).start()

    def _make_ssl_ctx(self) -> ssl.SSLContext:
        ctx = ssl.create_default_context(cafile=self.ca_file)
        if not self.verify_tls:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        return ctx

    def _accept_loop(self) -> None:
        while not self._closed:
            try:
                client, _ = self._srv.accept()
            except OSError:
                break
            threading.Thread(target=self._handle_client, args=(client,), daemon=True).start()

    def _handle_client(self, client: socket.socket) -> None:
        try:
            raw = socket.create_connection((self.remote_host, self.remote_port), timeout=15)
            upstream = self._make_ssl_ctx().wrap_socket(raw, server_hostname=self.remote_host)
        except OSError:
            client.close()
            return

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
                try:
                    client.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        threading.Thread(target=up_to_down, daemon=True).start()

        buf = b""
        try:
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
        except OSError:
            pass
        finally:
            try:
                upstream.close()
            except OSError:
                pass
            try:
                client.close()
            except OSError:
                pass

    def close(self) -> None:
        self._closed = True
        try:
            self._srv.close()
        except OSError:
            pass


def start_heartbeat_loop(state: dict, oid: str, stop_evt: threading.Event, interval: float = 20.0) -> threading.Thread:
    def loop() -> None:
        zte.send_heartbeat(state, oid, first=True)
        while not stop_evt.wait(interval):
            zte.send_heartbeat(state, oid, first=False)

    t = threading.Thread(target=loop, daemon=True)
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
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if not args.seconds:
        exit_with_parent()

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

    stop_evt = threading.Event()
    start_heartbeat_loop(state, oid, stop_evt)

    attempt = 0
    try:
        while deadline is None or time.monotonic() < deadline:
            attempt += 1
            try:
                res = zte.get_stream_token(state, oid=oid, quality=quality)
                remote_url = res["reqserver"]
            except Exception as e:
                log(f"#{attempt} 获取云端流地址失败: {e}；5 秒后重试")
                time.sleep(5)
                continue

            proxy = TlsRtspProxy(remote_url)
            log(f"#{attempt} 已连接云端流 oid={oid} stream={res.get('stream')} quality={quality}")
            proc = subprocess.Popen(
                build_ffmpeg_cmd(ffmpeg, proxy.local_url, no_audio=args.no_audio),
                stdout=out,
                stderr=subprocess.PIPE,
            )
            try:
                remaining = (deadline - time.monotonic()) if deadline is not None else None
                proc.wait(timeout=remaining if remaining is None or remaining > 0 else 0.1)
            except subprocess.TimeoutExpired:
                proc.terminate()
                proxy.close()
                break
            finally:
                proxy.close()

            err = (proc.stderr.read() or b"").decode("utf-8", "replace").strip() if proc.stderr else ""
            if err:
                log(f"ffmpeg 退出 rc={proc.returncode}: {err.splitlines()[-1]}")
            else:
                log(f"ffmpeg 退出 rc={proc.returncode}")
            if deadline is None or time.monotonic() < deadline:
                time.sleep(1)
    finally:
        stop_evt.set()
        zte.send_heartbeat(state, oid, stop=True)

    log("桥接结束")
    return 0


if __name__ == "__main__":
    sys.exit(main())
