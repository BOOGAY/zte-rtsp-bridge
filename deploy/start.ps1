# -*- coding: utf-8 -*-
<#
.SYNOPSIS
  后台启动 zte-rtsp-bridge（纯 Python + go2rtc，无需模拟器）。
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File deploy\start.ps1
#>

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
if ($root -match '\s') {
    throw "安装目录不能有空格: $root"
}

$stateFile = Join-Path $root 'src\state.json'
if (-not (Test-Path $stateFile)) {
    throw "缺少 $stateFile，请先运行: uv run src/zte_client.py --setup"
}

$cfg = Join-Path $root 'config\go2rtc.yaml'
if (-not (Test-Path $cfg)) {
    Copy-Item (Join-Path $root 'config\go2rtc.example.yaml') $cfg
}

$passFile = Join-Path $root 'rtsp_pass.txt'
if (-not (Test-Path $passFile)) {
    throw "缺少 $passFile，请先创建（写入一行 RTSP 密码）或运行 deploy\start.bat 初始化。"
}
$env:RTSP_PASS = (Get-Content -Raw $passFile).Trim()

$uvCmd = Get-Command uv -ErrorAction SilentlyContinue
$uvPath = if ($uvCmd) { $uvCmd.Source } else { Join-Path $env:USERPROFILE '.local\bin\uv.exe' }
if (-not (Test-Path $uvPath)) {
    throw "未找到 uv，请先安装 https://docs.astral.sh/uv/"
}

$env:UV = $uvPath -replace '\\', '/'
$env:DIR = $root -replace '\\', '/'

Get-Process go2rtc -ErrorAction SilentlyContinue | Stop-Process -Force

$logDir = Join-Path $root 'logs'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

Start-Process -FilePath (Join-Path $root 'bin\go2rtc.exe') `
    -ArgumentList '-config', $cfg `
    -WorkingDirectory $root `
    -WindowStyle Hidden `
    -RedirectStandardOutput (Join-Path $logDir 'go2rtc.log') `
    -RedirectStandardError (Join-Path $logDir 'go2rtc_err.log')

Write-Host "已后台启动 go2rtc（纯 Python 直连云端，无需模拟器）。"
Write-Host "主码流 (3K):  rtsp://rtsp:***@127.0.0.1:8554/cam1"
Write-Host "子码流(720p): rtsp://rtsp:***@127.0.0.1:8554/cam1_sub"
Write-Host "API 状态:     http://127.0.0.1:1984/api/streams"
