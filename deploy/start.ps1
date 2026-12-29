# -*- coding: utf-8 -*-
<#
.SYNOPSIS
  后台启动 zte-rtsp-bridge（纯 Python + go2rtc，无需模拟器）。
.EXAMPLE
  powershell -NoProfile -ExecutionPolicy RemoteSigned -File deploy\start.ps1
#>
param([switch]$Foreground, [switch]$NoLogHistory)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$exe = Join-Path $root 'bin\go2rtc.exe'
$cfg = Join-Path $root 'config\go2rtc.yaml'
$passFile = Join-Path $root 'rtsp_pass.txt'
# Get-Command can return every matching application. Pass one executable
# to go2rtc, following PATH order just like invoking uv.exe directly.
$uvCmd = Get-Command uv.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
$uvPath = if ($uvCmd) { $uvCmd.Source } else { Join-Path $env:USERPROFILE '.local\bin\uv.exe' }

if ($root -match '\s' -or $uvPath -match '\s') {
    throw "安装目录及 uv 路径不能有空格。"
}
if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) { throw "缺少 $exe" }
if (-not (Test-Path -LiteralPath $uvPath -PathType Leaf)) { throw "未找到 uv" }
if (-not (Test-Path -LiteralPath (Join-Path $root 'src\state.json') -PathType Leaf)) {
    throw "缺少 src\state.json，请先完成会话设置。"
}

function Get-BridgeLogAccess([IO.FileInfo]$LogFile) {
    # A replacement in an ordinary directory would lose file-level EFS encryption.
    if ($LogFile.Attributes -band ([IO.FileAttributes]::ReparsePoint -bor [IO.FileAttributes]::Encrypted)) { return }
    # A new output file inherits the directory ACL; File.Replace can keep
    # the archive's ACL. Leave custom file-level permissions in place.
    $acl = if ($PSVersionTable.PSEdition -eq 'Core') {
        [IO.FileSystemAclExtensions]::GetAccessControl($LogFile)
    } else {
        $LogFile.GetAccessControl()
    }
    if ($acl.AreAccessRulesProtected -or
        $acl.GetAccessRules($true, $false, [Security.Principal.SecurityIdentifier]).Count -ne 0) { return }
    return $acl.GetSecurityDescriptorSddlForm([Security.AccessControl.AccessControlSections]::Access)
}

function Save-PreviousBridgeLog([string]$LogPath) {
    # The per-installation mutex is held. Rotate by rename, never by reading
    # a potentially large log into memory, and skip empty startup attempts.
    try {
        $current = [IO.FileInfo]::new($LogPath)
        if (-not $current.Exists -or $current.Length -eq 0) { return }
        $access = Get-BridgeLogAccess $current
        if (-not $access) { return }
        # A same-volume move can keep an inherited ACL from another parent.
        # Compare with a new empty file before recreating the output path.
        $sample = [IO.FileInfo]::new((Join-Path $current.DirectoryName ([IO.Path]::GetRandomFileName())))
        $stream = [IO.FileStream]::new($sample.FullName, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write,
            [IO.FileShare]'ReadWrite,Delete', 4096, [IO.FileOptions]::DeleteOnClose)
        try {
            if ($access -cne (Get-BridgeLogAccess $sample)) { return }
        } finally {
            $stream.Dispose()
        }
        $previousLog = [IO.Path]::ChangeExtension($LogPath, 'previous.log')
        if ([IO.File]::Exists($previousLog)) {
            if ($access -cne (Get-BridgeLogAccess ([IO.FileInfo]::new($previousLog)))) { return }
            [IO.File]::Replace($LogPath, $previousLog, [NullString]::Value)
        } else {
            [IO.File]::Move($LogPath, $previousLog)
        }
    } catch {
        # A locked archive must not prevent the service from starting.
        Write-Warning "无法保留上一份 $($current.Name)，本次启动可能覆盖该日志。"
    }
}

