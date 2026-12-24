# YOLO 监控、标定确认与事件上报协作契约

本文件是本次 YOLO 功能的共同约束。开始前请完整阅读本文件、现有 `tools/camera_watch`、`app/`、`static/`、`tests/` 和当前工作树。

## 0. 范围与用户决定

**用户已确认：**

- 检测服务使用 **YOLOv8n + YOLOv8n-pose**；后续在 Debian 服务器的 GTX 1050 上装驱动走 GPU；本阶段先写代码/测试，不安装驱动、不部署。
- 摄像头使用 **camera2** 的 RTSP 子码流；原有 camera_watch 的 `door_roi` 不保留。
- ROI 标定至少包含：
  - `bed_roi`：床区；
  - `person_roi`：床上主人物区域；
  - `other_person_roi`：可选，其他人常出现区域（用于其他人进入判断；没有时按人数/位置兜底）。
- 标定方式：API 建议和 NAS Web 手动画框都支持。
- 人工确认：
  - **API 标定**生成 pending 提案，必须在 Web 确认后才生效；
  - **自动重标定**是 Web 可开关的可选项；开启后由相机位移触发的 API 提案同样是 pending，必须确认，不能自动覆盖；
  - **Web 手动标定**由操作员在页面画框并点击“保存并应用”，该动作即人工确认；手动保存后直接应用（并记录 `confirmed_by/last_operator`）。
- 图片转述模型是**可选**的：
  - 无转述模型时仍把事件 POST 到 NAS `/api/events`，只是不生成/不携带描述；
  - 在 NAS 事件页，用户可手动编辑描述，也可选中事件片段重新提交给图片转述 API 后更新；
  - 转述 API 缺失/失败时不得阻塞事件上报。
- Web 界面集成到**现有 NAS Web 登录后**，不新建公网入口；YOLO 服务在 Debian 服务器上通过内部 HTTP API 被 NAS 代理。
- 自动重标定默认关闭（安全）；Web 页面可开启/关闭。

**不做：**

- 不在此阶段安装 NVIDIA 驱动/CUDA、不改系统 apt、不重启 Debian 服务器；GPU 驱动安装和真实部署另办。
- 不修改录像/切片核心逻辑；NAS 继续负责主码流录像、事件 clip、缩略图和事件存储。
- 不把 ultralytics/torch 加入 NAS 运行时镜像；它们只属于 YOLO 服务依赖。
- 不读取/打印/修改 `truenas-custom-app.yml`、`run.ps1`、`HANDOFF.txt`；不使用真实 API Key/摄像头凭据做单元测试。
- 不让 API /自动标定未经确认就覆盖当前 canonical 标定。
- 不实现任意录像时间段的剪辑导出；重新转述的目标是事件 clip 内可选片段（默认整个事件 clip）。

## 1. 角色与文件所有权

| 角色 | 模型 | 可写文件 |
|---|---|---|
| lead | 当前会话 | 本契约、最终集成/提交 |
| impl-yolo | `wb/deepseek-v4.1-flash` | `tools/yolo_monitor/**`（新建）、`tests/test_yolo_*.py`（新建）、`tools/yolo_monitor/requirements.txt`、必要的 `tools/camera_watch` 复用只读 |
| impl-yolo-web | `wb/deepseek-v4.1-flash` | `app/config.py`、`app/db.py`、`app/web.py`、`app/templates/index.html`、`static/app.js`、`static/style.css`、`tests/test_yolo_web*.py`（新建）、现有相关测试的非破坏性更新、`.env.example`/`README.md` 的必要说明、公开 `docker-compose.yml`/`docker-compose.all.yml` 的 YOLO env 入口（不写死 Token，不触碰任何 `truenas-custom-app*.yml`） |
| auditor-yolo | `packycode/gpt-6.2-sol` | 只写 `YOLO_MONITOR_AUDIT.md`；不改代码/测试/配置/依赖 |

