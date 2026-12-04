@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0\.."
echo %CD% | find " " >nul && echo [!] 安装目录不能有空格: go2rtc 的 exec 命令按空格拆分 && pause && exit /b 1

if not exist "src\state.json" (
  echo [!] 缺少 src\state.json，请先运行: uv run src/zte_client.py --setup
  pause
  exit /b 1
)

if not exist "config\go2rtc.yaml" (
  copy /Y "config\go2rtc.example.yaml" "config\go2rtc.yaml" >nul
  echo [*] 已自动从 config\go2rtc.example.yaml 生成 config\go2rtc.yaml
)

if exist "rtsp_pass.txt" (
  set /p RTSP_PASS=<rtsp_pass.txt
) else (
  set /p RTSP_PASS=设置 RTSP 密码(回车确认,会存入 rtsp_pass.txt^):
  > rtsp_pass.txt echo %RTSP_PASS%
)

for /f "delims=" %%i in ('where uv 2^>nul') do set "UV=%%i"
if not defined UV (
  if exist "%USERPROFILE%\.local\bin\uv.exe" set "UV=%USERPROFILE%\.local\bin\uv.exe"
)
if not defined UV echo [!] 没找到 uv, 请先安装 https://docs.astral.sh/uv/ && pause && exit /b 1

set "UV=%UV:\=/%"
set "DIR=%CD:\=/%"

taskkill /F /IM go2rtc.exe >nul 2>&1
echo 主码流 (3K): rtsp://rtsp:***@127.0.0.1:8554/cam1
echo 子码流(720p): rtsp://rtsp:***@127.0.0.1:8554/cam1_sub
echo 按 Ctrl+C 停止（无需运行任何模拟器）
bin\go2rtc.exe -config config\go2rtc.yaml
pause