function Start-LocalBridge {
    # Never stop a process on the basis of its name. Leave running instances alone.
    $existing = Get-Process -Name go2rtc -ErrorAction SilentlyContinue |
        Where-Object { $_.Path -eq $exe }
    if ($existing) {
        throw "本目录的 go2rtc 已在运行。若需重启，请先手动停止该实例。"
    }
    if (-not (Test-Path -LiteralPath $cfg)) {
        [IO.File]::Copy((Join-Path $root 'config\go2rtc.example.yaml'), $cfg, $false)
    }

    $initialize = $false
    if (Test-Path -LiteralPath $passFile -PathType Leaf) {
        $password = [IO.File]::ReadAllText($passFile).TrimEnd([char[]]"`r`n")
    } elseif ($Foreground) {
        $initialize = $true
        $secret = Read-Host '设置 RTSP 密码（保存到本机 rtsp_pass.txt）' -AsSecureString
        $password = [Net.NetworkCredential]::new('', $secret).Password
    } else {
        throw "缺少 rtsp_pass.txt，请先运行 deploy\start.bat 初始化。"
    }
    if ([string]::IsNullOrWhiteSpace($password) -or $password -match '[\r\n]') {
        throw "RTSP 密码必须是单行非空文本。"
    }
    if ($initialize) {
        # Move publishes a complete file without overwriting one created during the prompt.
        $temp = Join-Path $root ('.rtsp-pass-' + [guid]::NewGuid().ToString('N') + '.tmp')
        try {
            [IO.File]::WriteAllText($temp, $password)
            [IO.File]::Move($temp, $passFile)
        } finally {
            [IO.File]::Delete($temp)
        }
    }

    $previous = @($env:RTSP_PASS, $env:UV, $env:DIR)
    try {
        $env:RTSP_PASS = $password
        $env:UV = $uvPath -replace '\\', '/'
        $env:DIR = $root -replace '\\', '/'
        if ($Foreground) {
            Write-Host "主码流 /cam1，子码流 /cam1_sub，按 Ctrl+C 停止。"
            Push-Location -LiteralPath $root
            try {
                & $exe -config $cfg
                if ($LASTEXITCODE -ne 0) { throw "go2rtc 退出，状态码 $LASTEXITCODE" }
            } finally {
                Pop-Location
            }
        } else {
            $logDir = Join-Path $root 'logs'
            [IO.Directory]::CreateDirectory($logDir) | Out-Null
            $outLog = Join-Path $logDir 'go2rtc.log'
            $errLog = Join-Path $logDir 'go2rtc_err.log'
            if (-not $NoLogHistory) {
                Save-PreviousBridgeLog $outLog
                Save-PreviousBridgeLog $errLog
            }
            $process = Start-Process -FilePath $exe -ArgumentList '-config', $cfg `
                -WorkingDirectory $root -WindowStyle Hidden -PassThru `
                -RedirectStandardOutput $outLog -RedirectStandardError $errLog
            if ($process.WaitForExit(800)) {
                throw "go2rtc 启动后立即退出，请检查 logs\go2rtc_err.log。"
            }
            Write-Host "go2rtc 已启动，PID $($process.Id)。"
            Write-Host "主码流 rtsp://rtsp:***@127.0.0.1:8554/cam1"
            Write-Host "子码流 rtsp://rtsp:***@127.0.0.1:8554/cam1_sub"
            Write-Host "API http://127.0.0.1:1984/api/streams"
        }
    } finally {
        $env:RTSP_PASS, $env:UV, $env:DIR = $previous
    }
}

# Process enumeration cannot see a launcher waiting at the password prompt.
# Use one stable mutex per installation, including across Windows sessions.
$sha = [Security.Cryptography.SHA256]::Create()
try {
    $key = [BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($root.ToUpperInvariant())))
} finally {
    $sha.Dispose()
}
$mutex = [Threading.Mutex]::new($false, "Global\zte-rtsp-bridge-$key")
$locked = $false
try {
    try {
        $locked = $mutex.WaitOne(0)
    } catch [Threading.AbandonedMutexException] {
        $locked = $true
    }
    if (-not $locked) { throw "本目录正在启动或运行 go2rtc，请勿重复启动。" }
    Start-LocalBridge
} finally {
    if ($locked) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
