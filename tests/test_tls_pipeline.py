"""Real RTSP/TLS and FFmpeg, entirely on loopback with synthetic H.264."""

import base64
import importlib.util
import re
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import bridge
from rtsp_protocol import messages


def make_camera(folder):
    cert, key = folder / "local.crt", folder / "local.key"
    config = folder / "openssl.cnf"
    config.write_text(
        "[req]\nprompt = no\ndistinguished_name = name\nx509_extensions = ext\n"
        "[name]\nCN = localhost\n[ext]\nsubjectAltName = IP:127.0.0.1\n"
        "basicConstraints = critical,CA:TRUE\nsubjectKeyIdentifier = hash\n", encoding="ascii")
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-config", str(config),
        "-keyout", str(key), "-out", str(cert),
    ], check=True, capture_output=True, timeout=20)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    return tls, str(cert)


def sample_frames(exe):
    sample = subprocess.check_output([
        exe, "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=128x96:rate=12",
        "-frames:v", "12", "-an", "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
        "-x264-params", "aud=1:repeat-headers=1:keyint=12:min-keyint=12:scenecut=0", "-f", "h264", "pipe:1",
    ], timeout=10)
    # Each access unit begins with a delimiter. Keep the original encoded NAL units.
    frames = []
    for nal in re.split(rb"\x00\x00\x00?\x01", sample):
        if not nal:
            continue
        if nal[0] & 31 == 9:
            frames.append([])
        frames[-1].append(nal)
    return frames


def play(conn, frames, count, period):
    seq = 65500  # Cover the RTP sequence number wrap.
    start = time.monotonic()
    for i in range(count):
        if period:
            time.sleep(max(0, start + i * period - time.monotonic()))
        units = frames[i % len(frames)]
        for n, unit in enumerate(units):
            pt = 96 | (128 if n == len(units) - 1 else 0)
            packet = struct.pack("!BBHII", 0x80, pt, seq & 0xffff, i * 7500, 1234) + unit
            header = struct.pack("!BBH", 36, 0, len(packet))
            # Deliberately split some interleaved headers across TLS records.
            if seq % 7 == 0:
                conn.sendall(header[:2])
                header = header[2:]
            conn.sendall(header + packet)
            seq += 1


def serve(listener, tls, frames, count, period=0):
    parameters = b",".join(base64.b64encode(nal) for nal in frames[0] if nal[0] & 31 in (7, 8))
    sdp = (b"v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Loopback\r\nt=0 0\r\na=control:*\r\n"
           b"m=video 0 RTP/AVP 96\r\nc=IN IP4 127.0.0.1\r\na=rtpmap:96 H264/90000\r\n"
           b"a=fmtp:96 packetization-mode=1;sprop-parameter-sets=" + parameters + b"\r\na=control:trackID=0\r\n")
    requests = []
    raw, _ = listener.accept()
    with raw:
        raw.settimeout(10)
        with tls.wrap_socket(raw, server_side=True) as conn:
            for request in messages(conn):
                if request.startswith(b"$"):
                    continue
                method, url, _ = request.split(b" ", 2)
                requests.append((method, url))
                seq = re.search(rb"(?im)^CSeq:\s*(\d+)", request)[1]
                reply = b"RTSP/1.0 200 OK\r\nCSeq: " + seq + b"\r\n"
                if method == b"DESCRIBE":
                    reply += b"Content-Type: application/sdp\r\nContent-Length: %d\r\n\r\n" % len(sdp) + sdp
                elif method == b"SETUP":
                    reply += b"Session: 1234\r\nTransport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n\r\n"
                elif method == b"PLAY":
                    reply += b"Session: 1234\r\nRange: npt=0-\r\n\r\n"
                else:
                    raise AssertionError("Unexpected camera request: %r" % method)
                conn.sendall(reply)
                if method == b"PLAY":
                    play(conn, frames, count, period)
                    return requests
    raise AssertionError("FFmpeg disconnected before PLAY")


@unittest.skipUnless(shutil.which("openssl"), "optional OpenSSL CLI")
class PipelineTests(unittest.TestCase):
    def test_untrusted_loopback_certificate_rejected_before_rtsp(self):
        def handshake():
            raw, _ = listener.accept()
            with raw:
                raw.settimeout(5)
                try:
                    with tls.wrap_socket(raw, server_side=True) as conn:
                        return conn.recv(1)
                except (ssl.SSLError, ConnectionResetError):
                    return b""

        with tempfile.TemporaryDirectory() as tmp, socket.socket() as listener, ThreadPoolExecutor(1) as workers:
            tls, _ = make_camera(Path(tmp))
            # A new key with the same hostname must not validate the server's old key.
            _, unrelated = make_camera(Path(tmp))
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(5)
            remote = f"rtsp://127.0.0.1:{listener.getsockname()[1]}/test.sdp"
            server = workers.submit(handshake)
            with closing(bridge.TlsRtspProxy(remote, ca_file=unrelated, verify_tls=True)) as proxy:
                upstream = proxy._connect()
                try:
                    with self.assertRaises(ssl.SSLCertVerificationError):
                        upstream.do_handshake()
                finally:
                    proxy._release(upstream)
            self.assertEqual(server.result(timeout=6), b"")
            self.assertFalse(proxy._connections)

    @unittest.skipUnless(importlib.util.find_spec("imageio_ffmpeg"), "optional imageio-ffmpeg")
    def test_verified_tls_split_records_to_decodable_transport_stream(self):
        from imageio_ffmpeg import get_ffmpeg_exe

        exe = get_ffmpeg_exe()
        frames = sample_frames(exe)
        self.assertEqual(len(frames), 12)
        with tempfile.TemporaryDirectory() as tmp, socket.socket() as listener, \
             tempfile.TemporaryFile() as output, ThreadPoolExecutor(1) as workers:
            tls, ca = make_camera(Path(tmp))
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(10)
            remote = f"rtsp://127.0.0.1:{listener.getsockname()[1]}/test.sdp?crypt=synthetic"
            server = workers.submit(serve, listener, tls, frames, 144)
            with closing(bridge.TlsRtspProxy(remote, ca_file=ca, verify_tls=True)) as proxy:
                cmd = bridge.build_ffmpeg_cmd(exe, proxy.local_url)
                self.assertNotIn("synthetic", " ".join(cmd))
                code, reason, ok = bridge.run_ffmpeg(cmd, output, threading.Event(), time.monotonic() + 15)
                requests = server.result(timeout=10)
            self.assertEqual([method for method, _ in requests], [b"DESCRIBE", b"SETUP", b"PLAY"])
            self.assertEqual(requests[0][1], remote.encode())
            self.assertFalse(proxy._workers)
            self.assertFalse(proxy._connections)
            self.assertEqual(code, 0, reason)
            self.assertTrue(ok, reason)
            output.seek(0)
            decoded = subprocess.check_output([exe, "-loglevel", "error", "-i", "pipe:0",
                                               "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1"],
                                              stdin=output, timeout=10)
            self.assertEqual(len(decoded), 128 * 96 * 144)
