# RTSP 录像台（NAS 端）

一个可在 TrueNAS / Docker 上运行的 NAS 端服务，负责：

- RTSP **主码流** `-c copy` 录像；
- 录像文件索引、A/B 时间段播放；
- 按 A/B 时间段导出 MP4；
- 接收外部设备的人物检测结果和 VLM 转述结果；
- 事件列表（转述文字、时间、缩略图、事件片段）。

> 本镜像不包含 YOLO，也不包含 VLM。人物检测在外部设备上完成；转述模型由外部设备调用 API。  
> NAS 只负责录像、剪辑、存储和网页展示。

## 架构

```text
摄像头主码流 ──> 本容器 recorder ──> 1小时 MP4 ──> indexer ──> SQLite
                                                         │
                                                     Web/API
                                                         │
外部检测设备（子码流） ──> YOLO + 转述 API ──> POST /api/events
```

摄像头子码流不进入本容器。外部检测设备使用子码流，例如前面验证过的
`...:23456/stream2`；本容器使用主码流 `...:23456/stream1`。

## 快速开始

需要 Docker Engine 和 Docker Compose。

```bash
cp .env.example .env
# 编辑 .env：填写 RTSP_URL、DATA_HOST_PATH、API_TOKEN 等
docker compose up -d --build
```

打开：

```text
http://NAS-IP:8080
```

查看接口文档：

```text
http://NAS-IP:8080/docs
```

停止：

```bash
docker compose down
```

如果希望只运行一个容器，用：

```bash
docker compose -f docker-compose.all.yml up -d --build
```

单容器模式由同一个进程启动录像子进程和 Web 服务。录像服务和 Web 服务耦合度更高；正常情况下更推荐两个服务的 `docker-compose.yml`。

## Docker 镜像

构建镜像：

```bash
docker build --platform linux/amd64 -t tpl-rtsp-mp4:latest .
```

或直接运行：

```bash
sh scripts/build_image.sh
```

镜像内的运行角色由 `APP_ROLE` 控制：

| APP_ROLE | 作用 |
|---|---|
| `web` | Web、API、索引、导出任务、事件切片 |
| `recorder` | 只运行 RTSP 录像 |
| `all` | 同时运行 Web 和录像 |

如果构建机不是 NAS，可以导出镜像后传到 NAS：

```bash
docker save tpl-rtsp-mp4:latest -o tpl-rtsp-mp4.tar
# NAS 上
docker load -i tpl-rtsp-mp4.tar
```

如果 TrueNAS 的 Custom App 不支持 `build:`，就在别的机器构建镜像，再导入到 NAS。

## 数据目录

容器内统一使用 `/data`，通常映射到 NAS 上的一个数据集：

```text
/data/
  recordings/camera1/YYYYMMDD/YYYYMMDDTHHMMSSZ.mp4
  app.db
  hls/                 # 临时播放会话，启动时会清理
  events/clips/        # 事件片段
  events/thumbnails/   # 事件缩略图
  exports/             # 导出任务结果
  cache/               # FFmpeg 临时文件
```

录像文件名为 UTC。容器内时区固定为 UTC，网页按浏览器本地时区显示。

### 已有录像的导入

索引器会读取 `RECORD_DIR` 下的 `.mp4/.m4v/.mov` 文件。文件开始时间按以下优先级解析：

1. 同目录 sidecar JSON（如 `xxx.mp4.json`）中的 `start_ms` / `start_utc` / `startedAt`；
2. 本服务刚录完的文件：使用 `mtime - duration`，精度高于文件名里被截断到秒的时间；
3. 文件名中的时间戳，例如：
   - `20261217T100000Z`
   - `20261217_100000`
   - `2026-12-17T10:00:00`
   - 13 位毫秒时间戳；
4. 最后才使用 `mtime - duration` 作为近似值。

判断“刚录完”的条件是 `mtime` 与 `文件名时间 + duration` 相差在 15 秒以内；如果文件是后来复制/导入的，`mtime` 会很新，这时继续使用文件名时间。文件名里的时间一律按 UTC 解释。若已有文件来自本地时间命名，请先重命名或提供 sidecar，否则时间会偏移。

## 录像