- 不跨所有权改文件；需要别人改时通过 lead 协调。
- 所有实现/审计 agent 不执行 `git commit` / `git reset` / `git checkout` / `git stash` / `git clean`；由 lead 统一提交。
- 只暂存/提交本次功能相关文件；私有文件保持未提交；不要提交 `tools/camera_watch/data/` 或任何摄像头图像/密钥。

## 2. 总体架构

```text
camera2 /stream2 (RTSP)
        |
        v
YOLO 服务（Debian，tools/yolo_monitor，FastAPI + 后台检测线程）
  - YOLOv8n 人体检测 + YOLOv8n-pose 姿态
  - bed/person/other_person ROI、相机运动与自动重标提案
  - 事件状态机、峰值帧、可选 caption API
  - POST 到 NAS /api/events（带 API_TOKEN）
        ^
        | 内部 HTTP + YOLO_SERVICE_TOKEN
        |
NAS Web（现有 app/web.py，登录/CSRF/审计）
  - 代理 YOLO 状态/预览/标定/确认/自动开关
  - 事件描述编辑、选中事件 clip 片段重新转述
```

- YOLO 服务只监听本地/内网；不直接暴露给公网；NAS Web 是唯一用户界面。
- YOLO 服务不依赖 NAS 数据库；NAS 不依赖 torch/ultralytics。
- 标定当前值、pending 提案、参考帧和自动开关保存在 YOLO 服务自己的版本化存储中（独立于旧 `tools/camera_watch/data/camera.json`）。
- 旧 camera_watch 的床/门标定保留为已有原型；YOLO 使用新的 bed/person/other_person 标定，不保存 `door_roi`。

## 3. YOLO 服务内部 API

除特别说明外，所有接口要求 `Authorization: Bearer <YOLO_SERVICE_TOKEN>`（Token 从环境变量读取，不在日志/错误中输出；未配置 Token 时服务拒绝启动或拒绝所有请求）。

### 3.1 状态与预览

- `GET /health`：进程/模型/相机状态；不返回密钥。
- `GET /status`：返回：
  - `running`、`model`、`device`、`camera_connected`、`last_frame_at`；
  - `current_calibration`（bed_roi/person_roi/other_person_roi/version/confidence/reference/confirmed_by/last_operator）；
  - `pending_proposal`（如有；不含原始图像）；
  - `auto_recalibrate`（bool）；
  - `caption_configured`（bool）、`nas_event_posting`（bool）；
  - 最近错误摘要（脱敏，不含凭据/Base64）。
- `GET /preview`：返回最新 camera2 帧的 JPEG，默认叠加当前 YOLO 检测框（person）与当前 ROI；可带 `?variant=current|pending|raw`。预览读取的是后台线程最近帧，不得为每个请求新建 RTSP 连接。

### 3.2 标定

- `GET /calibration`：当前标定与 pending 提案（不含原始帧）。
- `POST /calibration/propose/api`：用 Vision API（带网格）对当前帧给出 bed/person/other 建议；生成 **pending** 提案；不得写 current；API 不可用时返回明确错误/503。
- `POST /calibration/manual`：Web 手动标定；body：`bed_roi`、`person_roi`、`other_person_roi`（可选/null）；校验后直接成为 current（这是人工确认），保存参考帧/版本并记录 `confirmed_by`（如 `web`）。不得记录自由文本凭据；只接受归一化 ROI。
- `POST /calibration/confirm`：把 pending 提案变为 current；无 pending 返回 409。需要记录确认时间/操作者（Web 会话用户可传 `actor`，但不作为安全身份）。
- `POST /calibration/reject`：丢弃 pending；无 pending 返回 409。
- `POST /auto-recalibrate`：body `{"enabled": bool}`；只修改自动开关；开启后相机位移触发的 API 提案仍为 pending，不能自动应用。关闭后不自动调用 API。
- 校验：归一化坐标、面积/交叠/几何合法性；`bed_roi`/`person_roi` 必填，`other_person_roi` 可空；不得保留 `door_roi`。
- 相机位移检测：可复用 `tools.camera_watch` 的 ORB/homography/SSIM 逻辑或等价实现；触发自动提案时只创建 pending，不写 current。

