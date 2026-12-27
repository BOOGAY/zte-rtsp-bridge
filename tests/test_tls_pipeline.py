"""Real RTSP/TLS and FFmpeg, entirely on loopback with synthetic video and silence."""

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


def sample_frames(exe, hevc=False):
    params = "aud=1:repeat-headers=1:keyint=12:min-keyint=12:scenecut=0"
    if hevc:
        params += ":log-level=error:pools=none:frame-threads=1:bframes=0"
    sample = subprocess.check_output([
        exe, "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=128x96:rate=12",
        "-frames:v", "12", "-an", "-c:v", "libx265" if hevc else "libx264",
        "-preset", "ultrafast", "-tune", "zerolatency",
        "-x265-params" if hevc else "-x264-params", params, "-f", "hevc" if hevc else "h264", "pipe:1",
    ], timeout=10)
    # Each access unit begins with a delimiter. Keep the original encoded NAL units.
    frames = []
    for nal in re.split(rb"\x00\x00\x00?\x01", sample):
        if not nal:
            continue
        nal_type = (nal[0] >> 1) & 63 if hevc else nal[0] & 31
        if nal_type == (35 if hevc else 9):
            frames.append([])
        frames[-1].append(nal)
    return frames


def sample_audio(exe):
    # Match the camera's 16 kHz mono AAC-LC profile. RTP carries raw access
    # units without the seven-byte ADTS header.
    raw = subprocess.check_output([
        exe, "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono",
        "-frames:a", "4", "-c:a", "aac", "-f", "adts", "pipe:1",
    ], timeout=10)
    units = []
    while raw:
        size = (raw[3] & 3) << 11 | raw[4] << 3 | raw[5] >> 5
        if not (7 < size <= len(raw) and raw[0] == 255 and raw[1] & 1):
            raise ValueError("Unexpected ADTS frame")
        units.append(raw[7:size])
        raw = raw[size:]
    return units


def play(conn, frames, count, period, audio=None):
    seq = 65500  # Cover the RTP sequence number wrap.
    audio_index = 0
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
        while audio and audio_index * 1024 * 12 < (i + 1) * 16000:
            unit = audio[audio_index % len(audio)]
            packet = struct.pack("!BBHIIHH", 0x80, 0x80 | 97, audio_index & 65535,
                                 audio_index * 1024, 5678, 16, len(unit) << 3) + unit
            conn.sendall(struct.pack("!BBH", 36, 2, len(packet)) + packet)
            audio_index += 1


def serve(listener, tls, frames, count, period=0, *, hevc=False, audio=None, reject_audio=False):
    if hevc:
        headers = {(nal[0] >> 1) & 63: base64.b64encode(nal) for nal in frames[0]}
        codec = b"H265"
        params = b"sprop-vps=%s;sprop-sps=%s;sprop-pps=%s" % (headers[32], headers[33], headers[34])
    else:
        codec = b"H264"
        params = b"packetization-mode=1;sprop-parameter-sets=" + b",".join(
            base64.b64encode(nal) for nal in frames[0] if nal[0] & 31 in (7, 8))
    sdp = (b"v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Loopback\r\nt=0 0\r\na=control:*\r\n"
           b"m=video 0 RTP/AVP 96\r\nc=IN IP4 127.0.0.1\r\na=rtpmap:96 " + codec + b"/90000\r\n"
           b"a=fmtp:96 " + params + b"\r\na=control:trackID=0\r\n")
    if audio or reject_audio:
        sdp += (b"m=audio 0 RTP/AVP 97\r\nc=IN IP4 127.0.0.1\r\n"
                b"a=rtpmap:97 MPEG4-GENERIC/16000/1\r\na=fmtp:97 streamtype=5;profile-level-id=1;"
                b"mode=AAC-hbr;config=1408;sizeLength=13;indexLength=3;indexDeltaLength=3\r\n"
                b"a=control:trackID=1\r\n")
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
                    is_audio = b"trackID=1" in url
                    if is_audio and reject_audio:
                        conn.sendall(b"RTSP/1.0 461 Unsupported Transport\r\nCSeq: " + seq + b"\r\n\r\n")
                        return requests
                    channels = b"2-3" if is_audio else b"0-1"
                    reply += b"Session: 1234\r\nTransport: RTP/AVP/TCP;unicast;interleaved=" + channels + b"\r\n\r\n"
                elif method == b"PLAY":
                    reply += b"Session: 1234\r\nRange: npt=0-\r\n\r\n"
                else:
                    raise AssertionError("Unexpected camera request: %r" % method)
                conn.sendall(reply)
                if method == b"PLAY":
                    play(conn, frames, count, period, audio)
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
        self.check_mux()

    @unittest.skipUnless(importlib.util.find_spec("imageio_ffmpeg"), "optional imageio-ffmpeg")
    def test_hevc_with_aac_has_both_decodable_tracks(self):
        self.check_mux(hevc=True)

    @unittest.skipUnless(importlib.util.find_spec("imageio_ffmpeg"), "optional imageio-ffmpeg")
    def test_video_only_works_even_if_advertised_audio_setup_is_unavailable(self):
        self.check_mux(hevc=True, no_audio=True)

    def check_mux(self, *, hevc=False, no_audio=False):
        from imageio_ffmpeg import get_ffmpeg_exe

        exe = get_ffmpeg_exe()
        encoder = b"libx265" if hevc else b"libx264"
        encoders = subprocess.check_output([exe, "-hide_banner", "-encoders"], timeout=10)
        if encoder not in encoders.split():
            self.skipTest(f"test sample requires {encoder.decode()}")
        frames = sample_frames(exe, hevc)
        audio = sample_audio(exe) if hevc and not no_audio else None
        self.assertEqual(len(frames), 12)
        with tempfile.TemporaryDirectory() as tmp, socket.socket() as listener, \
             tempfile.TemporaryFile() as output, ThreadPoolExecutor(1) as workers:
            tls, ca = make_camera(Path(tmp))
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(10)
            remote = f"rtsp://127.0.0.1:{listener.getsockname()[1]}/test.sdp?crypt=synthetic"
            server = workers.submit(serve, listener, tls, frames, 144,
                                    hevc=hevc, audio=audio, reject_audio=no_audio)
            with closing(bridge.TlsRtspProxy(remote, ca_file=ca, verify_tls=True)) as proxy:
                cmd = bridge.build_ffmpeg_cmd(exe, proxy.local_url, no_audio=no_audio)
                self.assertNotIn("synthetic", " ".join(cmd))
                code, reason, ok = bridge.run_ffmpeg(cmd, output, threading.Event(), time.monotonic() + 15)
                requests = server.result(timeout=10)
            self.assertEqual([method for method, _ in requests],
                             [b"DESCRIBE", b"SETUP"] + ([b"SETUP"] if audio else []) + [b"PLAY"])
            self.assertIn(b"trackID=0", requests[1][1])
            if audio:
                self.assertIn(b"trackID=1", requests[2][1])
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
            if audio:
                output.seek(0)
                samples = subprocess.check_output([
                    exe, "-loglevel", "error", "-xerror", "-i", "pipe:0", "-map", "0:a:0",
                    "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1"
                ], stdin=output, timeout=10)
                self.assertEqual(len(samples), 188 * 1024 * 2)
