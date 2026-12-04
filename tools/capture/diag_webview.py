"""活体诊断 WebView:枚举实例、记录加载的 URL、拦截 SSL 错误并放行(handler.proceed)。

  uv run tools/capture/diag_webview.py   # 附着到已运行的 com.zte.smarthome
"""

import os
import subprocess
import time

import frida

JS = r"""
rpc.exports = {
    inspect: function () {
        var out = { webviews: [], activity: [] };
        Java.perform(function () {
            Java.choose('android.webkit.WebView', {
                onMatch: function (wv) {
                    try {
                        out.webviews.push(wv.getUrl() + ' | ' + wv.getVisibility());
                    } catch (e) {
                        out.webviews.push('<error ' + e + '>');
                    }
                },
                onComplete: function () {},
            });
            Java.choose('android.app.Activity', {
                onMatch: function (act) {
                    out.activity.push(act.getClass().getName());
                },
                onComplete: function () {},
            });
        });
        return out;
    },
    watch: function () {
        Java.perform(function () {
            var WebViewClient = Java.use('android.webkit.WebViewClient');
            WebViewClient.onReceivedSslError.overload(
                'android.webkit.WebView', 'android.webkit.SslErrorHandler', 'android.net.http.SslError'
            ).implementation = function (wv, handler, error) {
                send('[SSL错误被放行] url=' + wv.getUrl() + ' primaryError=' + error.getPrimaryError());
                handler.proceed();
            };
            var WebView = Java.use('android.webkit.WebView');
            WebView.loadUrl.overload('java.lang.String').implementation = function (url) {
                send('[loadUrl] ' + url);
                return this.loadUrl(url);
            };
            send('[watch] WebView 钩子已装');
        });
    },
};
"""


def on_message(message, data):
    if message.get("type") == "send":
        print(message["payload"], flush=True)
    elif message.get("type") == "error":
        print("[脚本错误]", str(message.get("description"))[:300], flush=True)


def main():
    adb = os.path.join(os.environ["LOCALAPPDATA"], "Android", "Sdk", "platform-tools", "adb.exe")
    pid = subprocess.run([adb, "shell", "pidof", "com.zte.smarthome"],
                         capture_output=True, text=True).stdout.strip().split()[0]
    print("目标 pid:", pid)
    device = frida.get_usb_device(timeout=15)
    session = device.attach(int(pid))
    script = session.create_script(JS)
    script.on("message", on_message)
    script.load()
    info = script.exports_sync.inspect()
    print("当前 Activity:", info["activity"])
    print("WebView 实例:")
    for w in info["webviews"] or ["  (无)"]:
        print(" ", w)
    script.exports_sync.watch()
    print("保持监听中,Ctrl+C 退出")
    while True:
        time.sleep(60)


if __name__ == "__main__":
    main()
