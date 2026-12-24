# YOLO 监控服务（Phase 1 / 后端）

`tools/yolo_monitor` 是运行在 Debian YOLO 主机上的内部 FastAPI 服务，对 **camera2 子码流 `/stream2`** 做单路后台读取、YOLOv8n 人体检测与 YOLOv8n-pose 姿态检测，维护独立标定存储，按规则生成事件并可选调用图片转述 API，最后把事件 POST 到 NAS `/api/events`。

它不修改 NAS 运行时依赖：`ultralytics`/`torch` 只出现在本目录的 `requirements.txt`；顶层 `requirements.txt` 不包含它们。NAS Web 通过内部 HTTP + `YOLO_SERVICE_TOKEN` 代理本服务（由 Web 侧实现）。

## 1. 目录

- `app.py`：FastAPI 应用、Bearer 认证、内部接口、CLI 入口（`python -m tools.yolo_monitor.app`）
- `service.py`：后台单路相机循环、事件状态机（大动作/其他人/合并/冷却/峰值帧）、自动重标提案、caption、预览
- `calibration_store.py`：独立标定存储（`bed_roi` + `person_roi` + 可选 `other_person_roi`，**没有 `door_roi`**）
- `rois.py`：归一化 ROI 校验（坐标、面积、bed/person 覆盖、other_person 交叠）
- `detector.py`：YOLOv8n / YOLOv8n-pose 封装；`ultralytics`/`torch` **仅在实际推理时 lazy import**
- `camera.py`：OpenCV 单路 RTSP 读取（预览读取后台最近帧，绝不为请求新建连接）
- `native.py`：OpenCV/FFmpeg 原生 stderr（fd 2）隔离边界与网络源识别
- `vision.py`：Vision API 客户端构造、网格提案 prompt/解析、caption prompt
- `clip.py`：`/caption/clip` 的内存上传视频临时解码与 1–3 帧采样（临时文件立即删除，不入库）
- `nas.py`：带 Bearer Token、有限重试/退避、硬截止/禁重定向传输的 NAS 事件上报客户端
- `config.py`：严格 YAML 配置加载与校验（未知键拒绝）
- `config.example.yaml`：占位配置（不含任何真实 Key/RTSP 凭据/私有路径）
- `requirements.txt`：仅 YOLO 服务依赖（不要加到 NAS 顶层 `requirements.txt`）

旧的 `tools/camera_watch` 的 `door_roi`、`data/camera.json` 与参考帧不会成为本服务的标定；本服务默认存储在 `tools/yolo_monitor/data/`（已被 `.gitignore` 忽略，不要提交真实参考帧或图像）。

## 2. 快速启动（Debian / 本地）

```bash
# 1) 安装 YOLO 服务依赖（GPU 说明见第 7 节）
python -m venv .venv
.venv/bin/pip install -r tools/yolo_monitor/requirements.txt

# 2) 准备配置（占位值，不要把密钥写进文件）
cp tools/yolo_monitor/config.example.yaml tools/yolo_monitor/config.yaml

# 3) 只用环境变量提供秘密
export YOLO_SERVICE_TOKEN='<random-internal-token>'
export YOLO_CAMERA_SOURCE='rtsp://<user>:<password>@<camera-host>:554/<path>/stream2'
export NAS_API_URL='http://<nas-host>:<port>'
export API_TOKEN='<nas-event-ingest-token>'
export YOLO_VISION_API_KEY='<optional-vision-api-key>'   # 可不设；不设则 caption_configured=false

# 4) 启动内部服务（默认只监听 127.0.0.1:8000；按需用 --host 绑定内网地址）
.venv/bin/python -m tools.yolo_monitor.app --config tools/yolo_monitor/config.yaml --host 127.0.0.1 --port 8000
```

也可以用 `python -m tools.yolo_monitor`。未配置 `YOLO_SERVICE_TOKEN` 时应用拒绝启动；运行中 Token 被移除则所有请求返回 503。`/docs` 不暴露。

环境变量：