### 3.3 图片转述与重新转述

- 服务配置可选 caption API（复用 `tools.camera_watch.api_client`/`VisionApiClient`；支持 `reasoning_effort` 配置；API Key 只从环境变量读取）。
- 事件生成时，如 caption 已配置：对峰值帧调用 API；失败/超时/无配置时省略 caption，**事件仍 POST 到 NAS**。
- `POST /caption/clip`（multipart 视频文件 + 可选 `start_ms`/`end_ms`）：从事件 clip 中选帧（建议 1–3 帧，默认整个 clip）调用 caption API，返回 `{"caption": "...", "frames": n}`；caption API 未配置返回 503；不上传/保存原始 clip，不写日志中的 Base64/凭据。
- caption API 参数、模型名、Key 环境变量、token 限制、reasoning_effort 与现有原型一致；无 Key 时 caption_configured=false，服务仍可检测/上报事件。

## 4. YOLO 检测与事件规则

- 模型：Ultralytics YOLOv8n（人体检测）与 YOLOv8n-pose（关键点）；`device` 可在 `cpu`/`cuda:0`/`auto` 配置；GPU 不可用时明确降级 CPU 并记录（不崩溃）。模型文件路径可配置；测试不得依赖真实模型下载。
- 相机：camera2 子码流（用户已确认 `/stream2`）；只用一个后台 RTSP 读取循环，不额外开连接。
- 主人物：在 `person_roi` 内/与其有足够重叠的人体检测；无主人物但检测到人时可作为事件候选。
- 大幅动作：用 YOLOv8n-pose 关键点位移/速度、bbox 中心/面积变化和必要的光流/帧差判定；阈值/连续确认/冷却/最大事件时长可配置；需要保留“动作峰值帧”。
- 其他人进入：检测到额外人（人数 > 基线）或人体落在 `person_roi`/`other_person_roi` 之外；没有 door_roi；阈值、持续时间、冷却可配。
- 事件类型：`bed_motion` / `other_person`（可同时发生则合并为一条，带类型列表/优先级）。
- 峰值帧：按运动分数、bbox 面积、置信度和清晰度选 1 张；作为 `thumbnail_base64` 上报；事件结束才 POST（或按明确的 start/end 状态）。
- 事件输出到 NAS：
  - `POST {nas_api_url}/api/events`，`Authorization: Bearer <NAS_API_TOKEN>`；
  - 字段：`camera_id`（camera2）、`external_id`（唯一）、`start`/`end`、`person_count`、`confidence`、`source`（固定 `yolo-monitor` 等安全标识）、`thumbnail_base64`、可选 `caption`/`caption_json`；
  - **caption 未配置/失败时仍必须 POST 事件，只是不发送 caption**。
  - NAS 未配置/不可达时不得崩溃；重试/退避有限，日志脱敏。
- 事件不应重复 POST；相同 external_id 的更新应幂等；页面可后续编辑/重新转述。

## 5. NAS Web 集成

### 5.1 配置

在 `app/config.py` 增加（均来自环境变量，不写入仓库真实值）：

- `YOLO_SERVICE_URL`（例如内网地址；空则 YOLO 功能显示未配置）；
- `YOLO_SERVICE_TOKEN`（内部服务 Token；不要回显/写日志）；
- `YOLO_SERVICE_TIMEOUT_SECONDS`（默认合理值如 10）；
- 可选：`YOLO_CAPTION_TIMEOUT`/`YOLO_PREVIEW_TIMEOUT` 等。

`.env.example`、`README.md` 记录配置；Docker Compose 如适用只通过 env 传入；不要把 Token/Key 写入示例。

### 5.2 代理 API（都要求登录会话 + CSRF，写操作审计）