环境变量：

- `RTSP_URL`：主码流地址；
- `SEGMENT_SECONDS`：默认 `3600`，即 1 小时分片；
- `SEGMENT_AT_CLOCKTIME`：是否尽量按整点切分；
- `RTSP_TIMEOUT_US`：RTSP socket 超时，默认 15 秒。

录像使用 FFmpeg 的 segment muxer、视频和音频都是 `-c copy`，容器不会对主码流做转码。断流后 recorder 会自动重连。

### 事件片段的可见延迟

默认 1 小时分片下，事件发生在当前小时时，主码流 MP4 要等这个 1 小时文件写入完成后才会进入索引，因此：

- 事件条目、转述文字可以立即出现（建议外部设备在 POST 事件时带缩略图）；
- NAS 从主码流生成的“事件片段/缩略图”可能要等当前小时文件关闭后才有。

如果希望事件片段更快出现，可把 `SEGMENT_SECONDS` 改小，例如 300 或 60，代价是文件数量增加。Web 播放和导出会按真实片段时长处理，不要求必须 1 小时。

## 播放与导出

界面：

- `回放与导出`：选择 A/B 时间；
- `播放区间`：按需生成 HLS 会话；
- `快速导出`：原码流复制，起点落在关键帧；
- `精确导出`：重新编码，按选定的 A/B 时间切边。

浏览器播放说明：

- 4K HEVC 需要浏览器支持 HEVC 解码。部分 Chrome/Edge 在支持硬件 HEVC 的机器上可以播放，Safari 兼容性较好；
- 如果不能播放，勾选“兼容转码播放”，NAS 会生成 H.264 720p HLS。J3455 上转码较慢，不建议作为常态；
- 事件片段默认按 H.264 720p 生成，浏览器兼容性更好，但同样消耗 NAS CPU；
- 快速导出是 stream copy，不能保证帧级精确；精确导出会重编码。

对应接口：

```text
POST /api/play        { "start": "...", "end": "...", "transcode": false }
DELETE /api/play/{id}
POST /api/exports     { "start": "...", "end": "...", "exact": true, "height": 720 }
GET  /api/exports/{id}
GET  /api/exports/{id}/download
```

时间支持 ISO-8601（带时区）或 13 位毫秒时间戳。内部统一 UTC。

## 事件接入

外部检测设备检测到人，调用转述 API，得到文字后，把事件 POST 给本服务。

```http
POST /api/events
Authorization: Bearer <API_TOKEN>
Content-Type: application/json
```

```json
{
  "event_id": "yolo-20261217-100003-001",
  "camera_id": "camera1",
  "start": "2026-12-17T10:00:03Z",
  "end": "2026-12-17T10:00:06Z",
  "caption": "黑衣男子在床边拿起枕头",
  "caption_json": {
    "summary": "黑衣男子在床边拿起枕头",
    "actions": ["拿起枕头"],
    "objects": ["床", "枕头"]
  },
  "model": "mimo-vl",
  "person_count": 1,
  "confidence": 0.92,
  "source": "external-yolo",
  "thumbnail_base64": "<JPEG/PNG/WebP base64，可省略>"
}
```

字段说明：

- `event_id`：外部事件的幂等键。建议必填；重复 POST 同一 `event_id` 会更新文字/缩略图，不会重复插入；
- `start` / `end`：检测事件时间，**不是整个录像范围**。事件片段按这两个时间从主码流中截取；
- `caption`：转述 API 返回的文字；
- `thumbnail_base64`：可选，建议外部设备从子码流截取缩略图一起上传；不传时 NAS 会在主码流文件可用后自己截取；
- `source` / `model` 等字段只用于展示和追溯。

API Token：

- `.env` 里设置 `API_TOKEN` 后，`POST /api/events` 需要 `Authorization: Bearer ...`；
- 未设置时接口不鉴权，仅适合完全可信的局域网环境；
- Web 页面本身目前没有登录鉴权。

外部检测设备可直接使用 `scripts/post_event.py` 作为发送示例：