- `YOLO_SERVICE_TOKEN`（变量名可在配置 `service_token_env` 修改）：内部 API Bearer Token。
- `YOLO_CAMERA_SOURCE`（由配置 `source: "env:YOLO_CAMERA_SOURCE"` 引用）：camera2 子码流 RTSP URL；日志/错误只出现脱敏来源。
- `NAS_API_URL`、`API_TOKEN`（变量名可在 `nas.api_url_env` / `nas.api_token_env` 修改）：NAS 事件上报地址与 Token。任一缺失则 `nas_event_posting=false`，事件不阻塞检测循环。可选 `NAS_CAMERA_ID`（变量名 `nas.camera_id_env`）用于 `/status` 对比 `event_camera_id` 并提示不匹配；它不改变上报的 `event_camera_id`。
- `YOLO_VISION_API_KEY`（变量名可在 `vision.api_key_env` 修改）：Vision API Key，只从环境读取；无 Key 时 `caption_configured=false`，服务仍检测、仍 POST 事件，只是不带 caption。`vision.reasoning_effort` 支持 `none/low/medium/high`，与现有 `tools/camera_watch.api_client` 一致。

## 3. 内部 API

除特别说明外全部要求 `Authorization: Bearer <YOLO_SERVICE_TOKEN>`；所有错误响应是安全的 `{"detail": "<静态文本>"}`，不会回显请求体、Token、URL 凭据、图像或 Base64。

| 方法 | 路径 | 说明 / 响应 |
|---|---|---|
| GET | `/health` | `{status, running, model, pose_model, device, camera_connected, calibration_configured}` |
| GET | `/status` | `service_instance_id, lease_epoch, running, model, pose_model, device, device_degraded, device_note, camera_connected, last_frame_at, latest_frame_id, last_frame_age_seconds, stream_generation, current_calibration, pending_proposal, auto_recalibrate, auto_recalibrate_generation, caption_configured, nas_event_posting, last_error, camera_shifted, event_camera_id, stream_id, nas_camera_id, event_camera_id_matches_nas, camera_id_warning, frame_lease_count, frame_lease_max_count, frame_lease_max_ttl_seconds` 以及事件队列/丢弃/重试/caption/自动提案计数 |
| GET | `/preview?variant=current\|pending\|raw&proposal_id=...&lease_seconds=N` | JPEG（`Cache-Control: no-store`；`current/raw` 带 `X-Yolo-Frame-Id`）。只有带 `lease_seconds` 的 current/raw 预览才创建**有界帧 lease**，并额外返回 `X-Yolo-Frame-Lease: 1` 与 `X-Yolo-Frame-Lease-Ttl`；普通 current 预览不创建 lease。仅当前采集世代、已连接且新鲜的帧可创建 lease；断流/超龄预览仍返回 JPEG 但带 `X-Yolo-Frame-Stale: 1`，带 `lease_seconds` 则 409。`pending` 返回**该 pending 提案的参考帧**叠加 pending ROI，**不**使用最新帧/最新检测、也不创建 lease；无 pending、proposal_id 不匹配或参考帧损坏返回 409；不新建 RTSP；无帧返回 503 |
| GET | `/calibration` | `{camera_id, stream_id, event_camera_id, auto_recalibrate, auto_recalibrate_generation, current, pending, history}` |
| POST | `/calibration/propose/api` | 用 Vision API + 网格建议 `bed_roi/person_roi/other_person_roi`；**只生成 pending**，已有 pending 时返回 409（不覆盖）；返回 `{current, pending, auto_recalibrate, auto_recalibrate_generation}`；未配置/不可用/无帧 503 |
| POST | `/calibration/manual` | `{bed_roi, person_roi, other_person_roi?, actor?, frame_id}`；`frame_id` **必填字符串**，必须是当前实例仍有效的 lease（来自 `GET /preview?...&lease_seconds=N`，格式 `lease:<epoch>:<seq>`），不会回退最新帧/静默换帧；成功后该 lease 被消费，清空 pending；返回 `{current, pending, auto_recalibrate, auto_recalibrate_generation}` |
| POST | `/calibration/confirm` | `{"proposal_id": "...", "actor": "..."}`；只对与当前 pending 一致的 `proposal_id` 原子生效（版本 +1，记录 `confirmed_by/confirmed_at/last_operator`）；无 pending 或 ID 不匹配/基线变化/参考帧损坏返回 409 |
| POST | `/calibration/reject` | `{"proposal_id": "..."}`；只丢弃匹配的 pending；无 pending 或 ID 不匹配返回 409 |
| POST | `/auto-recalibrate` | `{"enabled": bool}`；仅切换自动重标开关（默认 false），每次切换递增 `auto_recalibrate_generation` |
| POST | `/caption/clip` | multipart：字段 `file` + 可选 `start_ms`/`end_ms`；采样 1–3 帧调用 caption API，返回 `{"caption": str, "frames": n}`；未配置 caption 503 |

