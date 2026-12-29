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
import tempfile
import time
from pathlib import Path

import requests

if __package__:
    from .rtsp_protocol import Endpoint
else:
    from rtsp_protocol import Endpoint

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


class StateError(ValueError):
    """A configuration diagnostic that never includes a field value."""


class StreamError(RuntimeError):
    """A safe diagnostic for a failed cloud request."""


class CliParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # argparse may include arbitrary values (including a mistyped --oid).
        self.print_usage(sys.stderr)
        self.exit(2, "命令行参数无效，请运行 --help 检查参数名和类型。\n")


def _unique_fields(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise StateError("会话文件含重复字段，请先检查原文件。")
    return result


def _encode_state(data: dict) -> bytes:
    try:
        return (json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()
    except (ValueError, TypeError, RecursionError):
        raise StateError("会话内容无法保存为 UTF-8 JSON，请检查数值和字符。") from None


def _decode_state(raw: bytes) -> dict:
    try:
        data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_fields)
    except StateError:
        raise
    except (ValueError, RecursionError):
        raise StateError("会话文件不是有效的 UTF-8 JSON，请先检查原文件。") from None
    if not isinstance(data, dict):
        raise StateError("会话文件应为 JSON 对象，请先检查原文件。")
    # Check extension data too, before setup prompts or rewrites the file.
    _encode_state(data)
    return data


def _valid_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and not any(c in value for c in "\r\n\0")


def device_argument(value: str) -> str:
    if not _valid_text(value):
        raise argparse.ArgumentTypeError("设备 oid 不可为空或包含换行")
    return value.strip()


def _validate_state(data: dict) -> None:
    if not isinstance(data, dict):
        raise StateError("会话配置应为 JSON 对象。")
    for key in ("access_token", "uid", "clientid", "oid", "host", "user_agent"):
        value = data.get(key)
        if key in ("host", "oid", "user_agent") and value in ("", None):
            continue
        if key in ("uid", "oid", "clientid") and type(value) is int and value > 0:
            continue
        if not _valid_text(value):
            raise StateError(f"会话字段 {key} 缺失或格式无效，请通过 --setup 检查。")


def load_state(path: Path = STATE_FILE) -> dict:
    data = _decode_state(path.read_bytes())
    _validate_state(data)
    return data


def state_error_message(exc: Exception) -> str:
    if isinstance(exc, StateError):
        return str(exc)
    if isinstance(exc, FileNotFoundError):
        return "未找到会话文件或其目录，请检查 --state 并使用 --setup 配置。"
    return "无法读写会话文件，请检查文件权限和磁盘空间。"


def _current_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def save_state(state: dict, path: Path = STATE_FILE) -> None:
    _save_checked(state, path, _current_bytes(path))


def _save_checked(state: dict, path: Path, original: bytes | None) -> None:
    _validate_state(state)
    payload = _encode_state(state)
    # Never truncate the working session. A sibling temporary file also keeps
    # os.replace on the same filesystem and uses private permissions on POSIX.
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".zte-state-", suffix=".tmp",
                                     delete=True, delete_on_close=False) as tmp:
        tmp.write(payload)
        tmp.flush()
        os.fsync(tmp.fileno())
        tmp.close()
        if path.is_symlink() or _current_bytes(path) != original:
            raise StateError("会话文件是链接或已被其他程序修改，未覆盖。请检查后重试。")
        os.replace(tmp.name, path)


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
    target_oid = state.get("oid") if oid is None else oid
    if not target_oid or (isinstance(target_oid, str) and not _valid_text(target_oid)):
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
    try:
        r = client.get(
            f"{host}/api/appgw/v1/api/v3/get-stream-token",
            params=params,
            headers=build_headers(token, state.get("user_agent") or DEFAULT_UA),
            timeout=timeout,
        )
        r.raise_for_status()
    except requests.HTTPError as exc:
        code = exc.response.status_code if exc.response is not None else None
        detail = f" (HTTP {code})" if type(code) is int and 100 <= code <= 599 else ""
        raise StreamError("云端拒绝了取流请求" + detail) from None
    except requests.Timeout:
        raise StreamError("取流请求超时，请检查网络。") from None
    except (requests.RequestException, ValueError):
        raise StreamError("无法连接取流服务，请检查网络及会话配置。") from None
    try:
        data = r.json()
    except (ValueError, RecursionError):
        raise StreamError("云端响应不是有效的 JSON。") from None
    if not isinstance(data, dict) or data.get("status") != "ok":
        raise StreamError("云端取流请求未成功，请检查会话及设备状态。")
    result = data.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("reqserver"), str):
        raise StreamError("云端未返回取流地址。")
    try:
        Endpoint(result["reqserver"])
    except ValueError:
        raise StreamError("云端取流地址格式无效。") from None
    return result


