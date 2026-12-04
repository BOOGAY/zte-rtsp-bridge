# 环境准备与会话获取指南

日常运行**不需要 Android 模拟器、不需要 Frida、不需要 ADB**，只需 Python（`uv`）与 `go2rtc`。

## 1. 下载 go2rtc

从 [go2rtc Releases](https://github.com/AlexxIT/go2rtc/releases) 下载对应平台的可执行文件放到本仓库 `bin/` 目录：
- Windows：`bin\go2rtc.exe`
- Linux / macOS：`bin/go2rtc`（`chmod +x bin/go2rtc`）

## 2. 配置 `src/state.json`

运行交互配置脚本：

```bash
uv run src/zte_client.py --setup
```

会提示输入并保存以下 4 个字段到 `src/state.json`（已 gitignore）：
- `access_token`：中兴智慧生活账号访问令牌
- `uid`：账号数字 ID
- `clientid`：客户端标识
- `oid`：摄像头设备 ID（如 `<DEVICE_OID>`）

### 如何首次获取这 4 个字段（一次性）

如果还没有这 4 个字段，可在自己拥有权限的已 root Android 设备或临时 Android 模拟器中登录一次中兴智慧生活 App，然后通过以下任一方式提取（提取后即可关闭/删除模拟器）：
- 用 Frida 钩 `okhttp3.internal.connection.RealCall` 观察一次点播时的 `/api/appgw/v1/api/v3/get-stream-token` 请求参数即可直接看到 `access_token`、`uid`、`clientid`、`oid`。

## 3. 验证与启动

```bash
# 1. 验证会话与云端取流地址
uv run src/zte_client.py --check

# 2. 启动 go2rtc（Windows 前台）
deploy\start.bat

# 3. 或 Windows 后台脱离运行
powershell -ExecutionPolicy Bypass -File deploy\start.ps1

# 4. 或 Linux / macOS / NAS
bash deploy/start.sh
```

## 4. 接入 NAS / NVR / Home Assistant / Frigate

- 主码流（3K 2880×1620 HEVC + AAC）：`rtsp://rtsp:<密码>@<宿主IP>:8554/cam1`
- 子码流（720p 1280×720 HEVC + AAC）：`rtsp://rtsp:<密码>@<宿主IP>:8554/cam1_sub`
- 消费端建议显式指定 TCP 传输（如 FFmpeg 加 `-rtsp_transport tcp`）。
