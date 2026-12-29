"""Loopback-only relay checks, including partial reads and cancellation."""

import socket
import sys
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import bridge
from rtsp_protocol import Endpoint, messages


class Wire:
    def __init__(self, chunks):
        self.chunks = iter(chunks)

    def recv(self, size):
        return next(self.chunks, b"")


class ProtocolTests(unittest.TestCase):
    def test_signed_query_and_default_port(self):
        for host, expected in (("CAM.invalid", "cam.invalid:8000"),
                               ("[::1]:8001", "[::1]:8001"),
                               ("example.invalid:8554", "example.invalid:8554")):
            with self.subTest(host=host):
                remote = "rtsp://" + host + "/camera.sdp?foo=1&crypt=private%2Bvalue"
                with closing(bridge.TlsRtspProxy(remote)) as relay:
                    local = relay.local_url.encode()
                    self.assertTrue(local.startswith(b"rtsp://127.0.0.1:"))
                    self.assertNotIn(b"private", local)
                    untouched = b" RTSP/1.0\r\nCSeq: 2\r\nX-Local: " + local + b"\r\n\r\n"
                    header = b"DESCRIBE " + local + untouched
                    self.assertEqual(relay.endpoint.rewrite(header, relay.local_authority),
                                     b"DESCRIBE rtsp://" + expected.encode() +
                                     b"/camera.sdp?foo=1&crypt=private%2Bvalue" + untouched)

    def test_reject_non_rtsp_and_invalid_endpoints(self):
        for url in ["http://example.invalid/stream", "rtsp:///live", "rtsp://localhost:0/path"]:
            with self.assertRaises(ValueError):
                Endpoint(url)

    def test_every_possible_split_of_interleaved_request_and_binary_body(self):
        body = b"$\x01\x00\x00X\r\n\r\n\x00"
        header = b"SET_PARAMETER rtsp://local/x RTSP/1.0\r\ncontent-length: %d\r\n\r\n" % len(body)
        expected = [header + body, b"$\x02\x00\x04a\nbc", b"OPTIONS * RTSP/1.0\r\nCSeq: 9\r\n\r\n"]
        wire = b"".join(expected)
        for i in range(1, len(wire)):
            self.assertEqual(list(messages(Wire([wire[:i], wire[i:]]))), expected)
        self.assertEqual(list(messages(Wire([bytes([byte]) for byte in wire]))), expected)
        self.assertEqual(list(messages(Wire([header + body[:-1]]))), [])

    def test_blank_lines_between_messages_never_consume_the_next_frame(self):
        body = b"\r\n\r\n$\x00\x00\x00"
        message = b"RTSP/1.0 200 OK\r\nContent-Length: 8\r\n\r\n" + body
        frame = b"$\x01\x00\x08" + body
        options = b"OPTIONS * RTSP/1.0\r\nCSeq: 9\r\n\r\n"
        expected = [message, frame, options, frame]
        stream = b"\r\n" + b"\r\n\r\n\r\n".join(expected) + b"\r\n"
        for i in range(1, len(stream)):
            self.assertEqual(list(messages(Wire([stream[:i], stream[i:]]))), expected)
        self.assertEqual(list(messages(Wire([bytes([b]) for b in stream]))), expected)

    def test_header_and_body_limits(self):
        for invalid in (b"a" * 65537, b"POST / RTSP/1.0\r\nContent-Length: 1048577\r\n\r\n",
                        b"POST / RTSP/1.0\r\nContent-Length: -1\r\n\r\n"):
            with self.assertRaises(ValueError):
                list(messages(Wire([invalid])))

    def test_header_limit_excludes_a_fragmented_terminator(self):
        header = b"OPTIONS * RTSP/1.0\r\nCSeq: 1\r\nX-Pad: ".ljust(65536, b"a")
        terminator = b"\r\n\r\n"
        frame = b"$\x02\x00\x03abc"
        for i in range(1, 4):
            with self.subTest(split=i):
                for size in (65534, 65535, 65536):
                    wire = Wire([frame + header[:42], header[42:size], terminator[:i], terminator[i:] + frame])
                    self.assertEqual(list(messages(wire)), [frame, header[:size] + terminator, frame])
                with self.assertRaises(ValueError):
                    list(messages(Wire([header, b"X" + terminator[:i], terminator[i:]])))


