# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""TCP 全端口扫描（诊断用）：找一个局域网主机上还开着哪些端口。

  uv run src/portscan.py 192.168.1.70            # 全范围 1-65535
  uv run src/portscan.py 192.168.1.70 1 20000    # 指定范围
"""

import concurrent.futures as cf
import socket
import sys
import time


def check(ip, port, timeout):
    with socket.socket() as s:
        s.settimeout(timeout)
        return port if s.connect_ex((ip, port)) == 0 else None


def main():
    ip = sys.argv[1]
    lo = int(sys.argv[2]) if len(sys.argv) > 2 else 1
    hi = int(sys.argv[3]) if len(sys.argv) > 3 else 65535
    started = time.monotonic()
    open_ports = []
    workers = 512
    with cf.ThreadPoolExecutor(workers) as ex:
        futs = (ex.submit(check, ip, p, 1.0) for p in range(lo, hi + 1))
        for i, f in enumerate(cf.as_completed(futs), 1):
            if f.result():
                open_ports.append(f.result())
                print(f"开放: {f.result()}", flush=True)
            if i % 8000 == 0:
                print(f"... {i}/{hi - lo + 1} ({time.monotonic() - started:.0f}s)", flush=True)
    print(f"完成 {hi - lo + 1} 个端口，开放: {sorted(open_ports) or '无'}，用时 {time.monotonic() - started:.0f}s")


if __name__ == "__main__":
    main()
