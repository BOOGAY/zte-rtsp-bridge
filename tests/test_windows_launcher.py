"""Exercise two first-run prompts without starting a real service."""
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path


SOURCE = Path(__file__).resolve().parents[1] / "deploy/start.ps1"
POWERSHELL = shutil.which("powershell.exe")
CSC = Path(os.environ.get("SystemRoot", "C:/Windows")) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
PROMPT = r"""
param([string]$Id)
$ErrorActionPreference = 'Stop'
$env:Path = "$PSScriptRoot\bin;$env:Path"
function Read-FixturePassword {
    param([string]$Prompt, [switch]$AsSecureString)
    if (-not $AsSecureString) { throw 'expected secure input' }
    [IO.File]::WriteAllText("$PSScriptRoot\prompt$Id", 'ready')
    $limit = [DateTime]::UtcNow.AddSeconds(15)
    while ($Id -eq '1' -and -not (Test-Path -LiteralPath "$PSScriptRoot\release")) {
        if ([DateTime]::UtcNow -gt $limit) { throw 'fixture timed out' }
        Start-Sleep -Milliseconds 30
    }
    [Net.NetworkCredential]::new('', "fixture$Id").SecurePassword
}
Set-Alias -Name Read-Host -Value Read-FixturePassword -Scope Script
& "$PSScriptRoot\deploy\start.ps1" -Foreground
"""
DUMMY = """
class Dummy {
    static int Main() {
        System.IO.File.AppendAllText("invoked", "started\\n");
        return System.Environment.GetEnvironmentVariable("RTSP_PASS") == "fixture1" ? 0 : 17;
    }
}
"""


@unittest.skipUnless(os.name == "nt" and POWERSHELL and CSC.is_file(), "Windows PowerShell and .NET compiler")
class WindowsLauncherTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        if any(c.isspace() for c in folder.name):
            self.skipTest("go2rtc requires a whitespace-free test directory")
        for item in ("deploy", "src", "bin", "config"):
            (self.root / item).mkdir()
        shutil.copyfile(SOURCE, self.root / "deploy/start.ps1")
        (self.root / "config/go2rtc.example.yaml").write_text("streams: {}\n", encoding="ascii")
        (self.root / "src/state.json").write_text("{}", encoding="ascii")
        (self.root / "fixture.ps1").write_text(PROMPT, encoding="ascii")
        (self.root / "fake.cs").write_text(DUMMY, encoding="ascii")
        subprocess.run([CSC, "/nologo", "/out:bin/go2rtc.exe", "fake.cs"], cwd=self.root,
                       check=True, capture_output=True, timeout=10)
        shutil.copyfile(self.root / "bin/go2rtc.exe", self.root / "bin/uv.exe")
        self.password = self.root / "rtsp_pass.txt"
        self.invoked = self.root / "invoked"
        self.cmd = [POWERSHELL, "-NoProfile", "-NonInteractive", "-File", "fixture.ps1"]

    def during_prompt(self, action):
        with subprocess.Popen([*self.cmd, "1"], cwd=self.root, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as first:
            try:
                deadline = time.monotonic() + 8
                while not (self.root / "prompt1").exists():
                    if first.poll() is not None or time.monotonic() >= deadline:
                        self.fail("first launcher did not reach password prompt")
                    time.sleep(0.03)
                action()
            finally:
                (self.root / "release").touch()
                out, err = first.communicate(timeout=10)
        self.assertNotIn(b"fixture1", out + err)
        self.output = (out + err).decode("mbcs", errors="replace")
        return first.returncode

    def test_first_start_saves_and_uses_the_prompted_password(self):
        self.assertEqual(self.during_prompt(lambda: None), 0, self.output)
        self.assertEqual(self.password.read_bytes(), b"fixture1")
        self.assertEqual(self.invoked.read_text(), "started\n")

    def test_second_launcher_cannot_open_another_prompt(self):
        def concurrent_start():
            result = subprocess.run([*self.cmd, "2"], cwd=self.root, timeout=8, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((self.root / "prompt2").exists())
            self.assertFalse(self.invoked.exists())

        self.assertEqual(self.during_prompt(concurrent_start), 0)
        self.assertEqual(self.invoked.read_text(), "started\n")
        self.assertEqual(self.password.read_bytes(), b"fixture1")

    def test_external_password_created_during_prompt_is_preserved_and_start_is_cancelled(self):
        result = self.during_prompt(lambda: self.password.write_bytes(b"other"))
        self.assertEqual(self.password.read_bytes(), b"other")
        self.assertNotEqual(result, 0)
        self.assertFalse(self.invoked.exists())
        self.assertEqual(list(self.root.glob(".rtsp-pass-*.tmp")), [])
