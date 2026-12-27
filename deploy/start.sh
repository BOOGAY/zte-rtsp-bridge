#!/bin/bash
# Linux / macOS / NAS 前台启动脚本：读 rtsp.env，再启动 go2rtc（按需拉起 src/bridge.py）。
set -euo pipefail
unset CDPATH
cd -P -- "$(dirname -- "$0")/.."
case "$PWD" in *[[:space:]]*) echo "安装目录不能有空白字符" >&2; exit 1 ;; esac
[ -f bin/go2rtc ] && [ -x bin/go2rtc ] || { echo "缺少可执行的 bin/go2rtc" >&2; exit 1; }
[ -f src/state.json ] || { echo "缺少 src/state.json：先运行 uv run src/zte_client.py --setup" >&2; exit 1; }
if [ -f rtsp.env ]; then
  set -a; . ./rtsp.env; set +a
elif [ -f rtsp_pass.txt ]; then
  RTSP_PASS=$(<rtsp_pass.txt)
  RTSP_PASS=${RTSP_PASS%$'\r'}
fi
: "${RTSP_PASS:?请设置 RTSP_PASS 环境变量，或创建 rtsp.env / rtsp_pass.txt}"
if [[ ! "$RTSP_PASS" =~ [^[:space:]] || "$RTSP_PASS" == *$'\r'* || "$RTSP_PASS" == *$'\n'* ]]; then
  echo "RTSP 密码必须是单行非空文本" >&2
  exit 1
fi
UV=$(type -P uv) || UV="${HOME:-}/.local/bin/uv"
[ -f "$UV" ] && [ -x "$UV" ] || { echo "未找到可执行的 uv" >&2; exit 1; }
case "$UV" in /*) ;; *) UV="$PWD/$UV" ;; esac
case "$UV" in *[[:space:]]*) echo "uv 路径不能有空白字符" >&2; exit 1 ;; esac
[ -f config/go2rtc.yaml ] || cp -n config/go2rtc.example.yaml config/go2rtc.yaml
export UV RTSP_PASS
export DIR="$PWD"
exec ./bin/go2rtc -config config/go2rtc.yaml