- `GET /api/yolo/status`
- `GET /api/yolo/preview`（代理 JPEG，响应类型 image/jpeg；不得缓存 `public`）
- `POST /api/yolo/calibration/api`（触发 pending 提案）
- `POST /api/yolo/calibration/manual`（转发手动 ROI；人工确认后应用）
- `POST /api/yolo/calibration/confirm`
- `POST /api/yolo/calibration/reject`
- `POST /api/yolo/auto-recalibrate`
- 代理将 NAS 会话用户作为 `actor`/操作者传给 YOLO 服务；NAS 负责最终审计记录。
- YOLO 服务不可达时返回明确 502/503，不能泄露内部 Token/服务端 URL 中的凭据；不要因服务不可用崩溃。

### 5.3 用户界面

- 新增 YOLO 页签/面板（登录后可见）：
  - 显示 camera2 预览、YOLO 人体框、当前 ROI；显示模型/相机/自动重标状态；
  - **手动标定**：在预览上画 bed/person/other_person（可选）框；提交“保存并应用”；显示合法性错误；保存后刷新 current；
  - **API 标定**：按钮触发 API 建议；显示 pending 提案（当前 vs 提案/预览）；
  - **人工确认**：pending 显示“确认应用/拒绝”；确认后才替换 current；自动重标开关可切换；未确认不生效；
  - 不提供 door ROI；
  - 预览/状态轮询要节制，页面隐藏/离开时停止；不得每个轮询新建 RTSP。
- 事件页（现有事件对话框/列表）：
  - 显示/编辑 caption；保存调用 `POST /api/events/{id}/caption`；
  - 对已 ready 的 event clip 提供“重新转述”：可输入/选择片段起止（默认整个 clip），调用 `POST /api/events/{id}/recaption`；展示新描述；失败显示明确错误（如无转述模型、clip 未 ready）；
  - 用户手动编辑与重新转述都走登录/CSRF/审计。
- Web 交互不能把 YOLO Token、API Key 或事件 clip 文件路径发到浏览器。

### 5.4 事件描述编辑与重新转述

- 新增 session 保护的 `POST /api/events/{event_id}/caption`：body `caption`（以及可选 `caption_json`）；校验长度/类型；更新事件；审计 `event.caption`；不触发外部 API。
- 新增 session 保护的 `POST /api/events/{event_id}/recaption`：body 可选 `start_ms`/`end_ms`；要求 event clip ready；读取对应 clip 文件，转发到 YOLO 服务 `/caption/clip`；成功则更新 caption/caption_json；失败保留旧描述并返回错误；审计 `event.recaption`。
- 若 caption API 未配置：recaption 返回 503/明确错误；手动编辑仍可用。
- 重转述不得修改事件起止/缩略图/日志中的自由文本；请求体/响应不含原始视频 Base64 到日志。

## 6. 数据模型与持久化

- YOLO 服务标定 JSON（建议 schema_version=1，独立路径）：
  ```json
  {
    "schema_version": 1,
    "camera_id": "camera2",
    "auto_recalibrate": false,
    "current": {
      "version": 1,
      "bed_roi": [0.0, 0.0, 1.0, 1.0],
      "person_roi": [0.25, 0.5, 0.75, 1.0],
      "other_person_roi": null,
      "confidence": 0.9,
      "source": "manual|api|auto",
      "reference": {"path": "...", "sha256": "...", "lighting": "unknown"},
      "confirmed_by": "web",
      "confirmed_at": "ISO8601",
      "created_at": "ISO8601"
    },
    "pending": { ...同构，含 source/confidence ... } | null,
    "history": []
  }
  ```
- 原子写入、版本校验、回滚（至少保留当前/历史版本）、pending 不覆盖 current；参考帧保存不覆盖现有文件，路径边界/符号链接保护；损坏文件拒绝加载。
- 事件 POST 的 `external_id` 唯一；不在本地永久缓存原始视频（YOLO 服务只保留必要的峰值/参考帧，遵守留存配置）。
- 旧 `tools/camera_watch/data/` 中的 camera2 床/门标定不自动成为 YOLO 的 person/bed 标定；YOLO 服务启动时若无 current，则等待 Web/API 标定，不猜测 person ROI。