`current`/`pending` 条目（扁平结构，非嵌套）：

```json
{
  "version": 1,
  "proposal_id": "p1-0123456789ab" ,
  "base_version": 0,
  "auto_generation": 0,
  "bed_roi": [0.1, 0.2, 0.9, 0.9],
  "person_roi": [0.2, 0.3, 0.8, 0.85],
  "other_person_roi": null,
  "confidence": 0.9,
  "source": "manual|api|auto",
  "reference": {"path": "refs/ref_....jpg", "sha256": "...", "lighting": "unknown"},
  "confirmed_by": "web",
  "confirmed_at": "2026-01-02T03:04:05Z",
  "last_operator": "web",
  "created_at": "2026-01-02T03:04:05Z"
}
```

pending 必有 `proposal_id`、`base_version`、`auto_generation`；`confirmed_by/confirmed_at` 为 `null`。提案 ID 由持久化序号 + 随机数组成，拒绝/确认后不可复用。`actor` 只接受 `[A-Za-z0-9_.@-]{1,64}`，是操作者标签而非安全身份。

请求体字段严格校验：未知字段（包括 `door_roi`）返回 422，校验错误响应固定为 `{"detail": "invalid request"}`。`/caption/clip` 上传大小受 `vision.max_clip_bytes` 限制（超限 413），非法媒体/范围 422，caption 上游失败 502。

## 4. 标定存储与自动重标

- 独立 JSON（`schema_version: 1`）：`camera_id`、`auto_recalibrate`、`auto_recalibrate_generation`、`proposal_sequence`、`current`、`pending`、`history`。
- 原子写入（同目录临时文件 + fsync + `os.replace`），写入前重新读取并校验磁盘快照；损坏/非法 JSON 拒绝加载，也拒绝覆盖（返回安全 500，文件保持原样）。
- `current` 变更时旧值进入 `history`（上限 50）；版本号只增；`pending.base_version` 必须等于当前版本、`pending.version == current.version + 1`，否则视为损坏/过期（confirm 返回 409）。
- 参考帧保存在 `reference_dir`（必须位于 store 目录内），文件名随机且独占创建，不覆盖已有文件；读取时校验路径边界（拒绝绝对路径、`..`、符号链接逃逸）与 SHA-256。手动应用、确认、拒绝都会重新校验 pending/current 参考帧完整性；无效则 409/拒绝应用。
- **API 提案与自动提案都只写 `pending`**，不会自动覆盖 `current`，且已有 pending 时拒绝新提案（409 / 自动跳过）；只有确认（confirm）或手动保存（manual）才应用。
- 提案绑定 `proposal_id`、参考帧、`base_version` 和 `auto_generation`。`auto_recalibrate` 默认 false；开启后相机位移（复用 `tools.camera_watch` 的 ORB/仿射/单应性可靠运动评估）只触发自动提案为 pending；已有 pending 时不重复调用；关闭后不再发起新调用，已发出但迟到的结果因开关世代/基线/pending 检查失败而被丢弃。
- 手动标定必须先通过 `GET /preview?...&lease_seconds=N` 获取 lease（返回 `X-Yolo-Frame-Id`），再把该 `frame_id` 提交给 `POST /calibration/manual`。lease 保存操作员实际看到的源帧，持续采集推进后旧 lease 仍保存原帧；每次 lease 调用获得独立 `frame_id`（同一源帧可重复租用，互不覆盖）。lease ID 是字符串并绑定服务进程随机 epoch：`lease:<epoch>:<seq>`（epoch 12 字节随机十六进制，每次启动重新生成）；普通预览的 `X-Yolo-Frame-Id` 为 `lease:<epoch>:frame:<n>`，不能当 lease 使用。`/status` 返回 `lease_epoch` 与 `service_instance_id`（同一当前 epoch），lease epoch 变化说明服务重启，旧浏览器持有 ID 在新实例会被 409 拒绝，不合法的 `frame_id` 返回 422。仅当前采集世代、`camera_connected=true` 且帧龄不超过 `camera.manual_frame_max_age_seconds` 的帧可创建 lease；断流/`process_frame_gap` 后普通预览仍可显示旧帧但带 `X-Yolo-Frame-Stale: 1`，创建 lease 返回 409，直到收到新世代第一帧才恢复。未知/被淘汰/断流/已消费 lease 返回 409；过期（TTL 到期，保留短暂 tombstone）返回 410；缺 `frame_id` 或格式非法返回 422。lease 数量受 `camera.frame_lease_max_count` 限制、TTL 受 `camera.frame_lease_max_ttl_seconds` 限制且不因轮询续期；成功消费，停止清空。
- 无旧标定时服务等待 Web/API 标定，不猜测 `person_roi`；API 提案无帧或 Vision 未配置时明确返回 503。