class RelayLifetimeTests(unittest.TestCase):
    def read_exact(self, connection, expected):
        received = bytearray()
        while len(received) < len(expected):
            part = connection.recv(len(expected) - len(received))
            self.assertTrue(part)
            received.extend(part)
        self.assertEqual(received, expected)

    def test_tls_uses_remaining_startup_budget_then_restores_media_timeout(self):
        with closing(bridge.TlsRtspProxy("rtsp://example.invalid/live")) as relay:
            addr = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 8000))]
            clock = [100.0]
            def resolve(*args):
                clock[0] += 13.0
                return addr
            def connect(address):
                clock[0] += 1.75
            raw, tls, client = Mock(), Mock(), Mock()
            raw.connect.side_effect = connect
            def wrap(*args, **kwargs):
                tls.settimeout(raw.settimeout.call_args.args[0])
                return tls
            observed = []
            tls.do_handshake.side_effect = lambda: observed.append(tls.settimeout.call_args.args[0])
            def forward(*args):
                observed.append(tls.settimeout.call_args.args[0])
            with patch("time.monotonic", side_effect=lambda: clock[0]), \
                 patch.object(bridge, "resolve_stream", side_effect=resolve), \
                 patch("socket.socket", return_value=raw), \
                 patch.object(relay, "_make_ssl_ctx") as context, \
                 patch.object(relay, "_forward", side_effect=forward):
                context.return_value.wrap_socket.side_effect = wrap
                relay._handle_client(client)
            self.assertEqual(raw.settimeout.call_args_list[0].args, (2.0,))
            self.assertEqual(observed, [0.25, 15.0])
            self.assertFalse(relay._connections)

    def test_startup_budget_includes_socket_wrapping_before_the_handshake(self):
        with closing(bridge.TlsRtspProxy("rtsp://example.invalid/live")) as relay:
            addr = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 8000))]
            clock = [100.0]
            tls = Mock()
            def wrap(*args, **kwargs):
                clock[0] += 15.1
                return tls
            with patch("time.monotonic", side_effect=lambda: clock[0]), \
                 patch.object(bridge, "resolve_stream", return_value=addr), \
                 patch("socket.socket"), patch.object(relay, "_make_ssl_ctx") as context, \
                 patch.object(relay, "_forward") as forward:
                context.return_value.wrap_socket.side_effect = wrap
                relay._handle_client(Mock())
                tls.do_handshake.assert_not_called()
                forward.assert_not_called()
            tls.close.assert_called_once()
            self.assertFalse(relay._connections)

    def test_expired_connect_does_not_start_tls_or_leave_a_socket(self):
        with closing(bridge.TlsRtspProxy("rtsp://example.invalid/live")) as relay:
            addr = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 8000))]
            raw = Mock()
            with patch("time.monotonic", side_effect=[100, 101, 116]), \
                 patch.object(bridge, "resolve_stream", return_value=addr), \
                 patch("socket.socket", return_value=raw), \
                 patch.object(relay, "_make_ssl_ctx") as context:
                with self.assertRaises(ConnectionError):
                    relay._connect()
                context.return_value.wrap_socket.assert_not_called()
            raw.close.assert_called_once()
            self.assertFalse(relay._connections)

    def test_close_during_connect(self):
        started = threading.Event()
        released = threading.Event()
        original = socket.socket

        class WaitingSocket(original):
            def connect(self, address):
                started.set()
                released.wait(3)
                raise OSError("test connection closed")

            def close(self):
                released.set()
                super().close()

        with closing(bridge.TlsRtspProxy("rtsp://127.0.0.1:8000/live")) as relay:
            with patch.object(relay, "_make_ssl_ctx"), patch("socket.socket", WaitingSocket):
                with original() as client:
                    client.connect(("127.0.0.1", relay.local_port))
                    self.assertTrue(started.wait(2))
                    begin = time.monotonic()
                    relay.close()
                    self.assertLess(time.monotonic() - begin, 1.5)
            self.assertTrue(released.is_set())
            self.assertFalse(relay._workers)
            self.assertFalse(relay._connections)

    def test_stop_during_system_resolution_does_not_pin_connection_worker(self):
        started, release, finished = threading.Event(), threading.Event(), threading.Event()
        def blocked(*args, **kwargs):
            started.set()
            release.wait(5)
            finished.set()
            return []
        with closing(bridge.TlsRtspProxy("rtsp://example.invalid/live")) as relay:
            with socket.socket() as client, patch.object(relay, "_make_ssl_ctx"), \
                 patch("socket.getaddrinfo", side_effect=blocked):
                try:
                    client.connect(("127.0.0.1", relay.local_port))
                    self.assertTrue(started.wait(1))
                    relay.close()
                    self.assertFalse(relay._workers)
                    self.assertFalse(relay._connections)
                finally:
                    release.set()
                    self.assertTrue(finished.wait(2))

    def test_loopback_bidirectional_forwarding_and_cleanup(self):
        with closing(bridge.TlsRtspProxy("rtsp://example.invalid/video")) as relay:
            upstream, cloud = socket.socketpair()
            transport = Mock(wraps=upstream, do_handshake=Mock())
            partial = threading.Event()
            def recv(size):
                data = upstream.recv(size)
                if data.startswith(b"$"):
                    partial.set()
                return data
            transport.recv.side_effect = recv
            with upstream, cloud, patch.object(relay, "_connect", return_value=transport):
                self.assertTrue(relay._track(transport))
                cloud.settimeout(2)
                with socket.create_connection(("127.0.0.1", relay.local_port), timeout=2) as app:
                    app.sendall(b"OPTIONS * RTSP/1.0\r\nCSeq: 19\r\n\r\n")
                    expected = bridge.build_options_reply(b"CSeq: 19")
                    self.read_exact(app, expected)
                    transport.do_handshake.assert_called_once()
                    command = b"PLAY " + relay.local_url.encode() + b" RTSP/1.0\r\nCSeq: 20\r\n\r\n"
                    app.sendall(command)
                    self.read_exact(cloud, b"PLAY rtsp://example.invalid:8000/video RTSP/1.0\r\nCSeq: 20\r\n\r\n")
                    frame = b"$\x00\x00\x04a\nbc"
                    cloud.sendall(frame[:2])
                    self.assertTrue(partial.wait(2))
                    app.sendall(b"OPTIONS * RTSP/1.0\r\nCSeq: 21\r\n\r\n")
                    self.read_exact(app, bridge.build_options_reply(b"CSeq: 21"))
                    cloud.sendall(frame[2:])
                    self.read_exact(app, frame)
                    relay.close()
            self.assertFalse(relay._workers)
            self.assertFalse(relay._connections)