## 7. 安全

- YOLO 服务：Token 认证；不暴露 API Key/Token/完整请求头/图像 Base64/RTSP 凭据；RTSP/API URL 脱敏；错误只返回安全文本。
- NAS Web：新增路由必须经过现有登录中间件；所有 POST 需要 CSRF `X-Requested-With`；审计记录所有标定/确认/自动开关/描述编辑/重新转述；未知/非法输入不得回显密钥。
- 图片/视频/参考帧含个人隐私：不上传到仓库；YOLO 服务日志不写图像/Base64；事件 clip 只通过已认证的代理路径处理。
- 依赖隔离：`ultralytics`/`torch` 只在 YOLO 服务 requirements；NAS 运行时不需要它们；不要修改 NAS 运行时 `requirements.txt` 来加 YOLO 依赖（NAS 代理用标准库或已批准的轻量 HTTP 客户端）。
- 不允许通过 Web 任意路径读取文件；事件 clip 路径只从数据库记录解析并校验。
- 失败/超时/不可达必须安全降级，不崩溃/不泄露。

## 8. 测试要求

- YOLO 服务测试（`tests/test_yolo_*.py`）：
  - 使用 fake detector/pose、fake camera/frame source、fake Vision API、fake NAS HTTP；**不下载真实模型、不连接真实 RTSP/API**；
  - 标定 schema/API 建议/pending/confirm/reject/manual apply/auto toggle；无 door；
  - 事件逻辑：大动作、其他人进入、合并、冷却、峰值帧、caption 可选/失败仍 POST、NAS 不可达/重试;
  - 服务认证（无 Token 拒绝）、路径/ROI 校验、错误脱敏、预览不新建连接；
  - 如写真实 YOLO smoke，必须默认跳过或显式标记，不能依赖 GPU/网络。
- NAS Web 测试（`tests/test_yolo_web*.py`）：
  - 代理 YOLO 状态/预览/API/手动/确认/拒绝/自动开关；使用 fake YOLO 服务（monkeypatch HTTP），不连真实服务；
  - 未登录 401/302、无 CSRF 403、审计记录；YOLO 不可达 502/503 安全；
  - 事件描述编辑/重新转述：clip 未 ready、clip ready、caption API 缺失、YOLO 失败、成功更新；CSRF/审计；
  - 不破坏现有登录、用户、审计、事件、静态资源测试。
- 现有测试全量通过（排除私有 `truenas-custom-app.yml` 用例）；新增测试在 `.venv` 可运行，无真实网络/摄像头/密钥。
- 运行方式写入 README。

## 9. 验收

- YOLO 服务/Web 代理/事件描述编辑与重新转述全部实现；测试通过。
- 无 caption 模型时仍 POST 事件；无 API/自动标定不自动覆盖；API/自动提案必须确认；Web 手动标定有明确应用动作。
- 现有 NAS 认证/审计/CA 缓存/事件/媒体功能不回归；NAS 运行时无 ultralytics/torch。
- 独立审计（packycode/gpt-6.2-sol）写 `YOLO_MONITOR_AUDIT.md`；无阻塞后 lead 提交。
- GPU 驱动/CUDA 安装与 Debian 实际部署是后续独立步骤；本阶段代码必须能在 CPU/fake 测试下运行，并为 CUDA 留配置。

## 10. 阶段建议

- **Phase 1**：YOLO 服务 + 标定/提案/确认/自动开关 + 事件检测/可选 caption + NAS API 代理 + 测试。
- **Phase 2**：NAS Web 页面（手动画框/确认/自动开关）、事件描述编辑/重新转述、审计与回归。
- 两阶段可在同一契约下并行，但先保证内部 API 形态稳定；Phase 2 不得声称已有真实 YOLO 模型/GPU 验证。