## 5. 检测与事件规则

- 一个后台采集线程只打开一个 `OpenCvFrameSource`（camera2 `/stream2`），失败后有限次数重连；HTTP 请求只读后台最近帧。所有 OpenCV/FFmpeg open/read/release/重连都处于原生 stderr 隔离边界内，网络源必须带显式 open/read timeout，不保留无超时回退。
- 采集/检测与外部 I/O 解耦：事件 caption/NAS 由有界事件队列（`events.event_queue_maxsize`）+ worker 处理，自动提案由单独 worker 串行调用 Vision。caption/NAS/自动提案阻塞或重试不会停止采集线程读帧和更新预览；队列满/丢弃/失败有指标（`event_queue_size/capacity`、`events_queued/posted/failed/dropped*`、`caption_calls/failures`、`auto_*`）。
- 默认 `nas_event_posting=false` 时直接丢弃事件，不向 Vision 发送待丢弃图像。断流/停止会按最后可证实活动帧结束活动事件并尝试结算队列；事件队列只在内存中，进程重启/停机会丢失尚未成功 POST 的事件，NAS 有限重试耗尽后事件被丢弃并记录——不承诺跨进程可靠送达。
- 主人物：与 `person_roi` 覆盖比例 ≥ `events.person_roi_min_overlap` 的最高置信度人体框；无主人物但检测到人时仍可作为事件候选。
- 大幅动作（`bed_motion`）：主人物姿态关键点平均位移（优先，需 ≥ `keypoint_min_visible` 个可见点）、bbox 中心/面积变化；无姿态时用 `person_roi` 内帧差兜底。连续 `bed_motion_confirm_frames` 帧确认。
- 其他人进入（`other_person`）：人数超过 `baseline_persons`，或有人在 `person_roi`/`other_person_roi` 之外，或主人物缺失但检测到人；没有 `door_roi`。连续 `other_person_confirm_frames` 帧确认。
- 事件合并：同一时间窗口内的两类触发合并为一条事件，`event_types` 为 `["bed_motion","other_person"]` 等有序列表；`end_grace_seconds` 无活动后结束，`cooldown_seconds` 内不新建事件，`max_duration_seconds` 强制结束。
- 峰值帧：按运动分数、bbox 面积、置信度、清晰度评分，保留评分最高的一帧 JPEG 作为 `thumbnail_base64`（不保留原始录像）；JPEG 会压缩/缩放确保不超过 `events.max_thumbnail_bytes`（默认 2 MiB，即 NAS 缩略图上限），无法压到上限内时省略缩略图但仍上报事件。
- 事件结束才 POST `{nas_api_url}/api/events`（`Authorization: Bearer <API_TOKEN>`）：`camera_id`（= `event_camera_id`，默认 camera1）、`external_id`（前缀使用 `stream_id` camera2）、`start`/`end`（ISO-8601 UTC，**毫秒精度**）、`person_count`、`confidence`、`source: "yolo-monitor"`、`event_types`、`thumbnail_base64`，可选 `caption`/`caption_json`。单帧/同秒事件的最小正时长为 `events.min_event_duration_ms`（默认 1 ms），`end > start`；事件时长以单调时钟计算再映射到 start 墙钟，时钟回拨不会产生倒置区间。**caption 未配置/失败/为空时仍 POST，只是不带 caption 字段**。NAS 未配置/不可达/返回失败只记录脱敏错误，不崩溃；有限重试由 `nas.max_retries` 控制，同一 `external_id` 幂等。
- `event_camera_id` 是上报 NAS 的 `camera_id`，必须等于 NAS 的 `CAMERA_ID`（NAS 默认 `camera1`）；`stream_id`/`camera_id` 保留 camera2 子码流/源标识。不会为凑 ID 重命名既有录像目录，也不做静默映射。`/status` 返回 `event_camera_id`/`stream_id` 以及可选的 `nas_camera_id`（来自 `NAS_CAMERA_ID` 环境变量）和 `event_camera_id_matches_nas`/`camera_id_warning`；若 NAS 配置为 camera2，请显式配置 `event_camera_id: "camera2"`。
- `POST /caption/clip` 的上传视频仅在系统临时目录短暂落盘供 OpenCV 解码，随后立即删除；不保存原始 clip，不写 Base64/凭据日志。

