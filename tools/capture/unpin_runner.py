"""frida 注入器(attach 模式) + 看门狗：启动目标应用后附着并加载脚本；进程换号自动重新附着。

  uv run tools/capture/unpin_runner.py <脚本1.js> [脚本2.js ...]
"""

import os
import subprocess
import sys
import time

import frida

PKG = "com.zte.smarthome"


def on_message(message, data):
    if message.get("type") == "error":
        print("[脚本错误]", str(message.get("description"))[:300], flush=True)
    elif message.get("type") == "send":
        print("[脚本]", message.get("payload"), flush=True)
    elif message.get("type") == "log":
        print("[日志]", str(message.get("payload"))[:200], flush=True)


def adb(*args):
    exe = os.path.join(os.environ["LOCALAPPDATA"], "Android", "Sdk", "platform-tools", "adb.exe")
    return subprocess.run([exe, *args], capture_output=True, text=True).stdout.strip()


def app_pid():
    pids = [int(p) for p in adb("shell", "pidof", PKG).split() if p]
    return max(pids) if pids else None


def main():
    script_paths = sys.argv[1:]
    device = frida.get_usb_device(timeout=15)

    adb("shell", "am", "force-stop", PKG)
    time.sleep(2)
    adb("shell", "monkey", "-p", PKG, "-c", "android.intent.category.LAUNCHER", "1")
    time.sleep(3)

    current = None
    session = None
    while True:
        pid = app_pid()
        if pid and pid != current:
            print(f"进程 {current} -> {pid}，附着注入", flush=True)
            try:
                if session:
                    session.detach()
            except Exception:
                pass
            for attempt in range(10):
                try:
                    session = device.attach(pid)
                    break
                except Exception as e:
                    print(f"attach 重试 {attempt}: {str(e)[:100]}", flush=True)
                    time.sleep(1)
            if session is None:
                print("attach 失败，等下轮", flush=True)
                current = None
                time.sleep(3)
                continue
            for path in script_paths:
                script = session.create_script(open(path, encoding="utf-8").read())
                script.on("message", on_message)
                script.load()
                print(f"已加载 {path}", flush=True)
            current = pid
            print(f"已注入 {PKG} (pid {pid})", flush=True)
        elif not pid:
            current = None
        time.sleep(4)


if __name__ == "__main__":
    main()
