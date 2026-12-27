# -*- coding: utf-8 -*-
<#
.SYNOPSIS
  后台启动 zte-rtsp-bridge（纯 Python + go2rtc，无需模拟器）。
.EXAMPLE
  powershell -NoProfile -ExecutionPolicy RemoteSigned -File deploy\start.ps1
#>
param([switch]$Foreground)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$exe = Join-Path $root 'bin\go2rtc.exe'
$cfg = Join-Path $root 'config\go2rtc.yaml'
$passFile = Join-Path $root 'rtsp_pass.txt'
$uvCmd = Get-Command uv.exe -CommandType Application -ErrorAction SilentlyContinue
$uvPath = if ($uvCmd) { $uvCmd.Source } else { Join-Path $env:USERPROFILE '.local\bin\uv.exe' }

if ($root -match '\s' -or $uvPath -match '\s') {
    throw "安装目录及 uv 路径不能有空格。"
}
if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) { throw "缺少 $exe" }
if (-not (Test-Path -LiteralPath $uvPath -PathType Leaf)) { throw "未找到 uv" }
if (-not (Test-Path -LiteralPath (Join-Path $root 'src\state.json') -PathType Leaf)) {
    throw "缺少 src\state.json，请先完成会话设置。"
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
            $process = Start-Process -FilePath $exe -ArgumentList '-config', $cfg `
                -WorkingDirectory $root -WindowStyle Hidden -PassThru `
                -RedirectStandardOutput (Join-Path $logDir 'go2rtc.log') `
                -RedirectStandardError (Join-Path $logDir 'go2rtc_err.log')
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
