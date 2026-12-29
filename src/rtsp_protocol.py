"""Frame FFmpeg's RTSP requests without touching interleaved media or message bodies."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

MAX_HEADER = 65536
HEADER_END = b"\r\n\r\n"


class Endpoint:
    """Replace the authority structurally and keep signed parameters out of the child command."""

    def __init__(self, url: str) -> None:
        target = urlsplit(url)
        if target.scheme.lower() != "rtsp" or not target.hostname or target.username is not None:
            raise ValueError("Invalid camera endpoint")
        self.host = target.hostname.encode("idna").decode("ascii")
        self.port = target.port if target.port is not None else 8000
        if not self.port:
            raise ValueError("Invalid camera port")
        host = f"[{self.host}]" if ":" in self.host else self.host
        self.authority = f"{host}:{self.port}"
        self.path = target.path or "/"
        self._query = target.query.encode("ascii")

    def local_url(self, authority: str) -> str:
        # FFmpeg preserves this parameter when it constructs aggregate requests.
        return f"rtsp://{authority}{self.path}" + ("?bridge=1" if self._query else "")

    def rewrite(self, header: bytes, local: str) -> bytes:
        return rewrite_rtsp_header(header, local, self.authority, self._query)


def build_options_reply(hdr: bytes) -> bytes:
    match = re.search(rb"(?im)^CSeq:[ \t]*(\d+)", hdr)
    cseq = match.group(1) if match else b"1"
    return (
        b"RTSP/1.0 200 OK\r\n"
        b"CSeq: " + cseq + b"\r\n"
        b"Public: DESCRIBE, SETUP, PLAY, TEARDOWN\r\n\r\n"
    )


def rewrite_rtsp_header(hdr: bytes, local_authority: str, remote_authority: str,
                        query: bytes = b"") -> bytes:
    # Only the authority of the request URI belongs to the relay. SDP bodies,
    # extension headers and query strings may contain matching text verbatim.
    method, space, rest = hdr.partition(b" ")
    url, second, rest = rest.partition(b" ")
    local = b"rtsp://" + local_authority.encode("ascii")
    if url.startswith(local) and url[len(local):len(local) + 1] in (b"", b"/", b"?"):
        suffix = url[len(local):]
        if query:
            suffix = suffix.replace(b"?bridge=1", b"?" + query, 1)
        url = b"rtsp://" + remote_authority.encode("ascii") + suffix
    return method + space + url + second + rest


def messages(client):
    """Yield one complete request or interleaved RTP/RTCP frame per iteration."""
    buf = bytearray()
    while True:
        chunk = client.recv(65536)
        if not chunk:
            return
        buf.extend(chunk)
        offset = 0
        while offset < len(buf):
            # Ignore empty lines only at message boundaries. A CRLF split
            # over two reads is retained until its LF arrives.
            if buf.startswith(b"\r\n", offset):
                offset += 2
                continue
            if buf[offset] == 0x24:
                if len(buf) - offset < 4:
                    break
                end = offset + 4 + int.from_bytes(buf[offset + 2:offset + 4], "big")
            else:
                sep = buf.find(HEADER_END, offset)
                if sep < 0:
                    # A split CRLF pair can extend past the header limit.
                    excess = len(buf) - offset - MAX_HEADER
                    if excess > 0 and not any(buf.endswith(HEADER_END[:n])
                                              for n in range(excess, len(HEADER_END))):
                        raise ValueError("Oversize RTSP header")
                    break
                if sep - offset > MAX_HEADER:
                    raise ValueError("Oversize RTSP header")
                header = buf[offset:sep]
                lengths = re.findall(rb"(?im)^Content-Length:[ \t]*([^\r\n]*)", header)
                size = 0
                if lengths:
                    value = lengths[0].strip()
                    if len(lengths) != 1 or not value.isdigit() or len(value) > 7:
                        raise ValueError("Invalid RTSP body length")
                    size = int(value)
                    if size > 1024 * 1024:
                        raise ValueError("Oversize RTSP body")
                end = sep + len(HEADER_END) + size
            if end > len(buf):
                break
            yield bytes(buf[offset:end])
            offset = end
        del buf[:offset]
