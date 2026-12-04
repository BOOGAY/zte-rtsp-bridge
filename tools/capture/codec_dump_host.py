"""MediaCodec 码流截获宿主:附着到已运行的应用,把解码器输入写成本地裸码流文件。

  uv run tools/capture/codec_dump_host.py [最长秒数=30] [输出文件=stream.raw]
"""

import base64
import os
import subprocess
import sys
import time

import frida

OUT = os.path.join(os.path.dirname(__file__), "stream.raw")
MAX_SECONDS = float(sys.argv[1]) if len(sys.argv) > 1 else 30.0

started = time.monotonic()
total = 0
frames = 0
mime = None


def on_message(message, data):
    global total, frames, mime
    payload = message.get("payload") or {}
    kind = payload.get("kind")
    if kind == "config":
        mime = payload.get("mime")
        print(f"[配置] {mime} {payload.get('width')}x{payload.get('height')}", flush=True)
    elif kind == "frame":
        b64 = payload.get("b64", "")
        raw = base64.b64decode(b64)
        with open(OUT, "ab") as f:
            f.write(raw)
        total += len(raw)
        frames += 1
        if frames % 25 == 0:
            print(f"[码流] {frames} 帧 {total/1024:.0f} KB", flush=True)
    elif kind == "err":
        print("[hook错误]", payload.get("msg", "")[:200], flush=True)
    elif message.get("type") == "error":
        print("[脚本错误]", str(message.get("description"))[:300], flush=True)


def main():
    adb = os.path.join(os.environ["LOCALAPPDATA"], "Android", "Sdk", "platform-tools", "adb.exe")
    pid = subprocess.run([adb, "shell", "pidof", "com.zte.smarthome"],
                         capture_output=True, text=True).stdout.strip().split()
    pid = int(max(pid))
    print("目标 pid:", pid)
    device = frida.get_usb_device(timeout=15)
    session = device.attach(pid)
    script = session.create_script(open(os.path.join(os.path.dirname(__file__), "mediacodec_dump.js"), encoding="utf-8").read())
    script.on("message", on_message)
    script.load()
    print(f"钩子已挂,最长截 {MAX_SECONDS}s,输出 {OUT}", flush=True)
    while time.monotonic() - started < MAX_SECONDS:
        time.sleep(1)
    print(f"结束: {frames} 帧, {total/1024:.0f} KB, mime={mime}", flush=True)


if __name__ == "__main__":
    main()
