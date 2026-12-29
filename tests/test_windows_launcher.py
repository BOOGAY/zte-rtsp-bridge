"""Exercise first-run prompts and background restarts with a synthetic process."""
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
        System.IO.File.WriteAllText("selected-uv", System.Environment.GetEnvironmentVariable("UV"));
        System.Console.WriteLine("diagnostic output");
        System.Console.Error.WriteLine("diagnostic error");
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

    def failed_restart(self, *options):
        self.password.write_bytes(b"fixture1")
        env = dict(os.environ, PATH=str(self.root / "bin") + os.pathsep + os.environ["PATH"])
        result = subprocess.run([*self.cmd[:-1], "deploy/start.ps1", *options], cwd=self.root, env=env,
                                capture_output=True, timeout=10)
        # Even a clean immediate exit is a failed background launch.
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn(b"fixture1", result.stdout + result.stderr)
        self.assertTrue(self.invoked.is_file())
        return result

    def test_only_first_uv_executable_on_path_reaches_go2rtc(self):
        self.password.write_bytes(b"fixture1")
        first = self.root / "另一个工具"
        first.mkdir()
        shutil.copyfile(self.root / "bin/uv.exe", first / "uv.exe")
        for shell in dict.fromkeys(filter(None, (POWERSHELL, shutil.which("pwsh.exe")))):
            for preferred, secondary in ((first, self.root / "bin"), (self.root / "bin", first)):
                with self.subTest(shell=shell, preferred=preferred):
                    marker = self.root / "selected-uv"
                    marker.unlink(missing_ok=True)
                    env = dict(os.environ, PATH=os.pathsep.join((str(preferred), str(secondary), os.environ["PATH"])))
                    result = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-File", "deploy/start.ps1",
                                             "-Foreground"], cwd=self.root, env=env, capture_output=True, timeout=10)
                    self.assertEqual(result.returncode, 0)
                    selected = marker.read_text(encoding="utf-8-sig")
                    self.assertNotIn(" ", selected, "expected one executable, not a list of matches")
                    self.assertTrue((preferred / "uv.exe").samefile(selected))

    def test_background_diagnostics_keep_one_previous_nonempty_log_per_stream(self):
        logs = self.root / "logs"
        logs.mkdir()
        (logs / "go2rtc.log").write_bytes(b"old output")
        (logs / "go2rtc_err.log").write_bytes(b"old error")
        self.failed_restart()
        previous_out = logs / "go2rtc.previous.log"
        previous_err = logs / "go2rtc_err.previous.log"
        self.assertEqual(previous_out.read_bytes(), b"old output")
        self.assertEqual(previous_err.read_bytes(), b"old error")
        self.assertIn(b"diagnostic output", (logs / "go2rtc.log").read_bytes())
        self.assertIn(b"diagnostic error", (logs / "go2rtc_err.log").read_bytes())
        (logs / "go2rtc.log").write_bytes(b"")
        self.failed_restart()
        self.assertEqual(previous_out.read_bytes(), b"old output")
        self.assertIn(b"diagnostic error", previous_err.read_bytes())
        self.assertEqual(len(list(logs.iterdir())), 4)
        self.assertEqual(self.invoked.read_text(), "started\nstarted\n")

    def test_custom_file_permissions_are_not_replaced_by_directory_inheritance(self):
        logs = self.root / "logs"
        logs.mkdir()
        current = logs / "go2rtc.log"
        current.write_bytes(b"restricted diagnostic")
        permissions = self.cmd[:-2] + ["-Command"]
        protected = subprocess.run([*permissions, r"""
            $ErrorActionPreference = 'Stop'
            $log = [IO.FileInfo]::new('logs\go2rtc.log')
            $acl = $log.GetAccessControl()
            $acl.SetAccessRuleProtection($true, $true)
            $log.SetAccessControl($acl)
            if (-not $log.GetAccessControl().AreAccessRulesProtected) { exit 2 }
        """], cwd=self.root, capture_output=True, timeout=8)
        self.assertEqual(protected.returncode, 0, protected.stderr.decode("mbcs", errors="replace"))
        self.failed_restart()
        result = subprocess.run([*permissions, r"""
            [IO.FileInfo]::new('logs\go2rtc.log').GetAccessControl().AreAccessRulesProtected
        """], cwd=self.root, check=True, capture_output=True, timeout=8)
        self.assertEqual(result.stdout.strip(), b"True")
        self.assertFalse((logs / "go2rtc.previous.log").exists())
        self.assertIn(b"diagnostic output", current.read_bytes())

    def test_inherited_permissions_from_a_different_directory_are_preserved(self):
        logs = self.root / "logs"
        logs.mkdir()
        (logs / "normal").write_bytes(b"fixture")
        (self.root / "private").mkdir()
        # Moving within a volume can retain a completely inherited DACL
        # from a different parent. No one is granted access to real logs.
        permissions = self.cmd[:-2] + ["-Command"]
        prepare = subprocess.run([*permissions, r"""
            $ErrorActionPreference = 'Stop'
            $private = [IO.DirectoryInfo]::new('private')
            $acl = $private.GetAccessControl()
            $acl.SetAccessRuleProtection($true, $false)
            $owner = [Security.Principal.WindowsIdentity]::GetCurrent().User
            $rule = [Security.AccessControl.FileSystemAccessRule]::new(
                $owner, 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow')
            $acl.SetAccessRule($rule)
            $private.SetAccessControl($acl)
            [IO.File]::WriteAllText('private\current.log', 'restricted')
            [IO.File]::Move('private\current.log', 'logs\go2rtc.log')
            $moved = [IO.FileInfo]::new('logs\go2rtc.log').GetAccessControl()
            $normal = [IO.FileInfo]::new('logs\normal').GetAccessControl()
            if ($moved.AreAccessRulesProtected -or
                $moved.GetAccessRules($true, $false, [Security.Principal.SecurityIdentifier]).Count -ne 0 -or
                $moved.GetSecurityDescriptorSddlForm('Access') -eq $normal.GetSecurityDescriptorSddlForm('Access')) { exit 3 }
            $moved.GetSecurityDescriptorSddlForm('Access')
        """], cwd=self.root, capture_output=True, timeout=8)
        if prepare.returncode == 3:
            self.skipTest("volume did not retain a distinct inherited DACL on move")
        self.assertEqual(prepare.returncode, 0, prepare.stderr.decode("mbcs", errors="replace"))
        self.failed_restart()
        after = subprocess.run([*permissions, r"""
            [IO.FileInfo]::new('logs\go2rtc.log').GetAccessControl().GetSecurityDescriptorSddlForm('Access')
        """], cwd=self.root, check=True, capture_output=True, timeout=8)
        self.assertTrue(prepare.stdout.strip() == after.stdout.strip(), "inherited ACL changed during rotation")
        self.assertFalse((logs / "go2rtc.previous.log").exists())

    def test_no_history_skips_rotation_without_removing_existing_history(self):
        logs = self.root / "logs"
        logs.mkdir()
        (logs / "go2rtc.log").write_bytes(b"older output")
        (logs / "go2rtc_err.log").write_bytes(b"older error")
        (logs / "go2rtc.previous.log").write_bytes(b"retained")
        self.failed_restart("-NoLogHistory")
        self.assertEqual((logs / "go2rtc.previous.log").read_bytes(), b"retained")
        self.assertFalse((logs / "go2rtc_err.previous.log").exists())
        self.assertIn(b"diagnostic error", (logs / "go2rtc_err.log").read_bytes())

    def test_open_history_file_that_denies_replacement_is_preserved(self):
        logs = self.root / "logs"
        logs.mkdir()
        (logs / "go2rtc.log").write_bytes(b"last run")
        previous = logs / "go2rtc.previous.log"
        previous.write_bytes(b"opened by a reader")
        with previous.open("rb") as reader:
            self.failed_restart()
            self.assertEqual(reader.read(), b"opened by a reader")
        self.assertEqual(previous.read_bytes(), b"opened by a reader")
        self.assertIn(b"diagnostic output", (logs / "go2rtc.log").read_bytes())

    def test_busy_previous_log_does_not_block_a_restart(self):
        logs = self.root / "logs"
        logs.mkdir()
        (logs / "go2rtc.log").write_bytes(b"older output")
        blocked = logs / "go2rtc.previous.log"
        blocked.mkdir()
        (blocked / "keep").write_bytes(b"unrelated")
        self.failed_restart()
        self.assertEqual((blocked / "keep").read_bytes(), b"unrelated")
        self.assertIn(b"diagnostic output", (logs / "go2rtc.log").read_bytes())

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
