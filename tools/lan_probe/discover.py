# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""在同网段找摄像头：并发扫 80/554 端口，按 Server 头识别 ZTE 的 Mini web server。

  uv run src/discover.py            # 默认扫本机所在 /24 网段
  uv run src/discover.py 192.168.50
  uv run src/discover.py 192.168.1.200   # 只测一个地址
"""

import concurrent.futures as cf
import socket
import subprocess
import sys

PORTS = (80, 554)


def local_ip():
    """用 UDP connect 拿默认路由的本机地址，不发任何包。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("223.5.5.5", 80))
        return s.getsockname()[0]
    finally:
        s.close()


def check(ip):
    open_ports = []
    for port in PORTS:
        with socket.socket() as s:
            s.settimeout(0.5)
            if s.connect_ex((ip, port)) == 0:
                open_ports.append(port)
    if not open_ports:
        return None
    server = ""
    if 80 in open_ports:
        try:
            with socket.create_connection((ip, 80), timeout=1.5) as s:
                s.sendall(f"GET / HTTP/1.0\r\nHost: {ip}\r\n\r\n".encode())
                head = s.recv(2048).decode("utf-8", "replace")
            for line in head.splitlines():
                if line.lower().startswith("server:"):
                    server = line.split(":", 1)[1].strip()
                    break
        except OSError:
            pass
    zte = "ZTE" in server.upper()
    return ip, open_ports, server, zte


def main():
    arg = sys.argv[1] if len(sys.argv) > 1 else ""
    if arg.count(".") == 3:  # 单个 IP
        targets = [arg]
    else:
        base = arg or ".".join(local_ip().split(".")[:3])
        targets = [f"{base}.{i}" for i in range(1, 255)]
        print(f"本机 {local_ip()}，扫描 {base}.1-254 的 {PORTS} ...")
    hits = []
    with cf.ThreadPoolExecutor(max_workers=128) as ex:
        for r in ex.map(check, targets):
            if r:
                hits.append(r)
    if not hits:
        print("没扫到开着 80/554 的设备。确认电脑和摄像头在同一网段。")
        return
    print()
    for ip, ports, server, zte in sorted(hits):
        mark = " ← ZTE 摄像头" if zte else ""
        print(f"{ip:16} 端口{ports}  Server: {server or '—'}{mark}")


if __name__ == "__main__":
    main()