## 6. 配置

见 `config.example.yaml` 全部注释。关键项：

- `source`: 默认 `env:YOLO_CAMERA_SOURCE`（也支持 `${VAR}`）；示例注释给出 `/stream2` 形态，但文件内不含真实凭据。
- `stream_id`/`camera_id`: 保留 camera2 源/标定标识；`event_camera_id`（默认 camera1）必须等于 NAS `CAMERA_ID`，可用 `NAS_CAMERA_ID` 环境变量让 `/status` 对比并告警。不要为对齐 ID 重命名既有录像目录。
- `camera.frame_lease_max_count` / `camera.frame_lease_max_ttl_seconds`: 手动标定帧 lease 数量上限（默认 8）与 TTL 上限（默认 30 秒）；`lease_seconds` 超过上限会被截断。`camera.manual_frame_max_age_seconds` 控制允许被租用的源帧最大年龄（默认 5 秒，超龄的仅显示为 stale 预览，不再创建 lease）。
- `models.device`: `auto` / `cpu` / `cuda:0`；不可用时降级 CPU 并在 status 的 `device_degraded/device_note` 与启动日志记录。
- `models.detector_path`/`pose_path`: 默认 `yolov8n.pt` / `yolov8n-pose.pt`（Ultralytics 加载；部署时可指向本地模型文件）。
- `events.*`、`roi_limits.*`：确认帧数、阈值、冷却、最长事件、最小正时长、峰值 JPEG 上限（≤2 MiB）、有界事件队列容量、停机结算时限、面积/交叠限制。
- `nas.*`: API URL Token 环境变量名、可选 NAS camera ID 环境变量名、超时、有限重试与响应大小上限。
- `vision.*`: OpenAI 兼容端点、模型、API Key 环境变量名、`reasoning_effort`、网格、超时、clip 上限与 1–3 帧采样上限。

未知配置键、重复 YAML 键、非法值、明文 `http` Vision URL（除非 `allow_http: true`）、含凭据的 URL 都会被拒绝。

## 7. GPU（后续步骤，本阶段不执行）

