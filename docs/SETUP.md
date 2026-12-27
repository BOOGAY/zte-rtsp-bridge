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
powershell -NoProfile -ExecutionPolicy RemoteSigned -File deploy\start.ps1

# 4. 或 Linux / macOS / NAS
bash deploy/start.sh
```

安装目录和 uv 路径都不能含空白字符。Windows 首次使用请先运行前台脚本设置密码。Bash 启动前可在项目根目录创建仅自己可读的 `rtsp_pass.txt`，写入一行非空密码。已有 `rtsp.env` 时会优先执行该文件，请确保来源可信。

## 4. 接入 NAS / NVR / Home Assistant / Frigate

- 主码流（3K 2880×1620 HEVC + AAC）：`rtsp://rtsp:<密码>@<宿主IP>:8554/cam1`
- 子码流（720p 1280×720 HEVC + AAC）：`rtsp://rtsp:<密码>@<宿主IP>:8554/cam1_sub`
- 消费端建议显式指定 TCP 传输（如 FFmpeg 加 `-rtsp_transport tcp`）。

## 5. 可选：同实例接入米家鹿客可视猫眼（CatX `loock.cateye.v07`）

如果你同时有接入米家的鹿客可视猫眼，可以直接复用同一个 `go2rtc` 实例发布 RTSP，无需额外脚本：

1. 启动 `go2rtc` 后访问 http://127.0.0.1:1984/add.html，展开 **Xiaomi**，输入小米账号密码登录，选择 `China` 后点击 **load devices** 获取设备的 `IP` 与 `did`。
2. 在本地 `config/go2rtc.yaml` 的 `streams:` 下添加（`go2rtc` 登录时会自动写入 `xiaomi:` 凭据块，该文件已 gitignore）：
   ```yaml
   streams:
     cateye:
       - "xiaomi://<MI_UID>:cn@<DEVICE_IP>?did=<DEVICE_DID>&model=loock.cateye.v06"
   ```
   - **关键点**：鹿客 CatX（`loock.cateye.v07`）实测复用 `loock.cateye.v06` 的 `cs2` 协议，把 `model` 改为 `loock.cateye.v06` 即可直接输出 **HEVC 1920×1080 15fps + 8kHz G.711 A-law 音频**。
3. **网络排障**：如果日志出现 `read udp4 ...: i/o timeout`，检查两项：
   - 在 Windows 防火墙允许 `bin\go2rtc.exe` 通过**专用网络**；
   - 关闭本机代理软件的 **TUN 虚拟网卡模式**（避免拦截局域网 P2P UDP 包）。
4. **低功耗提示**：电池猫眼平时会休眠，建议仅做按需查看或门铃/移动事件触发抓拍，避免 7×24 小时连续拉流耗尽电量。
