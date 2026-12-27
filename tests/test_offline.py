"""离线测试：不联网、不需要账号与摄像头。验证客户端请求拼装、会话读写、RTSP-over-TLS 代理与配置模板。

  uv run --with requests python -m unittest discover -s tests -v
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import bridge  # noqa: E402
import zte_client as zte  # noqa: E402


class FakeSession:
    def __init__(self, payload: dict, status_code: int = 200):
        self.payload = payload
        self.status_code = status_code
        self.calls: list[tuple] = []

    def get(self, url, *, params=None, headers=None, timeout=None):
        self.calls.append(("GET", url, params, headers))
        return self._make_resp(url)

    def post(self, url, *, params=None, json=None, headers=None, timeout=None):
        self.calls.append(("POST", url, params, json, headers))
        return self._make_resp(url)

    def _make_resp(self, url):
        resp = requests.Response()
        resp.status_code = self.status_code
        resp.url = url
        resp._content = json.dumps(self.payload).encode("utf-8")
        return resp


class ZteClientTests(unittest.TestCase):
    def test_save_and_load_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "state.json"
            sample = {
                "host": zte.DEFAULT_HOST,
                "access_token": "12345.abc.def",
                "uid": "12345",
                "clientid": "cid001",
                "oid": "OID001",
            }
            zte.save_state(sample, p)
            loaded = zte.load_state(p)
            self.assertEqual(loaded, sample)
            if os.name == "posix":
                self.assertEqual(oct(p.stat().st_mode & 0o777), "0o600")

    def test_get_stream_token_request_shape(self):
        fake = FakeSession({
            "status": "ok",
            "result": {
                "code": 0,
                "oid": "OID001",
                "stream": 11,
                "encryptmode": 0,
                "reqserver": "rtsp://vtcp-ss13-link.ztehome.com.cn:8000/test.sdp?life=300",
            },
        })
        state = {"access_token": "T1", "uid": "100", "clientid": "C1", "oid": "OID001"}
        res = zte.get_stream_token(state, quality=2, session=fake)
        self.assertEqual(res["stream"], 11)
        method, url, params, headers = fake.calls[0]
        self.assertEqual(method, "GET")
        self.assertTrue(url.endswith("/api/appgw/v1/api/v3/get-stream-token"))
        self.assertEqual(params["quality"], "2")
        self.assertEqual(params["encryptmode"], "0")
        self.assertEqual(params["oid"], "OID001")
        self.assertEqual(headers["Access-Token"], "T1")
        self.assertEqual(headers["appFrom"], "smartLife")

    def test_heartbeat_and_stop(self):
        fake = FakeSession({"status": "ok", "result": {}})
        state = {"access_token": "T1", "uid": "100", "clientid": "C1", "oid": "OID001"}
        self.assertTrue(zte.send_heartbeat(state, "OID001", first=True, session=fake))
        self.assertTrue(zte.send_heartbeat(state, "OID001", stop=True, session=fake))
        self.assertTrue(fake.calls[0][1].endswith("/streaming-notify-heartbeat"))
        self.assertEqual(fake.calls[0][3]["isFirstTime"], "1")
        self.assertTrue(fake.calls[1][1].endswith("/streaming-notify-stop"))
        self.assertEqual(fake.calls[1][3]["stop"], "1")


class BridgeTests(unittest.TestCase):
    def test_build_options_reply_preserves_cseq(self):
        hdr = b"OPTIONS rtsp://127.0.0.1:9999/test.sdp RTSP/1.0\r\nCSeq: 7\r\n\r\n"
        reply = bridge.build_options_reply(hdr)
        self.assertIn(b"RTSP/1.0 200 OK", reply)
        self.assertIn(b"CSeq: 7", reply)
        self.assertIn(b"DESCRIBE", reply)

    def test_rewrite_rtsp_header(self):
        hdr = b"DESCRIBE rtsp://127.0.0.1:54321/a.sdp?x=1 RTSP/1.0\r\nCSeq: 2\r\n\r\n"
        out = bridge.rewrite_rtsp_header(hdr, "127.0.0.1:54321", "vtcp-ss13-link.ztehome.com.cn:8000")
        self.assertIn(b"DESCRIBE rtsp://vtcp-ss13-link.ztehome.com.cn:8000/a.sdp?x=1 RTSP/1.0", out)

    def test_ffmpeg_cmd_remux_without_transcode(self):
        cmd = bridge.build_ffmpeg_cmd("ffmpeg.exe", "rtsp://127.0.0.1:9000/a.sdp")
        self.assertEqual(cmd[0], "ffmpeg.exe")
        self.assertIn("-rtsp_transport", cmd)
        self.assertIn("tcp", cmd)
        self.assertIn("-c", cmd)
        self.assertIn("copy", cmd)
        self.assertIn("mpegts", cmd)
        self.assertNotIn("-an", cmd)
        self.assertNotIn("-allowed_media_types", cmd)

        cmd_no_audio = bridge.build_ffmpeg_cmd("ffmpeg.exe", "rtsp://127.0.0.1:9000/a.sdp", no_audio=True)
        self.assertIn("-an", cmd_no_audio)
        pos = cmd_no_audio.index("-allowed_media_types")
        self.assertEqual(cmd_no_audio[pos + 1], "video")
        self.assertLess(pos, cmd_no_audio.index("-i"))

    def test_example_yaml_has_no_hardcoded_secrets(self):
        text = (ROOT / "config" / "go2rtc.example.yaml").read_text(encoding="utf-8")
        self.assertIn("${RTSP_PASS}", text)
        self.assertIn("${UV}", text)
        self.assertIn("${DIR}/src/bridge.py", text)
        self.assertIn(":8554", text)
        self.assertIn('password: "${RTSP_PASS}"', text)
        self.assertNotIn("C:/Users/", text)


if __name__ == "__main__":
    unittest.main()
