# /// script
# requires-python = ">=3.12"
# dependencies = ["requests"]
# ///
"""探测一台摄像头的 Web 接口，确认取流这条链路通不通、缺什么。

  uv run src/probe.py <摄像头IP> [--cookie "浏览器登录后的Cookie串"]

检查：首页特征、页面里引用的所有 *_lua.lua 接口名、GetVideoURL 免登录/带 Cookie 是否返回 webURL。
输出会告诉你下一步该配什么（Cookie / 账密登录 / 换接口名）。
"""

import argparse
import re
import sys

import requests

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"


def get(host, path, cookie="", timeout=6):
    headers = {"User-Agent": UA, "Referer": f"http://{host}/"}
    if cookie:
        headers["Cookie"] = cookie
    try:
        r = requests.get(f"http://{host}{path}", headers=headers, timeout=timeout)
        return r.status_code, r.text, dict(r.headers)
    except requests.RequestException as e:
        return None, f"{type(e).__name__}: {e}", {}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("host")
    p.add_argument("--cookie", default="")
    args = p.parse_args()
    host, cookie = args.host, args.cookie

    print(f"== {host} 首页 ==")
    code, body, headers = get(host, "/")
    print(f"HTTP {code}  Server: {headers.get('Server', '—')}")
    if code != 200:
        print(body[:300])
        return
    title = re.search(r"<title>(.*?)</title>", body, re.S | re.I)
    print(f"title: {title.group(1).strip() if title else '—'}")

    luas = sorted(set(re.findall(r"[\w./]*_lua\.lua", body)))
    for m in re.finditer(r"""['"]([^'"]+\.js)['"]""", body):
        js_code, js_body, _ = get(host, m.group(1) if m.group(1).startswith("/") else "/" + m.group(1))
        if js_code == 200:
            luas |= set(re.findall(r"[\w./]*_lua\.lua", js_body))
    print("页面引用的 lua 接口：")
    for name in luas[:40]:
        print(f"  {name}")

    for label, ck in (("不带 Cookie", ""), (f"带 {cookie[:30] if cookie else 'CurStreamID=1'}", cookie or "CurStreamID=1")):
        print(f"\n== GetVideoURL {label} ==")
        code, body, _ = get(host, "/common_page/GetVideoURL_lua.lua?codecType=1&_=0", cookie=ck)
        print(f"HTTP {code}")
        m = re.search(r"<ParaName>webURL</ParaName>\s*<ParaValue>(.*?)</ParaValue>", body, re.S)
        if m:
            print(f"✅ 拿到取流地址: {m.group(1).strip()}")
        else:
            print(f"没有 webURL，响应开头: {body[:200]!r}")


if __name__ == "__main__":
    main()
