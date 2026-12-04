"""mitmdump 插件：记录所有请求的“形状”用于协议分析。账号、密码、令牌只留类型和长度。

  mitmdump -q --listen-host 127.0.0.1 --listen-port 8899 --set flow_detail=0 -s redact_addon.py

输出 capture.jsonl（本目录，已被 .gitignore 忽略）。相比 ezviz 版：
  - 记录全部 HTTP 请求（不是只有 login 类），用于发现接口面
  - tcp_message 记录裸 TCP 端点与流量大小（识别 VTM/私有流协议）
  - tls_failed_client 记录证书固定失败的 SNI
"""

import json
import re
import time
from pathlib import Path
from urllib.parse import parse_qsl

from mitmproxy import http, tcp

OUT = Path(__file__).with_name("capture.jsonl")
SAFE = {
    "content-type", "user-agent", "accept", "accept-encoding", "accept-language",
    "clienttype", "appid", "appkey", "clientversion", "osversion", "nettype",
    "clientno", "clientname", "msgtype", "encrypted", "biztype", "language",
    "lang", "platform", "terminaltype", "method", "version", "format", "v",
    "os", "channel", "action",
}


def shape(v):
    if v == "":
        return "<empty>"
    if re.fullmatch(r"\d+", v):
        kind = "digits"
    elif re.fullmatch(r"[0-9a-fA-F-]+", v):
        kind = "hex"
    elif re.fullmatch(r"[A-Za-z0-9+/=\r\n]+", v):
        kind = "base64"
    else:
        kind = "text"
    return f"<{kind} len={len(v)}>"


def clean(pairs):
    return [[k, v if k.lower() in SAFE else shape(v)] for k, v in pairs]


def mask_path(path):
    return "/".join("*" if re.search(r"\d{5,}|[0-9a-f]{16,}", s) else s for s in path.split("/"))


def write(rec):
    rec["t"] = time.strftime("%H:%M:%S")
    with OUT.open("a") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def response(flow: http.HTTPFlow):
    req = flow.request
    path = req.path.split("?")[0]
    rec = {
        "m": req.method, "host": req.pretty_host, "path": mask_path(path),
        "status": flow.response.status_code,
        "req_len": len(req.raw_content or b""), "resp_len": len(flow.response.raw_content or b""),
    }
    ct = flow.response.headers.get("content-type", "")
    if "json" in ct or "text" in ct or "xml" in ct or "urlencoded" in (req.headers.get("content-type", "") or ""):
        rec["headers"] = clean(req.headers.items(multi=True))
        rec["query"] = clean(req.query.items(multi=True))
        body = req.get_text(strict=False) or ""
        if "x-www-form-urlencoded" in (req.headers.get("content-type", "") or ""):
            rec["form"] = clean(parse_qsl(body, keep_blank_values=True))
        try:
            resp_text = flow.response.get_text()
            meta = json.loads(resp_text).get("meta") or {}
            rec["meta"] = [meta.get("code"), re.sub(r"\d{5,}", "*", str(meta.get("message")))]
        except Exception:
            pass
    write(rec)


def tls_failed_client(data):
    write({"tls_failed": data.conn.sni})


def tcp_start(message: tcp.TCPFlow):
    write({"tcp_start": f"{message.flow.client_conn.peername} -> {message.flow.server_conn.address}"})


def tcp_message(message: tcp.TCPFlow):
    d = message.message
    dir_ = "C->S" if d.from_client else "S->C"
    write({"tcp": f"{message.flow.server_conn.address}", "dir": dir_, "bytes": len(d.content),
           "head": d.content[:32].hex()})