- 本阶段只安装/测试 CPU 与 fake detector；不安装 NVIDIA 驱动/CUDA，不改系统 apt，不重启服务器。
- 后续在 Debian 服务器（GTX 1050 / Pascal）先装匹配驱动，再装 CUDA 版 torch（例如按 PyTorch 官方 index 选择与驱动匹配的 cu118/cu121 wheel，覆盖 `requirements.txt` 中默认 torch wheel），安装 `tools/yolo_monitor/requirements.txt` 其余依赖。
- 将 `models.device` 设为 `cuda:0`（或 `auto`），启动后查看 `/status` 的 `device`/`device_degraded`/`device_note`；若 CUDA 不可用会自动降级 CPU 并记录，不会崩溃。
- 模型文件可预先放到本机目录并在配置中写绝对路径，避免运行时下载。

## 8. 测试

YOLO 测试全部使用 fake detector/pose、fake camera/frame source、fake Vision API、fake NAS HTTP；不下载模型、不依赖 torch/ultralytics/GPU/网络/真实凭据。

```powershell
# 仅新增 YOLO 测试（PowerShell 先收集文件名；或直接列文件）
$files = Get-ChildItem tests/test_yolo_*.py | ForEach-Object { $_.FullName }
.\.venv\Scripts\python.exe -m pytest @files -q

# 现有视觉/相关测试
.\.venv\Scripts\python.exe -m pytest tests/test_vision_*.py -q

# 全量（显式排除读取私有部署配置的用例；不要直接跑无过滤 pytest）
.\.venv\Scripts\python.exe -m pytest --deselect tests/test_deploy_static.py::test_truenas_custom_app_yamls_are_self_contained -q
```

Linux：`.venv/bin/python -m pytest tests/test_yolo_*.py -q`（shell 会展开 glob）。

测试覆盖：标定 schema/API 提案 pending/确认/拒绝/手动直应用/自动开关；提案 ID 与参考帧/基线/开关世代绑定、交错确认 409、迟到自动结果丢弃、待确认参考帧预览；手动标定帧 lease（持续采集后旧 lease 仍保存原帧、两 lease 不串帧、过期/缺失/未知/断流拒绝、数量与 TTL 上限、普通预览不建 lease、服务重启后旧 epoch lease 被拒而新客户端可用）；大动作（姿态与 bbox/帧差兜底）、其他人（人数/位置）、合并、冷却、峰值帧与 2 MiB 限制、caption 可选与失败仍 POST、NAS 失败/重试与不可达；有界事件队列/丢弃指标、阻塞 caption/NAS 时采集与预览不中断、断流/停止结算、无 NAS 不调用 Vision；服务认证/无 Token 拒绝/Token 不泄漏/ROI 与路径校验/预览不新建连接/单路相机循环；原生 stderr 隔离（虚构 backend 写 fd 2 凭据不泄漏）、网络源无超时回退拒绝、CLI 先检查 Token；真实 YOLO payload 经真实 NAS ASGI + 临时 DB 的单帧/同秒/短事件/无或失败 caption/同 ID 重放；配置严格校验、设备降级、lazy import、Vision 提案解析、clip 采样与错误脱敏。

## 9. 安全与限制

- 所有内部 API（含 `/health`、`/status`、`/preview`）都要 Bearer Token；Token 只从环境变量读，不进配置对象、不回显、不写日志。
- 错误与日志只记录安全静态文本/异常类型名；不记录 Token、API Key、URL 凭据、图像 Base64、caption 外部自由文本或请求体。OpenCV/FFmpeg 的原生 fd 2 输出在 open/read/release/重连期间被隔离到空设备，不把 RTSP URL 交给原生日志；CLI 先检查服务 Token 再构建真实依赖；Uvicorn 关闭 access log 并降低日志级别，应用错误统一为安全静态详情。
- 不新增公网入口；NAS Web 负责登录会话、CSRF、审计与把会话用户作为 `actor` 传入。
- 不在本服务保存原始事件录像；只保存标定参考帧与事件峰值帧（内存中用于上报）。参考帧包含隐私，运行目录（`tools/yolo_monitor/data/`）不要提交。
- 标定存储为单进程单写者（store 内有锁并做并发快照冲突检测）；不要让多个服务进程共享同一 store 写入。
- 未确认的 pending 不生效；自动重标默认关闭；损坏标定文件不会被静默覆盖。
