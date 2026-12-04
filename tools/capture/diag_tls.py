"""诊断:列出目标应用加载的 TLS 相关原生库和关键 Java 类。

  uv run tools/capture/diag_tls.py
"""

import frida

SESSION_TIMEOUT = 15

JS = r"""
Java.perform(function () {
    var out = { modules: [], classes: [] };
    Process.enumerateModules().forEach(function (m) {
        var n = m.name.toLowerCase();
        if (n.indexOf("ssl") !== -1 || n.indexOf("crypto") !== -1 || n.indexOf("cronet") !== -1 ||
            n.indexOf("flutter") !== -1 || n.indexOf("tls") !== -1 || n.indexOf("conscrypt") !== -1 ||
            n.indexOf("open") !== -1 || n.indexOf("net") !== -1) {
            out.modules.push(m.name + " (" + m.path + ")");
        }
    });
    ["okhttp3.CertificatePinner", "com.android.org.conscrypt.TrustManagerImpl",
     "org.chromium.net.CronetEngine", "io.flutter.plugin.common",
     "javax.net.ssl.SSLContext", "com.zte.ossx", "java.net.URL"].forEach(function (cls) {
        try {
            Java.use(cls);
            out.classes.push("有 " + cls);
        } catch (e) {
            out.classes.push("无 " + cls);
        }
    });
    send(out);
});
"""


def on_message(message, data):
    if message.get("type") == "send":
        payload = message["payload"]
        print("== TLS 相关原生库 ==")
        for m in payload["modules"]:
            print(" ", m)
        print("== Java 类检查 ==")
        for c in payload["classes"]:
            print(" ", c)
    else:
        print("错误:", str(message)[:300])


def main():
    import subprocess
    import os
    adb = os.path.join(os.environ["LOCALAPPDATA"], "Android", "Sdk", "platform-tools", "adb.exe")
    pid = subprocess.run([adb, "shell", "pidof", "com.zte.smarthome"],
                         capture_output=True, text=True).stdout.strip().split()[0]
    print("目标 pid:", pid)
    device = frida.get_usb_device(timeout=SESSION_TIMEOUT)
    session = device.attach(int(pid))
    script = session.create_script(JS)
    script.on("message", on_message)
    script.load()
    import time
    time.sleep(5)
    session.detach()


if __name__ == "__main__":
    main()
