# /// script
# requires-python = ">=3.12"
# dependencies = ["requests"]
# ///
"""中兴小兴看看摄像头（含 SC50 这类中兴方案机型）的本机 Web API：取带一次性 token 的 RTSP 地址。

抓包依据是小兴看看 Memo 的公开分析（见 使用说明.md 来源），SC50 固件未实测，接口名可能不同：
  GET http://<ip>/common_page/GetVideoURL_lua.lua?codecType=1&_<毫秒时间戳>
  Cookie: CurStreamID=<流编号>
  响应 XML：<ParaName>webURL</ParaName><ParaValue>rtsp://<ip>:554/live/ch00_0?token=xxx</ParaValue>
token 一次性，每次播放前都要重新取。

登录：不同固件的登录接口可能不同。稳妥做法是浏览器登录管理页后，把 Cookie 头整串复制进
cam.json 的 "cookie" 字段；"username/password" 的自动登录等 probe.py 探测出接口后再补。
"""

import re
import time

import requests

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"


def get_video_url(host, cookie=None, stream=1, codec=1, timeout=8):
    """向摄像头要一个一次性取流地址。stream: 1=主码流, 2=子码流。"""
    url = f"http://{host}/common_page/GetVideoURL_lua.lua?codecType={codec}&_={int(time.time() * 1000)}"
    headers = {
        "Referer": f"http://{host}/",
        "User-Agent": UA,
        "Cookie": f"CurStreamID={stream}" + (f"; {cookie}" if cookie else ""),
    }
    r = requests.get(url, headers=headers, timeout=timeout)
    r.raise_for_status()
    m = re.search(r"<ParaName>webURL</ParaName>\s*<ParaValue>(.*?)</ParaValue>", r.text, re.S)
    if not m:
        raise RuntimeError(f"响应里没有 webURL（多半是没登录或接口名不同）：{r.text[:200]!r}")
    return m.group(1).strip()


if __name__ == "__main__":
    import argparse
    import json
    from pathlib import Path

    p = argparse.ArgumentParser(description="手动测试：取一次取流地址并打印")
    p.add_argument("--host", required=True, help="摄像头 IP")
    p.add_argument("--cookie", default="", help="浏览器登录后的 Cookie（可选）")
    p.add_argument("--stream", type=int, default=1)
    args = p.parse_args()
    print(get_video_url(args.host, cookie=args.cookie or None, stream=args.stream))
