"""Session persistence and redacted CLI checks. No live account or network."""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import bridge  # noqa: E402
import zte_client as zte  # noqa: E402


class SessionIOTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "state.json"
        self.state = {"uid": 123, "access_token": "private-token", "clientid": "private-client",
                      "oid": "private-device", "user_agent": "custom"}
        zte.save_state(self.state, self.path)
        self.original = self.path.read_bytes()

    def assert_untouched(self):
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.assertEqual(self.original, self.path.read_bytes())

    def test_disk_failure_or_interrupt_never_truncates_original(self):
        for op, error in [("fsync", OSError("disk full")), ("replace", PermissionError()),
                          ("replace", KeyboardInterrupt())]:
            with self.subTest(op=op, error=type(error)), patch.object(os, op, side_effect=error):
                with self.assertRaises(type(error)):
                    zte.save_state({**self.state, "uid": 456}, self.path)
                self.assert_untouched()

    def test_invalid_fields_do_not_replace_session(self):
        for changes in [{"uid": " "}, {"uid": True}, {"clientid": []}, {"access_token": ""},
                        {"host": 7}, {"access_token": "line\nbreak"}]:
            with self.subTest(field=next(iter(changes))), self.assertRaises(ValueError):
                zte.save_state({**self.state, **changes}, self.path)
            self.assert_untouched()

    def test_legacy_numeric_ids_and_utf8_bom_are_readable(self):
        state = {**self.state, "oid": 12345, "clientid": 999}
        self.path.write_text(json.dumps(state), encoding="utf-8-sig")
        self.assertEqual(zte.load_state(self.path), state)

    def test_setup_detects_another_edit_and_preserves_it(self):
        newer = {**self.state, "uid": 456}

        def change(_):
            zte.save_state(newer, self.path)
            return ""

        with patch.object(zte.getpass, "getpass", side_effect=change), \
             patch("builtins.input", return_value=""), redirect_stdout(io.StringIO()):
            with self.assertRaises(zte.StateError):
                zte.interactive_setup(self.path)
        self.assertEqual(zte.load_state(self.path), newer)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_empty_explicit_device_cannot_silently_select_the_default(self):
        for command in (bridge.main, zte.main):
            for value in ("", "  ", "\t", "private-id\nother"):
                with self.subTest(command=command.__module__, value=value), \
                     patch.object(zte, "load_state", return_value={"oid": "default"}) as load, \
                     patch.object(zte, "get_stream_token") as fetch, patch.object(bridge, "run_session", return_value=0), \
                     redirect_stderr(io.StringIO()) as err, redirect_stdout(io.StringIO()):
                    with self.assertRaises(SystemExit) as caught:
                        command(["--oid", value])
                    self.assertEqual(caught.exception.code, 2)
                    self.assertNotIn("private-id", err.getvalue())
                    load.assert_not_called()
                    fetch.assert_not_called()

    def test_argument_errors_do_not_echo_values(self):
        for command in (bridge.main, zte.main):
            with redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as caught:
                command(["--odi", "private-id"])
            self.assertEqual(caught.exception.code, 2)
            self.assertNotIn("private-", err.getvalue())

    def test_transport_failures_only_report_the_category(self):
        for failure in (requests.Timeout, requests.ConnectionError, requests.exceptions.InvalidURL):
            with patch.object(zte.requests, "get", side_effect=failure("private-query")), \
                 redirect_stderr(io.StringIO()) as err:
                self.assertEqual(zte.main(["--check", "--state", str(self.path)]), 1)
            self.assertNotIn("private-", err.getvalue())
            self.assertTrue(err.getvalue())

    def test_blank_setup_keeps_extensions_and_does_not_echo_identifiers(self):
        prompts = []
        with patch.object(zte.getpass, "getpass", return_value=""), \
             patch("builtins.input", side_effect=lambda prompt: prompts.append(prompt) or ""), \
             redirect_stdout(io.StringIO()):
            zte.interactive_setup(self.path)
        self.assertNotIn("private-", "".join(prompts))
        self.assertNotIn("123", "".join(prompts))
        self.assertEqual(len(prompts), 4, "valid optional fields need no extra prompts")
        self.assertEqual(zte.load_state(self.path)["user_agent"], "custom")

    def test_setup_can_repair_an_invalid_optional_agent_without_losing_extensions(self):
        state = {**self.state, "user_agent": 7, "extra": {"备注": "保留"}}
        self.path.write_text(json.dumps(state), encoding="utf-8")
        def supply(prompt):
            return "valid" if "user_agent" in prompt else ""
        with patch.object(zte.getpass, "getpass", return_value=""), \
             patch("builtins.input", side_effect=supply), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(zte.main(["--setup", "--state", str(self.path)]), 0)
        saved = zte.load_state(self.path)
        self.assertEqual(saved["user_agent"], "valid")
        self.assertEqual(saved["extra"], state["extra"])

    def test_ambiguous_or_unserializable_configuration_is_rejected_before_prompt(self):
        for fragment in (b'"uid":456', b'"extra":{"private-field":1,"private-field":2}',
                         b'"extra":NaN', b'"extra":1e999', b'"extra":"\\ud800"'):
            raw = self.original.rstrip()[:-1] + b"," + fragment + b"}"
            self.path.write_bytes(raw)
            with self.subTest(fragment=fragment), patch.object(zte.getpass, "getpass", return_value="") as prompt, \
                 patch("builtins.input", return_value=""), redirect_stdout(io.StringIO()), \
                 redirect_stderr(io.StringIO()) as err:
                self.assertEqual(zte.main(["--setup", "--state", str(self.path)]), 1)
                prompt.assert_not_called()
                self.assertNotIn("private-", err.getvalue())
                self.assertEqual(self.path.read_bytes(), raw)

    def test_setup_preserves_a_damaged_file(self):
        for broken in [b"null", b"{", b"\xff"]:
            self.path.write_bytes(broken)
            with patch.object(zte.getpass, "getpass", return_value="") as prompt, \
                 patch("builtins.input", return_value=""), redirect_stdout(io.StringIO()):
                with self.assertRaises(ValueError):
                    zte.interactive_setup(self.path)
            prompt.assert_not_called()
            self.assertEqual(self.path.read_bytes(), broken)

    def test_check_never_prints_account_stream_fields_or_urls(self):
        for query in ("?sig=private-query&crypt=private-tail", "?CRYPT=private-tail", ""):
            result = {"oid": "private-id", "stream": "private-stream", "encryptmode": "private-mode",
                      "reqserver": "rtsp://private-host.invalid/private-path" + query}
            with patch.object(zte, "load_state", return_value=self.state), \
                 patch.object(zte, "get_stream_token", return_value=result), \
                 redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                self.assertEqual(zte.main(["--check"]), 0)
            self.assertIn("OK", out.getvalue())
            self.assertNotIn("private-", out.getvalue() + err.getvalue())

    def test_http_and_api_errors_do_not_expose_response_or_request(self):
        for status, body in [(403, {}), (200, ["private-data"]), (200, {"message": "private-data"}),
                             (200, {"status": "ok", "result": {"device": "private-id"}}),
                             (200, {"status": "ok", "result": {"reqserver": "private-data"}})]:
            response = requests.Response()
            response.status_code = status
            response.url = "https://unit.invalid/?key=private-token"
            response._content = json.dumps(body).encode()
            with patch.object(zte, "load_state", return_value=self.state), \
                 patch.object(zte.requests, "get", return_value=response), \
                 redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                self.assertEqual(zte.main(["--check"]), 1)
            self.assertEqual(out.getvalue(), "")
            self.assertTrue(err.getvalue())
            self.assertNotIn("private-", err.getvalue())

    def test_corrupt_session_is_an_actionable_cli_error_without_traceback(self):
        self.path.write_bytes(b"private-damaged")
        for command in [bridge.main, zte.main]:
            with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err, \
                 patch.object(zte.requests, "get", side_effect=AssertionError("unexpected network")):
                self.assertEqual(command(["--state", str(self.path)]), 1)
            self.assertEqual(out.getvalue(), "")
            self.assertIn("会话", err.getvalue())
            self.assertNotIn("private-", err.getvalue())
            self.assertNotIn("Traceback", err.getvalue())