def send_heartbeat(
    state: dict,
    oid: str,
    *,
    first: bool = False,
    stop: bool = False,
    timeout: float = 10.0,
    session: requests.Session | None = None,
    headers_only: bool = False,
) -> bool:
    """Send a heartbeat or stop. headers_only checks HTTP status, not JSON confirmation."""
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
            # Never replay a background POST at another endpoint after shutdown.
            **({"stream": True, "allow_redirects": False} if headers_only else {}),
        )
        if headers_only:
            # A trickling body can outlive a requests inactivity timeout.
            r.close()
            return r.status_code == 200
        return r.status_code == 200 and r.json().get("status") == "ok"
    except Exception:
        return False


def interactive_setup(path: Path = STATE_FILE) -> None:
    original = _current_bytes(path)
    existing = _decode_state(original) if original is not None else {}
    print("配置中兴智慧生活云端会话。留空保留已有值，不要提交会话文件。")

    access_token = getpass.getpass("access_token（输入时不回显，留空保留原值）: ").strip() or existing.get("access_token", "")
    uid = input("uid: ").strip() or existing.get("uid", "")
    clientid = input("clientid: ").strip() or existing.get("clientid", "")
    oid = input("默认设备 oid: ").strip() or existing.get("oid", "")
    host = input("API Host（首次留空使用默认服务）: ").strip() or existing.get("host", DEFAULT_HOST)

    state = {
        **existing,
        "host": host,
        "access_token": access_token,
        "uid": uid,
        "clientid": clientid,
        "oid": oid,
    }
    agent = existing.get("user_agent")
    if agent not in ("", None) and not _valid_text(agent):
        state["user_agent"] = input("user_agent 格式无效，请重新输入（留空保留原值）: ").strip() or agent
    _save_checked(state, path, original)
    print("会话已保存。")


def main(argv: list[str] | None = None) -> int:
    parser = CliParser(description="中兴智慧生活云端会话管理", allow_abbrev=False)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--setup", action="store_true", help="交互配置并保存会话")
    action.add_argument("--check", action="store_true", help="验证会话并测试获取流地址")
    parser.add_argument("--state", type=Path, default=STATE_FILE, help="会话文件路径（默认 src/state.json）")
    parser.add_argument("--oid", type=device_argument, help="指定设备 oid（覆盖 state.json 默认值）")
    parser.add_argument("--sub", action="store_true", help="测试子码流（quality=1）")
    args = parser.parse_args(argv)

    try:
        if args.setup:
            interactive_setup(args.state)
            return 0
        state = load_state(args.state)
        if not (args.oid or state.get("oid")):
            raise StateError("会话中没有默认设备，请用 --oid 指定设备。")
        get_stream_token(state, oid=args.oid, quality=1 if args.sub else 2)
    except (KeyboardInterrupt, EOFError):
        print("操作已取消。", file=sys.stderr)
        return 130
    except StreamError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        print(state_error_message(exc), file=sys.stderr)
        return 1
    stream = "子码流" if args.sub else "主码流"
    print(f"OK: {stream}地址已获取并通过格式检查，未拉取音视频。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
