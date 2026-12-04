#!/bin/bash
# Linux / macOS / NAS 前台启动脚本：读 rtsp.env，再启动 go2rtc（按需拉起 src/bridge.py）。
set -euo pipefail
cd "$(dirname "$0")/.."
case "$PWD" in *" "*) echo "安装目录不能有空格：go2rtc 的 exec 命令按空格拆分" >&2; exit 1 ;; esac
[ -f src/state.json ] || { echo "缺少 src/state.json：先运行 uv run src/zte_client.py --setup" >&2; exit 1; }
[ -f config/go2rtc.yaml ] || cp config/go2rtc.example.yaml config/go2rtc.yaml
if [ -f rtsp.env ]; then
  set -a; . ./rtsp.env; set +a
elif [ -f rtsp_pass.txt ]; then
  export RTSP_PASS="$(tr -d '\r\n' < rtsp_pass.txt)"
fi
: "${RTSP_PASS:?请设置 RTSP_PASS 环境变量，或创建 rtsp.env / rtsp_pass.txt}"
export UV="$(command -v uv || echo "$HOME/.local/bin/uv")"
export DIR="$PWD"
exec ./bin/go2rtc -config config/go2rtc.yaml