```bash
python scripts/post_event.py \
  --server http://NAS-IP:8080 \
  --token <API_TOKEN> \
  --event-id demo-1 \
  --start 2026-12-17T10:00:03Z \
  --end 2026-12-17T10:00:06Z \
  --caption "黑衣男子在床边拿起枕头" \
  --thumbnail event.jpg
```

主码流文件可用后，NAS 会：

1. 切出事件片段 `events/clips/<event_id>.mp4`；
2. 生成缩略图（如果外部没有带）；
3. 状态变为 `ready`，事件页显示“片段可用”。

如果外部没有提供缩略图，事件刚出现时会先显示占位图；等 1 小时录像文件关闭、索引完成后，缩略图和事件片段才会补齐。

## 事件页面

`/` 页面中的“事件”页签显示：

- 视频缩略图（右下角叠加片段实际起止时间）；
- 转述文字；
- 人物数量、事件日期、片段/缩略图状态；
- “播放片段”；
- “在回放中打开”（把 A/B 填回主回放页）。

事件页会自动刷新。

## 环境变量

常用项：

| 变量 | 默认 | 说明 |
|---|---|---|
| `APP_ROLE` | `all` | `web` / `recorder` / `all` |
| `RTSP_URL` | 空 | recorder 必需 |
| `CAMERA_ID` | `camera1` | 摄像头 ID |
| `CAMERA_NAME` | `室内监控` | 网页显示名 |
| `DATA_DIR` | `/data` | 容器内数据目录 |
| `DATA_HOST_PATH` | `./data` | Compose 中 NAS 主机目录 |
| `WEB_PORT` | `8080` | 主机暴露端口（容器内固定 8080） |
| `SEGMENT_SECONDS` | `3600` | 录像切片秒数 |
| `SEGMENT_AT_CLOCKTIME` | `false` | 按整点切分 |
| `API_TOKEN` | 空 | 事件接口 Bearer Token |
| `PLAYBACK_TRANSCODE` | `false` | 播放默认是否转码 |
| `HLS_SEGMENT_SECONDS` | `4` | HLS 分片秒数 |
| `MAX_HLS_SESSIONS` | `2` | 最大同时 HLS 会话数 |
| `EVENT_CLIP_ENABLED` | `true` | 是否自动生成事件片段 |
| `EVENT_CLIP_TRANSCODE` | `true` | 事件片段是否转 H.264 |
| `EVENT_CLIP_HEIGHT` | `720` | 事件片段高度 |
| `MAX_EXPORT_SECONDS` | `14400` | 单次导出最大时长 |

完整变量见 `.env.example` 与 `app/config.py`。

## 资源与部署建议

- 4K HEVC 主码流录像用 `-c copy`，CPU/内存压力低；不要把 `SEGMENT_SECONDS` 调小到极端值来替代转码；
- 浏览器播放 HEVC 的兼容性取决于客户端；NAS 转码 H.264 是 CPU 密集操作；
- 事件片段转码、A/B 精确导出和 HLS 转码都会争用 CPU。本服务默认只有一个媒体任务 worker，一次只处理一个导出/事件片段；
- J3455 这类低配 NAS 上建议保留 1 小时分片、关闭默认转码、按需转码；
- 容器内 root 用户用于兼容 TrueNAS 挂载目录权限。若你需要非 root 运行，请在 NAS 上调整数据集权限后自行覆盖镜像用户。

## 限制

- 当前版本只支持一个摄像头；
- 不包含人物检测和 VLM 调用；
- 没有自动清理旧录像或旧导出文件的保留策略；
- Web 页面没有登录鉴权；
- 默认使用 HLS，不使用 MPD/DASH；
- 没有对 4K HEVC 浏览器的兼容性作保证，必要时使用转码模式或外部播放器；
- 事件片段依赖主码流文件已写入完成并已建立索引，默认 1 小时分片下会有相应延迟。

## 本地开发测试

本仓库不附带录像样本。测试时把实际录像按上述目录结构和命名规则放到 `RECORD_DIR`，或自行用 FFmpeg 生成短测试片段。

```bash
python -m venv .venv
. .venv/bin/activate       # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m uvicorn app.web:app --host 0.0.0.0 --port 8080
```

启动后访问 `/docs` 查看所有 API；事件接口可以从 `scripts/post_event.py` 发起一次测试请求。
