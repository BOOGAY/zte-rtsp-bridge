# ZTE SmartLife Cloud RTSP Bridge

[English](#english)

将绑定在**中兴智慧生活**云上的小兴看看 SC50 等纯云端摄像头，通过纯 Python 直连中兴云端取流接口，桥接为带认证的标准 RTSP 流，以便接入 NAS / NVR / Home Assistant / Frigate / VLC 等监控与播控软件。**无需运行 Android 模拟器或官方 App**，视频只重新封装，不转码，也不主动录像。

本项目是独立的非官方兼容实现，依赖的第三方服务和接口可能发生变化。请仅用于自己拥有或已获授权访问的设备和账号。相关产品和公司名称归各自所有者所有，本项目与其不存在关联或背书关系。

## 项目优势

- **无需模拟器或官方 App 常驻**：纯 Python 直连中兴云端 `get-stream-token` 接口与云端 RTSP-over-TLS 媒体服务器，可在 Windows / Linux / macOS / NAS / 树莓派轻量常驻。
- **支持 3K 主码流 + 720p 子码流 + 音频**：在 SC50 上实测主码流为 **2880×1620 HEVC Main 20fps + 16kHz AAC 音频**，子码流（`--sub`）为 **1280×720 HEVC Main 20fps + AAC 音频**。
- **绕开纯云端锁死**：适用于 65535 个本地 TCP 端口全关、无原生 RTSP/ONVIF 的云端机型，也支持异地访问，无需摄像头所在地额外部署设备。
- **保留原始编码**：FFmpeg 以 `-c copy` 直接封装为 MPEG-TS 交给 go2rtc，零转码、不主动落盘。
- **按需取流与自动重连**：go2rtc 有客户端连接时自动拉起 `src/bridge.py`，后台定时发送流控心跳；token 过期或网络抖动时自动重新取流重连。

支持范围取决于账号、设备型号与云端接口；目前已在小兴看看 SC50 上实测通过。

## 架构概览

```text
SC50 ──(中兴智慧生活云)──▶ vtcp-*.ztehome.com.cn:8000 (RTSP over TLS)
                                  ▲
                                  │ 1. GET /api/appgw/v1/api/v3/get-stream-token
                                  │ 2. 本地 TLS 透传代理（拦截 OPTIONS + 改写请求行域名）
                                  │ 3. POST /api/scpv2/appnorth/streaming-notify-heartbeat
                         src/bridge.py ──MPEG-TS (H.265+AAC)──▶ go2rtc (exec 源)
                                                                      │
                                                                      ▼
                                               rtsp://rtsp:<密码>@127.0.0.1:8554/cam1
```

协议发现过程、本地 TLS 代理为何需要拦截 `OPTIONS` 及完整踩坑记录，详见 [实现说明](docs/PIPELINE.md)。

## 快速开始

需要 [uv](https://docs.astral.sh/uv/) 以及对应平台的 [go2rtc](https://github.com/AlexxIT/go2rtc/releases) 二进制（放到 `bin/go2rtc.exe` 或 `bin/go2rtc`）。

### 1. 配置会话（一次性）

获取 `access_token`、`uid`、`clientid` 与设备 `oid` 的方法见 [会话获取指南](docs/SETUP.md)。拿到后运行：

```bash
# 交互保存会话到 src/state.json（已 gitignore）
uv run src/zte_client.py --setup

# 验证能否正常获取云端流地址
uv run src/zte_client.py --check
```

自检只验证云端能否返回格式正确的地址，不播放音视频，也不打印设备编号、临时地址或服务器响应正文。要确认实际出帧，请进行下一步自测。

仅需画面，或设备声明有音频但建立音轨失败时，可加 `--no-audio`。桥接程序会在 RTSP 协商时只请求视频，不再申请音轨。默认模式继续保留设备提供的音频。

如需使用其他会话文件，可在配置、自检和桥接命令中指定 `--state <路径>`。配置时留空保留原值。保存前会检查字段与原文件是否变化，将新内容写入同目录临时文件并同步到磁盘，最后再替换。遇到损坏的原文件或符号链接时会停止，请先检查文件。

### 2. 自测直连取流

```bash
# 自测 8 秒，不保存音视频。可加 --sub 测试 720p 子码流
uv run src/bridge.py --seconds 8 --discard

# 需要检查实际画面时，直接创建 MPEG-TS 文件
uv run src/bridge.py --seconds 8 --output test.ts
ffmpeg -v error -i test.ts -map 0:v:0 -frames:v 1 -f null -
```

两种选项只能在限时自测时选用其中一个。省略两者时，标准输出必须接到管道或文件，供 go2rtc 等程序接收。程序会拒绝直接向交互式终端写入二进制。只有省略 `--oid` 才会使用默认设备，明确传入空值会报错。

用 `--output` 可避免终端重定向改变二进制内容。文件名已存在时不会覆盖，也不会启动取流。自测失败可能留下空文件或部分录像，请妥善保管并按需清理。重复测试时换用新文件名。

### 3. 启动带认证的 RTSP 服务

- **Windows（前台）**：双击根目录 `start.bat` 或运行 `deploy\start.bat`（首次会自动复制 `config\go2rtc.yaml` 并提示设置 `rtsp_pass.txt`）。
- **Windows（后台）**：`powershell -NoProfile -ExecutionPolicy RemoteSigned -File deploy\start.ps1`
- **Linux / macOS / NAS**：`bash deploy/start.sh`

Windows 两个入口都只启动本目录的 go2rtc，不会关闭其他进程。本目录已有实例或正在设置初始密码时，重复启动会提示退出。
重启前请核对进程路径和 PID，手动停止对应实例。若端口被其他服务占用，请检查配置和 `logs/go2rtc_err.log`。
Windows 后台启动时，标准输出和错误输出各保留上一份非空日志，分别使用 `logs/go2rtc.previous.log` 和 `logs/go2rtc_err.previous.log`。这两个文件会被后续启动替换。日志可能包含敏感信息，请限制目录访问。

如果当前日志、归档或目录中新建的样本文件采用 EFS 加密，启动器会跳过该路归档，以免轮转后新建未加密的日志。符号链接、有独立权限或继承权限与目录中新建文件不同的日志也会跳过归档。跳过归档时仍按原方式覆盖当前日志。归档操作失败时会警告并继续启动。磁盘紧张或不想保留历史时，可在命令末尾加 `-NoLogHistory`，已有归档会保留。
安装目录和 uv 可执行文件路径不能包含空白。密码应为单行非空文本。Windows 前台首次输入密码时不会回显，保存在本机 `rtsp_pass.txt`。输入期间若其他程序已创建该文件，本次启动会停止并保留该文件。

在 Bash 下，启动脚本会优先加载本地 `rtsp.env`（只使用自己信任的 Shell 脚本）。没有该文件时，依次使用 `rtsp_pass.txt`、环境变量 `RTSP_PASS`。请限制密码文件的读取权限。

### 4. 验证 RTSP 画面

```bash
# 查看 go2rtc 状态
curl http://127.0.0.1:1984/api/streams

# 主码流 (2880x1620 HEVC + AAC)
ffmpeg -rtsp_transport tcp -i "rtsp://rtsp:<密码>@127.0.0.1:8554/cam1" -frames:v 1 main.jpg

# 子码流 (1280x720 HEVC + AAC)
ffmpeg -rtsp_transport tcp -i "rtsp://rtsp:<密码>@127.0.0.1:8554/cam1_sub" -frames:v 1 sub.jpg
```

### 可选：同实例整合米家鹿客可视猫眼（实测 CatX）

`go2rtc` 原生内置 `xiaomi://` 源，可在同一套配置里顺带接入米家鹿客可视猫眼（实测 **鹿客智能猫眼 CatX / `loock.cateye.v07`**，输出 **HEVC 1920×1080 15fps + 8kHz G.711 A-law 音频**）：

1. 启动 `go2rtc` 后打开 http://127.0.0.1:1984/add.html → **Xiaomi**，登录米家账号并点 **load devices**。
2. 将生成的 URL 写入 `config/go2rtc.yaml`；**关键点**：`loock.cateye.v07` 复用 `v06` 的 `cs2` 协议，需把 `model=loock.cateye.v07` 改为 `model=loock.cateye.v06`。
3. 如遇 `read udp4 ... i/o timeout`，请在 Windows 防火墙放行 `bin/go2rtc.exe` 的专用网络入站，并关闭代理软件的 TUN 模式。
4. 电池猫眼建议仅用于按需查看或事件抓拍，不建议 7×24 小时连续录像。详见 [会话与环境指南](docs/SETUP.md)。

不要提交 `src/state.json`、`config/go2rtc.yaml`、`rtsp_pass.txt`、`rtsp.env` 或任何日志/抓包文件。

## 项目结构与依赖

- `src/zte_client.py`：中兴云端会话保存/读取、`get-stream-token` 取流地址与心跳/停播通知。
- `src/bridge.py`：本地 RTSP-over-TLS 代理、心跳保活与 FFmpeg 无转码 MPEG-TS 输出。
- `src/stream_runtime.py`：父进程退出检测、FFmpeg 子进程回收、限长诊断及可中断的重试等待。
- `src/rtsp_protocol.py` 负责解析流地址、拆分 RTSP 消息及交错帧。FFmpeg 命令使用回环地址及占位参数，签名查询参数只在代理内存中还原。
- `config/`、`deploy/`：go2rtc 配置模板与 Windows / Linux / macOS 启动脚本。
- `docs/`：[实现说明](docs/PIPELINE.md) 与 [会话与环境指南](docs/SETUP.md)。
- `tests/`：运行 `uv run --with requests --with imageio-ffmpeg python -m unittest discover -s tests -v`。
  测试使用合成视频、静音和模拟接口，不访问摄像头。省略 imageio-ffmpeg 时跳过真实编解码测试。安装 OpenSSL 命令行工具后，还会在本机回环地址上使用临时证书，验证握手成功与拒绝、分段 RTP 转发、H.264 和 H.265 各 144 帧解码、16 kHz 单声道 AAC 解码，以及音轨不可用时的纯视频模式。测试配置不改变线上连接的验证选项。

连接连续失败时会逐步延长重试间隔，最长 30 秒。一次取流中，首帧和最后一次视频帧进度更新相隔至少 20 秒，且退出前 3 秒内视频帧数和输出字节数都在增长，重试间隔才恢复到初始值。获取地址、等待首帧和退出清理均不计入这 20 秒。
获取地址时，连接和读取分别最多等待 15 秒，单次请求总等待上限为 30 秒。限时自测优先遵守剩余时间。下游离开或到期后不再等待卡住的请求，迟到的响应不会开启取流。未能中断的底层网络调用最多占用两个后台请求名额，名额用尽后按退避策略重试。
常驻模式检测到下游管道读端关闭时会结束取流并尝试通知云端停播。限时自测中途失去读端，或 FFmpeg 报告输出空间不足、配额用尽或写入 I/O 错误时，程序以非零状态退出。上游断流仍会重试。

后台心跳和停播通知收到 HTTP 响应头后就关闭响应，不读取 JSON 正文，也不跟随重定向。自定义 API Host 请填写最终地址。退出时最多等待心跳线程 9 秒，剩余时间不足时跳过新的停播请求。已经发出的请求无法撤回，程序退出不保证云端已确认停播。
常驻模式等待首帧最多 30 秒。从首帧开始，视频帧数或已报告的输出字节数连续 20 秒未增加会回收进程并重连。FFmpeg 从未报告有效字节计数时，常驻模式仅按帧数检测停滞。
限时自测要求 FFmpeg 运行至截止时刻，最近 3 秒内有新视频帧且输出字节数有增长。启动及探测也占用时间，网络较慢时可将 `--seconds` 延长到 15。自测成功只代表转封装进度，实际画面还需解码确认。
FFmpeg 的标准输出仅保留视频流，错误输出持续读取并只记录类别。自测时长约束取流和重试，退出还需等待子进程回收和最后一次停播请求。
请让启动器分别接收标准输出和错误输出。向标准输出推流时，如果检测到两路合并，桥接程序会省略日志，避免文字混入视频。错误输出管道已满或关闭时也可能丢弃日志。用 `--discard` 或 `--output` 自测时可合并查看诊断信息。

第三方依赖由用户单独安装或下载，本仓库不重新分发：[go2rtc](https://github.com/AlexxIT/go2rtc)（MIT）、[requests](https://github.com/psf/requests)（Apache-2.0）、[imageio-ffmpeg](https://github.com/imageio/imageio-ffmpeg)（BSD-2-Clause）、FFmpeg（LGPL/GPL）与 [uv](https://github.com/astral-sh/uv)（Apache-2.0 OR MIT）。

## 许可证

[Apache License 2.0](LICENSE)，详见 [NOTICE](NOTICE)。软件按现状提供，不提供保证。

## 致谢

架构设计与仓库组织参考自 [SilenceX9/ezviz-rtsp-bridge](https://github.com/SilenceX9/ezviz-rtsp-bridge)。

---

<a id="english"></a>

# ZTE SmartLife Cloud RTSP Bridge — English

Bridge cloud-locked ZTE SmartLife cameras (tested with XiaoXingKanKan SC50) directly from ZTE Cloud into authenticated standard RTSP streams for NAS, NVR, Home Assistant, Frigate, FFmpeg, or VLC. **No Android emulator or official app is required at runtime.** It remuxes video and audio without transcoding or recording.

This is an independent, unofficial compatibility project. Third-party cloud interfaces may change. Use it only with devices and accounts you own or are authorized to access. Product and company names belong to their respective owners; no affiliation or endorsement is implied.

## Project highlights

- **Zero emulator / zero app at runtime:** pure Python connects directly to ZTE Cloud (`get-stream-token`) and its RTSP-over-TLS media server; runs lightly on Windows, Linux, macOS, NAS, or Raspberry Pi.
- **3K main stream + 720p substream + AAC audio:** verified on SC50 at **2880×1620 HEVC Main 20fps + 16kHz AAC** (main) and **1280×720 HEVC Main 20fps + AAC** (`--sub`).
- **Works on cloud-locked & remote cameras:** no local RTSP/ONVIF ports needed and no hardware required on the camera's LAN.
- **Original encoding preserved:** FFmpeg remuxes via `-c copy` into MPEG-TS for go2rtc with zero transcoding.
- **On-demand & auto-reconnect:** go2rtc spawns `src/bridge.py` on demand; background heartbeats keep the stream alive and expired tokens are refreshed automatically.

## Quick start

Requires [uv](https://docs.astral.sh/uv/) and [go2rtc](https://github.com/AlexxIT/go2rtc/releases) placed in `bin/`.

```bash
# 1. Save your session to src/state.json (see docs/SETUP.md)
uv run src/zte_client.py --setup
uv run src/zte_client.py --check

# 2. Optional 8-second check without recording
uv run src/bridge.py --seconds 8 --discard

# 3. Start go2rtc (Windows: deploy\start.bat or deploy\start.ps1; Linux/macOS: deploy/start.sh)
deploy\start.bat

# 4. Verify RTSP playback
ffmpeg -rtsp_transport tcp -i "rtsp://rtsp:<PASSWORD>@127.0.0.1:8554/cam1" -frames:v 1 main.jpg
```

Use `--state <path>` with setup, check or bridge to select a session file. Setup keeps blank fields unchanged, checks for concurrent edits and replaces the file only after syncing the new data. The check validates the returned address without displaying device IDs, signed URLs or response bodies. Use the timed bridge check to verify actual video.

For a timed capture, replace `--discard` with `--output test.ts`. This creates a new binary file and refuses to overwrite an existing one. Failed checks can leave a partial recording. Without either option, connect stdout to a pipe or file. The bridge refuses to send binary data to an interactive terminal. Omit `--oid` to select the default device. An empty override is rejected.

Keep stdout and stderr separate. When streaming to stdout, the bridge suppresses its diagnostics if it detects a merged stream to avoid corrupting the video. Logs may also be dropped when the stderr pipe is full or closed. Merged diagnostics are available with `--discard` or `--output`.

Optional: you can also expose Mi Home / Lockin smart peephole cameras (tested with **Loock CatX `loock.cateye.v07`** at **1080p HEVC + G.711 A-law audio**) in the same `go2rtc` instance via `Add -> Xiaomi` on `http://127.0.0.1:1984/add.html` — set `model=loock.cateye.v06` to reuse the compatible `cs2` protocol, allow UDP inbound for `go2rtc.exe`, and use on-demand viewing to preserve battery.

## Tests & license

Run offline tests including the synthetic FFmpeg round trip with `uv run --with requests --with imageio-ffmpeg python -m unittest discover -s tests -v`. The loopback TLS tests use the OpenSSL CLI to generate temporary certificates. They exercise certificate checks with verification enabled in the test proxy. A closed output pipe ends continuous streaming, while upstream disconnects trigger a retry. A timed check fails if the consumer disconnects early.
Licensed under [Apache License 2.0](LICENSE); see [NOTICE](NOTICE).
