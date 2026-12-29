# 实现说明（Pipeline & Protocol Notes）

## 数据管线（纯 Python，无模拟器）

```text
SC50 摄像头
  │ 中兴智慧生活云
  ▼
vtcp-ss*.ztehome.com.cn:8000（RTSP over TLS，未加密荷载 encryptmode=0）
  ▲
  │ 1. GET https://ossx-link.ztehome.com.cn:5443/api/appgw/v1/api/v3/get-stream-token
  │    → 返回一次性 reqserver (rtsp://vtcp-...:8000/<guid>.sdp?...&life=300&crypt=...)
  │ 2. src/bridge.py 内置 TlsRtspProxy（本地明文 RTSP ⇄ 云端 TLS）
  │    - 拦截 ffmpeg 发出的 OPTIONS 并本地回 200 OK
  │    - 将请求行中的 127.0.0.1:<port> 改写回云端域名:8000
  │    - 透传 DESCRIBE / SETUP / PLAY / TEARDOWN 与交错 RTP/RTCP ($ 帧)
  │ 3. 后台每 20 秒 POST /api/scpv2/appnorth/streaming-notify-heartbeat（退出时发 stop）
  ▼
ffmpeg -rtsp_transport tcp -i rtsp://127.0.0.1:<port>/... -c copy -f mpegts pipe:1
  │
  ▼
go2rtc（exec 源）──▶ rtsp://rtsp:<密码>@127.0.0.1:8554/cam1（主码流 3K）
                ──▶ rtsp://rtsp:<密码>@127.0.0.1:8554/cam1_sub（子码流 720p）
```

## 实测码流规格（小兴看看 SC50）

| 模式 | `quality` 参数 | 云端 `stream` | 视频流 | 音频流 |
|---|---|---|---|---|
| 主码流（默认） | `2`（或 `0`） | `11` | `HEVC (Main), 2880x1620, 20 fps` | `AAC (LC), 16000 Hz, mono, 24 kb/s` |
| 子码流（`--sub`） | `1` | `12` | `HEVC (Main), 1280x720, 20 fps` | `AAC (LC), 16000 Hz, mono, 24 kb/s` |

## 关键协议细节（为何标准 FFmpeg 直接连 `rtsps://` 会报 400）

通过在开发阶段用 Frida 钩住官方 App 的 `OkHttp` 与 `ijk.media.player.IjkMediaPlayer.setOption`，发现云端媒体服务器有两个非标准行为：

1. **TLS 通道内使用 `rtsp://` 而非 `rtsps://`**：官方定制版 `ijkplayer` 对 `rtsp://` 地址开启 `rtsp-openssl=1`，即底层走 TLS 握手（使用私有 CA），但 RTSP 请求行中仍然写 `rtsp://vtcp-...:8000/...`。如果直接把 `rtsps://` 喂给标准 FFmpeg，FFmpeg 会在请求行写 `rtsps://` 导致服务器返回 `400 Bad Request`。
2. **拒绝 `OPTIONS` 方法**：官方播放器显式设置了 `rtsp-options=0`，直接发 `DESCRIBE`。标准 FFmpeg 默认先发 `OPTIONS`，服务器同样会回 `400 Bad Request`。

`src/bridge.py` 中的 `TlsRtspProxy` 负责本地监听、云端 TLS 连接及退出时回收。`src/rtsp_protocol.py` 双向按 RTSP 消息或交错媒体帧转发，避免把本地 OPTIONS 响应插进半帧。端口省略时使用 8000。FFmpeg 只看到回环地址和查询占位符，代理在上行请求的 URI 中恢复签名参数。连接与握手中的套接字可随代理关闭。系统 DNS 解析不能被强制中断，最多允许两个未返回的后台解析，代理关闭时不再等待它们。

RTSP 代理的 DNS、TCP 连接和 TLS 握手共享 15 秒建连预算。握手完成后，读写超时恢复为 15 秒。代理会跳过消息之间的多余空行，按长度读取报文正文和交错媒体帧，保留载荷中的换行字节。

## 接口速查

### 1. 获取云端流地址
- `GET https://ossx-link.ztehome.com.cn:5443/api/appgw/v1/api/v3/get-stream-token`
- Headers：`Access-Token: <access_token>`、`appFrom: smartLife`、`User-Agent: Homecare/...`
- Query：`access_token`、`uid`、`loacl=zh_CN`、`clientid`、`streamType=0`、`encryptmode=0`、`reqtype=3`、`oid`、`quality`（`2`=主码流，`1`=子码流）
- 返回：`result.reqserver`（有效期 `life=300` 秒的一次性地址，断流或到期后重新调用即可）

### 2. 播放心跳与停播通知
- 心跳：`POST /api/scpv2/appnorth/streaming-notify-heartbeat`
  - Body：`{"oid":"...","uid":"...","heartbeatType":"1","isFirstTime":"1","locale":"en","clientid":"..."}`（后续心跳不带 `isFirstTime`）
- 停播：`POST /api/scpv2/appnorth/streaming-notify-stop`
  - Body：`{"oid":"...","uid":"...","heartbeatType":"1","stop":"1","locale":"en","clientid":"..."}`

## 演进历程简记

1. 早期实测 SC50 本机 65535 个 TCP 端口全关、无原生 RTSP/ONVIF。
2. 中兴安全 SDK 检测 HTTP 代理，导致常规 mitmproxy 抓包失败；中间曾使用「Android 模拟器 + Frida 钩 `MediaCodec` 截流」过渡。
3. 随后跳过代理、直接在 Java 层钩住 `OkHttp` 与 `IjkMediaPlayer` 拿到完整 `get-stream-token` 与 `rtsp-openssl` 协议细节，最终升级为当前**零模拟器、纯 Python 直连方案**。
