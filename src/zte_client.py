# /// script
# requires-python = ">=3.12"
# dependencies = ["requests"]
# ///
"""中兴智慧生活（小兴看看）云端客户端：会话管理、取流地址（get-stream-token）与播放心跳。

用法:
  uv run src/zte_client.py --setup    # 交互保存 access_token / uid / clientid / oid 到 src/state.json
  uv run src/zte_client.py --check    # 验证当前会话能否正常获取云端 RTSP 地址

会话保存在 src/state.json（已 gitignore，POSIX 下权限 600）。不要提交该文件。
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import time
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parent
STATE_FILE = HERE / "state.json"
DEFAULT_HOST = "https://ossx-link.ztehome.com.cn:5443"
DEFAULT_UA = "Homecare/6.1.10.2609181101 (sdk_gphone64_x86_64;Android 15)"


def build_headers(access_token: str, user_agent: str = DEFAULT_UA) -> dict[str, str]:
    return {
        "Accept": "application/json;charset=utf-8",
        "Access-Token": access_token,
        "User-Agent": user_agent,
        "appFrom": "smartLife",
        "Content-Type": "application/json;charset=utf-8",
    }


def load_state(path: Path = STATE_FILE) -> dict:
    if not path.exists():
        raise FileNotFoundError(
            f"未找到会话文件 {path}；请先运行 `uv run src/zte_client.py --setup` 配置。"
        )
    data = json.loads(path.read_text(encoding="utf-8"))
    for key in ("access_token", "uid", "clientid"):
        if not data.get(key):
            raise ValueError(f"会话文件缺少必要字段: {key}")
    return data


def save_state(state: dict, path: Path = STATE_FILE) -> None:
    payload = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
    if os.name == "posix":
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
    else:
        path.write_text(payload, encoding="utf-8")


def get_stream_token(
    state: dict,
    oid: str | None = None,
    *,
    quality: int = 2,
    stream_type: int = 0,
    timeout: float = 15.0,
    session: requests.Session | None = None,
) -> dict:
    """调用 /api/appgw/v1/api/v3/get-stream-token 获取一次性云端 RTSP-over-TLS 地址。

    quality: 2（或 0）= 主码流（实测 SC50 为 2880x1620 HEVC + AAC）；
             1 = 子码流（实测 SC50 为 1280x720 HEVC + AAC）。
    """
    target_oid = oid or state.get("oid")
    if not target_oid:
        raise ValueError("未指定设备 oid（请传 --oid 或在 state.json 中设置默认 oid）")

    host = (state.get("host") or DEFAULT_HOST).rstrip("/")
    token = state["access_token"]
    params = {
        "access_token": token,
        "uid": str(state["uid"]),
        "loacl": "zh_CN",  # 服务端拼写如此
        "clientid": state["clientid"],
        "streamType": str(stream_type),
        "encryptmode": "0",
        "reqtype": "3",
        "oid": target_oid,
        "quality": str(quality),
    }
    client = session or requests
    r = client.get(
        f"{host}/api/appgw/v1/api/v3/get-stream-token",
        params=params,
        headers=build_headers(token, state.get("user_agent") or DEFAULT_UA),
        timeout=timeout,
    )
    r.raise_for_status()
    data = r.json()
    if data.get("status") != "ok":
        raise RuntimeError(f"get-stream-token 失败: {data}")
    result = data.get("result") or {}
    if not result.get("reqserver"):
        raise RuntimeError(f"get-stream-token 未返回 reqserver: {data}")
    return result


def send_heartbeat(
    state: dict,
    oid: str,
    *,
    first: bool = False,
    stop: bool = False,
    timeout: float = 10.0,
    session: requests.Session | None = None,
) -> bool:
    """发送流控心跳（streaming-notify-heartbeat）或停播通知（streaming-notify-stop）。"""
    host = (state.get("host") or DEFAULT_HOST).rstrip("/")
    token = state["access_token"]
    endpoint = "streaming-notify-stop" if stop else "streaming-notify-heartbeat"
    params = {
        "access_token": token,
        "clientid": state["clientid"],
        "udev": "python-zte-rtsp-bridge",
        "apptype": "3",
        "localtz": "28800",
        "locale": "en_US",
        "osname": "android",
        "_ts": str(int(time.time() * 1000)),
    }
    body: dict[str, str] = {
        "oid": oid,
        "uid": str(state["uid"]),
        "heartbeatType": "1",
        "locale": "en",
        "clientid": state["clientid"],
    }
    if stop:
        body["stop"] = "1"
    elif first:
        body["isFirstTime"] = "1"

    client = session or requests
    try:
        r = client.post(
            f"{host}/api/scpv2/appnorth/{endpoint}",
            params=params,
            json=body,
            headers=build_headers(token, state.get("user_agent") or DEFAULT_UA),
            timeout=timeout,
        )
        return r.status_code == 200 and r.json().get("status") == "ok"
    except Exception:
        return False


def interactive_setup(path: Path = STATE_FILE) -> None:
    print("配置中兴智慧生活云端会话（将写入 src/state.json，不要提交该文件）：")
    existing = {}
    if path.exists():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass

    access_token = getpass.getpass("access_token（输入时不回显，留空保留原值）: ").strip() or existing.get("access_token", "")
    uid = input(f"uid [{existing.get('uid', '')}]: ").strip() or existing.get("uid", "")
    clientid = input(f"clientid [{existing.get('clientid', '')}]: ").strip() or existing.get("clientid", "")
    oid = input(f"默认设备 oid [{existing.get('oid', '')}]: ").strip() or existing.get("oid", "")
    host = input(f"API Host [{existing.get('host', DEFAULT_HOST)}]: ").strip() or existing.get("host", DEFAULT_HOST)

    state = {
        "host": host,
        "access_token": access_token,
        "uid": uid,
        "clientid": clientid,
        "oid": oid,
    }
    save_state(state, path)
    print(f"已保存会话至 {path}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="中兴智慧生活云端会话管理")
    parser.add_argument("--setup", action="store_true", help="交互配置并保存 src/state.json")
    parser.add_argument("--check", action="store_true", help="验证会话并测试获取流地址")
    parser.add_argument("--oid", default=None, help="指定设备 oid（覆盖 state.json 默认值）")
    parser.add_argument("--sub", action="store_true", help="测试子码流（quality=1）")
    args = parser.parse_args(argv)

    if args.setup:
        interactive_setup()
        return 0

    state = load_state()
    if args.check or not args.setup:
        quality = 1 if args.sub else 2
        res = get_stream_token(state, oid=args.oid, quality=quality)
        url = res["reqserver"]
        redacted = url.split("crypt=")[0] + "crypt=***" if "crypt=" in url else url
        print(f"OK: oid={res.get('oid')} stream={res.get('stream')} encryptmode={res.get('encryptmode')}")
        print(f"URL: {redacted}")
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
