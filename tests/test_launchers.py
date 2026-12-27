"""Offline startup tests using disposable installation trees and a fake go2rtc."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
BASH = shutil.which("bash") if os.name != "nt" else shutil.which(
    "bash.exe", path=str(Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Git/bin"))


def install(root):
    for name in ("bin", "src", "config", "deploy"):
        (root / name).mkdir(parents=True)
    (root / "src/state.json").write_text("{}", encoding="utf-8")
    (root / "config/go2rtc.example.yaml").write_text("streams: {}\n", encoding="utf-8")
    (root / "rtsp_pass.txt").write_bytes(b"fixture\r\n")
    script = ROOT / "deploy/start.sh"
    shutil.copyfile(script, root / "deploy/start.sh")
    binary = root / "bin/go2rtc"
    binary.write_text(
        '#!/bin/bash\nset -eu\n[ "$1" = "-config" ] && [ -f "$2" ] || exit 17\n'
        '[ "$DIR" = "$PWD" ] || exit 18\n'
        'echo started >invoked\n[ "$RTSP_PASS" = fixture ] || exit 19\nexit 0\n',
        encoding="ascii", newline="\n")
    binary.chmod(0o755)


@unittest.skipUnless(BASH, "requires Bash or Git Bash")
class BashLauncherTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "active"
        install(self.root)
        # Keep the user's installed uv out of PATH even under /usr/bin.
        helpers = Path(folder.name) / "helpers"
        helpers.mkdir()
        for binary in ("dirname", "cp"):
            script = helpers / binary
            script.write_bytes(f'#!/bin/bash\nPATH=/usr/bin:/bin exec {binary} "$@"\n'.encode())
            script.chmod(0o755)
        self.base = subprocess.check_output(
            [BASH, "--noprofile", "--norc", "-c", "pwd -P"], cwd=folder.name, text=True).strip()
        if any(c.isspace() for c in self.base):
            self.skipTest("go2rtc requires a whitespace-free test directory")

    def launch(self, tools="tools", *, missing=False):
        if not missing:
            uv = self.root.parent / tools / "uv"
            uv.parent.mkdir(exist_ok=True)
            uv.write_bytes(b"#!/bin/bash\nexit 18\n")
            uv.chmod(0o755)
        # Put a second installation on CDPATH to catch accidental directory changes.
        env = {k: v for k, v in os.environ.items() if k not in ("RTSP_PASS", "BASH_ENV", "CDPATH", "UV")}
        env.update(FIXTURE_HOME=self.base, FIXTURE_TOOLS=tools)
        return subprocess.run([BASH, "--noprofile", "--norc", "-c",
            'export HOME="$FIXTURE_HOME" CDPATH="$FIXTURE_HOME/other" '
            'PATH="$FIXTURE_HOME/$FIXTURE_TOOLS:$FIXTURE_HOME/helpers"; '
            'exec /bin/bash deploy/start.sh'],
            env=env, cwd=self.root, capture_output=True, timeout=10)

    def test_uses_own_tree_regardless_of_cdpath(self):
        other = self.root.parent / "other"
        install(other)
        result = self.launch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / "invoked").is_file())
        self.assertFalse((other / "invoked").exists())
        self.assertFalse((other / "config/go2rtc.yaml").exists())

    def test_rejects_non_single_line_password_before_start(self):
        for password in (b"foo\nbar\n", b"foo\rbar", b" \t \r\n"):
            with self.subTest(password=password):
                (self.root / "invoked").unlink(missing_ok=True)
                (self.root / "rtsp_pass.txt").write_bytes(password)
                self.assertNotEqual(self.launch().returncode, 0)
                self.assertFalse((self.root / "invoked").exists())

    def test_rejects_uv_path_with_spaces(self):
        self.assertNotEqual(self.launch(tools="my tools").returncode, 0)
        self.assertFalse((self.root / "invoked").exists())

    def test_missing_uv_fails_before_go2rtc_starts(self):
        self.assertNotEqual(self.launch(missing=True).returncode, 0)
        self.assertFalse((self.root / "invoked").exists())

    def test_reads_password_with_windows_line_ending(self):
        result = self.launch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(b"fixture", result.stdout + result.stderr)
        self.assertTrue((self.root / "invoked").is_file())

    def test_preserves_config_created_before_copy_and_prefers_env_file(self):
        (self.root / "rtsp_pass.txt").write_bytes(b"stale")
        (self.root / "rtsp.env").write_bytes(b"RTSP_PASS='fixture'\n")
        copy = self.root.parent / "helpers/cp"
        copy.write_bytes(b'#!/bin/bash\necho edited >config/go2rtc.yaml\nPATH=/usr/bin:/bin exec cp "$@"\n')
        result = self.launch()
        self.assertEqual((self.root / "config/go2rtc.yaml").read_bytes(), b"edited\n")
        # cp -n may report a prevented overwrite as an error. Restart safely.
        if result.returncode:
            self.assertFalse((self.root / "invoked").exists())
            result = self.launch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / "invoked").exists())
