# 摄像头标定失效检测与自动重标定原型协作契约

本文件是本次本地原型的共同约束。所有参与者开始前必须先读本文件和仓库当前代码。

## 0. 范围

**要做：**

- 在 `tools/camera_watch/` 下实现一个可本地运行的 Python 原型，用于：
  - 相机位置变化/标定失效检测（背景特征匹配 + 单应矩阵 + SSIM/结构相似度）；
  - 小幅移动时用 homography 变换现有床区/门口 ROI；
  - 大幅移动或标定失效时触发自动重标定；
  - 通过给参考帧叠加网格并调用图片转述 API 的方式，得到 `bed`/`door` ROI；
  - 多帧一致性/置信度校验、自动接受或进入人工确认；
  - 配置版本化、原子写入、回滚。
- 提供 CLI 和本地测试；测试用合成图片/视频和 mock API，**不连接真实摄像头、不调用真实 API、不使用真实凭据**。
- 依赖只进入 `tools/camera_watch/requirements.txt` 和 `requirements-dev.txt`；不加入 NAS 运行时 `requirements.txt`。

**不做：**

- 不改 `app/`、`static/`、`docker-compose*.yml`、NAS 数据库/API、README 的既有功能。
- 不实现 YOLO/姿态/事件流水线（下一阶段）；本原型只做相机标定失效检测与自动重标定。
- 不部署到 Debian 服务器，不访问 `192.168.1.200`，不修改 NAS。
- 不读取/修改/暂存/提交 `truenas-custom-app.yml`、`run.ps1`、`HANDOFF.txt`。
- 不把 API Key、RTSP 凭据或参考帧 Base64 写入日志、报告或仓库。
- 不引入 NAS 运行时新依赖；OpenCV/NumPy 只用于本地原型和测试。

## 1. 角色与文件所有权

| 角色 | 模型 | 可写文件 |
|---|---|---|
| lead | 当前会话 | `docs/camera-watch-contract.md`、最终集成/提交 |
| impl-vision | `wb/deepseek-v4.1-flash` | `tools/camera_watch/**`（新建）、`tests/test_vision_*.py`（新建）、`requirements-dev.txt`、`docs/camera-watch-contract.md` 只读 |
| auditor-vision | `packycode/gpt-6.2-sol` | 只写 `VISION_CALIBRATION_AUDIT.md`；不改代码、测试、配置或依赖 |

- 不要跨所有权改文件；需要别人改时通过 lead 协调。
- 所有实现/审计 agent 不要执行 `git commit` / `git reset` / `git checkout` / `git stash` / `git clean`；由 lead 统一提交。
- 只暂存/提交本次原型相关文件；私有文件保持未提交。

## 2. 文件布局

```text
tools/
  __init__.py
  camera_watch/
    __init__.py
    models.py          # Roi / Calibration / MotionAssessment / WatchState 等
    roi_store.py       # 版本化 JSON 配置、参考帧保存、回滚、校验、原子写入
    api_client.py      # 可配置的图片转述 API 客户端
    calibrate.py       # 网格叠图、JSON 解析、ROI 校验、多帧共识、自动/人工决定
    camera_watch.py    # 背景位移检测、ROI warp、状态机、自动重标定、CLI
    requirements.txt   # numpy / opencv-python-headless（本地原型依赖）
    README.md          # 架构、CLI、API 格式、阈值、限制
tests/
  test_vision_models.py
  test_vision_roi_store.py
  test_vision_calibrate.py
  test_vision_camera_watch.py
```

测试文件可拆分为更细文件，但不要改动现有测试来迁就本原型；现有测试必须继续通过。

## 3. 数据模型与配置

### 3.1 ROI 与配置

- ROI 使用归一化坐标 `[x0, y0, x1, y1]`，`0 <= x0 < x1 <= 1`、`0 <= y0 < y1 <= 1`。
- `bed_roi` 必填；`door_roi` 可空（`null`）。
- 建议校验：`bed_roi` 面积在 `0.02–0.95`；门 ROI 面积在 `0.005–0.5`；床和门交叠 IoU 不超过 `0.2`（如门与床相邻可适当放宽，但必须显式配置/校验）。
- 配置 JSON（`roi_store.py`）至少包含：

```json
{
  "schema_version": 1,
  "camera_id": "camera-1",
  "current_version": 2,
  "current": {
    "version": 2,
    "bed_roi": [0.1, 0.45, 0.9, 0.95],
    "door_roi": [0.75, 0.0, 1.0, 0.35],
    "confidence": 0.9,
    "operator": "auto",
    "source": "grid-api",
    "created_at": "2026-12-23T12:00:00Z",
    "reference": {"path": "refs/ref_20261223_120000.jpg", "sha256": "...", "lighting": "day"},
    "homography": [[1,0,0],[0,1,0],[0,0,1]],
    "notes": ""
  },
  "history": []
}
```

- 版本号单调递增；保存时把旧 `current` 推入 `history`，`history` 可设定上限（如 50）。
- `rollback(version)` 按历史版本**创建一个新版本**（operator 标记 `rollback`），不删除历史，避免版本号回退覆盖。
- 任何整文件替换（`write_config`）必须在锁内读取磁盘快照，并验证 history 与磁盘现有内容逐条一致（只允许按 `max_history` 上限追加旧 current/截断最旧）；不得改写同版本历史、丢弃仍应保留的历史、损坏或覆盖旧文件。
- 原子写入：同目录临时文件 + `os.replace`；写入前校验；配置文件损坏时报明确错误，不要静默覆盖。
- 参考帧保存：保存到配置指定的 `reference_dir`，文件名带时间戳/唯一后缀，返回相对路径和 SHA-256；不得覆盖已有文件。参考帧可以包含人物，属于本地数据，不写日志。

### 3.2 时间

- 使用 ISO-8601 UTC 时间字符串（如 `2026-12-23T12:00:00Z`），便于跨平台/审计。
- 测试中允许注入固定时间，避免测试依赖当前时间。

## 4. 相机位移检测

### 4.1 局部特征与单应矩阵

- 对参考帧和当前帧做灰度化、ORB 特征（例如 500–1000 个特征）、BFMatcher/FLANN + ratio test。
- 用 RANSAC 计算 homography（`cv2.findHomography`）。
- 用匹配点估计相似变换（`cv2.estimateAffinePartial2D`）或从 homography 分解，得到：
  - 平移（画面中心位移 / 对角线）；
  - 缩放；
  - 旋转角度；
  - 内点数量/比例。
- 阈值必须是可配置参数，默认值建议：
  - 小移动 warp：平移 `<= 0.08`，缩放 `0.92–1.08`，旋转 `<= 4°`，内点比例 `>= 0.25`；
  - 大移动/需要重标定：平移 `> 0.15` 或缩放超出 `0.85–1.15` 或旋转 `> 8°`；
  - 中间/不可靠：进入 `SUSPECT`，累计后进入 `INVALID`。
- 内点不足、单应矩阵退化、变换结果不合理时，标记 `reliable=False`；不要据此接受 warp。

### 4.2 SSIM/光照与多参考帧

- 实现不使用 skimage 的轻量 SSIM（或等价的边缘/结构相似度）；避免引入额外依赖。
- SSIM 作为辅助信号：几何可靠且平移/缩放/旋转很小、但 SSIM 低时，可能是光照变化，不应仅凭 SSIM 判失效；几何不可靠且 SSIM 持续低时，才进入 SUSPECT/INVALID。
- 支持多个参考帧（白天/夜间/不同光照）；其中**只有一个 canonical 参考**与当前配置的 ROI 同版本、同姿态：
  - canonical 参考可靠时，始终以 canonical 为准；额外参考不能遮蔽 canonical 的大位移；
  - canonical 几何不可靠时，额外参考只能用于检测（`roi_valid=false`、ROI 输出为空），不能作为 ROI 的坐标基准；
  - 所有参考都不可靠时标记不确定。
- 参考帧的选择/哈希/日期记录在配置的 `reference` 中（可选记录 lighting）。
- canonical 参考和 ROI 只在重标定或显式人工标定时成对更新；小位移不得每帧重锚参考、修改配置版本或做累计变换。`--reference` 与 store 的 canonical 参考不一致时只能进入检测模式，不能驱动 warp/持久化。
- 额外光照参考若未配准到 canonical 姿态，只能参与检测/建议，不能输出可用 ROI。

### 4.3 ROI warp

- 小移动且 homography 可靠时，从 canonical 原始矩形四角投影当前帧，得到当前归一化 bbox；不得以上一次输出的轴对齐 bbox 作为下一次变换的输入，避免累计膨胀。
- 变换后 ROI 必须在画面内、宽高为正、面积/长宽比合理；否则不接受 warp，进入 SUSPECT/重标定。
- 小位移默认只更新运行时投影，不持久化、不更新 canonical 参考或配置版本；相机位置变化后的持久化由重标定/人工标定完成。
- 只有显式重标定（大位移/API 接受）或人工标定时，才成对更新 canonical 参考与 ROI，并保存新版本；不以小位移反复重锚。

## 5. 状态机与自动重标定

状态至少包含：`VALID`、`SUSPECT`、`INVALID`、`PENDING`。

- `VALID`：正常。
- 一次可疑检测 → `SUSPECT`；连续 `suspect_confirmations`（默认 3 次，可配置）仍异常 → `INVALID`。
- 稳定帧应重置连续计数，避免偶发误判累积。
- `INVALID` 时：
  - 清空/分段采样缓冲；只收集失效之后、同一稳定姿态、且通过黑屏/过曝/低纹理/模糊/冻结/去重检查的帧；
  - 采集帧不足 `min_consensus` 时等待，不调用 API、不消耗 attempt；黑/冻/断流等不合格的当前帧不得用旧缓冲触发或写入；
  - 如果启用了自动重标定且 API 可用：调用标定流程（传入当前稳定姿态的 3–5 帧）；
  - 标定自动接受且校验通过 → 保存新版本，清空采样缓冲，保留成功冷却，回到 `VALID`；
  - 标定置信度低/不一致/API 失败 → `PENDING`，保留旧配置，不写入坏配置；
  - 打印/记录明确原因，不包含 API Key/图像 Base64/RTSP 凭据。
- `PENDING` 不应每帧都重试 API；至少要有冷却时间（默认 300 秒，可配置）或人工触发；最多重试次数可配置，避免无限调用。冷却到期后也必须先确认当前采样健康、与缓冲同一姿态，才可重试。
- 自动重标定失败时**继续保留旧 ROI**并标记状态；不要静默使用错误 ROI 触发事件（该原型不做事件触发，但状态要暴露给调用方）。
- 调用 API 的异常（超时、非 2xx、响应过大、JSON 解析失败）必须捕获，转为 `PENDING`/错误信息，不让循环崩溃。
- 参考帧/配置写入失败必须报告，不要声称已保存。

## 6. 网格标定 API

### 6.1 网格

- 支持 4×4（默认）或 5×5 网格；行列标签如 `A1`–`D4`（行 A–D，列 1–4）。
- 在参考帧上画网格线与标签，输出 JPEG/PNG 字节用于 API；不要把带网格图写入最终参考帧（参考帧应为干净原图或明确区分）。
- 单元格 → 归一化 ROI：取单元格集合的最小外接矩形；多单元格的并集按外接矩形处理（原型即可，文档说明）。

### 6.2 API 请求/响应

- 默认支持 OpenAI 兼容的视觉聊天接口（可配置完整 URL、模型名、API Key 环境变量名），使用 HTTPS；允许用户通过参数覆盖。
- 请求体包含：模型、文本 prompt、`data:image/jpeg;base64,...` 图像；`max_tokens` 有限。
- Prompt 要求只返回 JSON，字段：
  - `bed`: 网格单元列表（如 `["C2","C3","D2","D3"]`）**或**归一化框 `[x0,y0,x1,y1]`；
  - `door`: 同上，可为空；
  - `confidence`: 0–1；
  - 可选 `notes`。
- 解析必须：
  - 去除 code fence；在文本中找第一个合法 JSON 对象；
  - 限制响应大小（如 1 MB）和输出 token；
  - 拒绝非法单元、越界框、空床区、不可解析内容；
  - 不使用 `eval`/`exec`；不把模型返回文本作为文件路径/命令。
- 默认 API Key 从环境变量读取（如 `CAMERA_WATCH_API_KEY`），不要写入配置文件、日志或报告；错误消息要脱敏。
- 默认拒绝 HTTP 重定向；如实现逐跳处理，必须验证 HTTPS/同源且不得向其他源转发 Authorization。
- 超时（如 30 秒）必须是覆盖连接、响应头、分段正文和重试的端到端硬截止时间（或明确收敛为可证明不会卡死实时循环的 I/O 超时）；有限重试（如 2 次）、不无限重试。
- 测试必须 mock API，不发起真实网络请求；必须用慢响应/分段响应替身验证到点停止读取。

### 6.3 多帧一致性与接受规则

- 对 3–5 帧分别请求；每帧得到 ROI 与置信度。
- 至少 `min_consensus`（默认 2 帧）的 ROI 两两 IoU 达到阈值（如 `0.5`；床/门均判断），才视为一致。
- 选择一致帧中置信度最高/最稳定的一帧作为参考；平均/最小置信度满足 `min_confidence`（默认 0.7）才自动接受。
- 校验通过且置信度达标 → 返回 `accepted`；否则 `pending`，不覆盖旧配置。
- 可选：传入旧 ROI；如果相机没有明显位移且新旧 ROI IoU 过低，降低置信度/进入 pending（防止误接受）。自动重标定场景下相机已判定失效，不因旧 ROI 不一致而拒绝。
- 不保存 API 原始文本响应到配置文件/日志（可保存解析后的 ROI、confidence、模型名、时间）。
- 参考帧保存到 `reference_dir`，记录路径/SHA-256/lighting；成功接受后更新配置。

## 7. CLI 与运行方式

### 7.1 `calibrate.py`

至少支持：

```text
python -m tools.camera_watch.calibrate \
  --images ref_day.jpg ref_night.jpg \
  --store ./data/camera.json \
  --reference-dir ./data/refs \
  --api-url https://.../v1/chat/completions \
  --model <model> \
  --api-key-env CAMERA_WATCH_API_KEY \
  --grid 4 --min-confidence 0.7 --min-consensus 2 \
  [--dry-run]
```

- 读取图片；调用 API；多帧校验；保存参考帧/配置。
- 输出结构化摘要（JSON 或清晰文本），包含 accepted/pending/error 和原因；不要输出 API Key。
- 退出码：0 成功；2 需要人工确认/pending；1 输入/运行错误（文档写明）。

### 7.2 `camera_watch.py`

至少支持：

```text
python -m tools.camera_watch.camera_watch \
  --source <rtsp-url-or-video-file> \
  --store ./data/camera.json \
  --reference ./data/refs/ref_day.jpg [--reference ...] \
  --interval 1.0 --once --dry-run \
  [--auto-calibrate --api-url ... --model ... --api-key-env ...]
```

- 支持视频文件/RTSP（OpenCV）；`--once` 读取一帧做检测并输出；`--dry-run` 不写配置/不调用 API。
- 没有 `--auto-calibrate` 时，失效只报告状态，不调用 API。
- 日志/异常不得包含 RTSP 密码、API Key、图像 Base64；对 source 做脱敏。参数解析错误只输出固定安全文案，不回显未知 token。
- OpenCV/FFmpeg 原生日志必须在打开、读取和释放的整个周期隔离；无法隔离含凭据源时不得打开。
- 单进程、循环退出可控（KeyboardInterrupt 正常退出）；API/配置错误不能导致未捕获崩溃。
- 参考帧可从 store 加载，也可由命令行提供；显式参考与 store canonical 不一致时只进入检测模式（输出空 ROI/`roi_valid=false`），不得重锚或写配置。

### 7.3 配置文件

- 提供用户可编辑的 YAML 配置文件（示例：`tools/camera_watch/config.example.yaml`）；`camera_watch` 和 `calibrate` 都支持 `--config <path>`。**无 `--config` 时保持当前默认值/CLI 行为**。
- 配置优先级：默认值 < 配置文件 < 显式 CLI 参数；未在配置/CLI 指定的值使用现有 dataclass 默认值。两种 CLI 都应能用同一份配置。
- 所有可调参数必须能从配置文件修改，至少覆盖：
  - 顶层操作项：`camera_id`、`store`、`reference_dir`、`references`、`source`、`images`、`lighting`、`interval`、`once`、`dry_run`、`reconnect_attempts`、`operator`、`notes`；
  - `watch`：所有 `WatchConfig` 字段（除 `calibration`/`dry_run` 由顶层管理）及 `thresholds` 下所有 `MotionThresholds` 字段；
  - `calibration`：所有 `CalibrationConfig` 字段，含 `limits` 下所有 `RoiLimits` 字段；
  - `api`：所有 `VisionApiConfig` 字段。
- **配置文件中不得出现 API Key 实际值**；只配置 `api.api_key_env`（环境变量名）。参考 `source` 可配置为 `env:VAR` 或 `${VAR}`，从环境变量读取，避免把 RTSP 凭据写入配置文件；示例配置应说明这一点。
- 配置路径解析：配置里的相对路径（`store`、`reference_dir`、`references`、`images`、本地文件 `source`）相对于配置文件所在目录解析；显式 CLI 路径仍相对于当前工作目录。RTSP/HTTP URL 不当作路径。
- 配置校验必须严格：未知键/未知 section、错误类型、越界/非有限数值、无效阈值/ROI limits 应报明确、**不含凭据/完整配置值**的错误；不得静默忽略拼写错误。YAML alias、显式非映射 section（如 `watch: null`/`api: null`）、过大/过深结构和转换溢出必须拒绝；公共错误不得保留/显示原始 YAML 异常文本。
- 所有暴露参数必须实际生效：`watch.background_mask_margin` 必须传给实际背景掩码；`lighting` 列表必须与 `images` 等长并生效。阈值/帧质量/API 必须校验物理范围与内部关系（ratio、max_features、occupied cells、亮度、端口、`api_key_env` 标识符等）。
- 最终 API 组合校验必须在合并“默认/env/YAML/CLI”之后、实际使用 API 时进行（watch 仅 auto_calibrate 且非 dry_run；calibrate 始终）；无 API 使用时不校验未使用的 API env，错误 env 默认值必须能被合法 CLI 覆盖；最终无效值仍明确拒绝。
- `api.api_key_env` 只允许合法环境变量名；错误消息不得回显其值或字段内容（即使它恰好是合法标识符）。`_api_key` 缺失错误也不得回显环境变量名。
- 配置解析失败不得回显 YAML 内容片段（可能含凭据），并使用 `from None` 去除不可信底层异常链。
- CLI 显式参数覆盖配置值；布尔开关只提供 `--once`/`--dry-run`/`--auto-calibrate` 等 true 覆盖（必要时可增加 `--no-*`，但必须文档化）。配置里的 `images`/`source` 可作为对应 CLI 的输入，CLI 仍可覆盖。
- 配置/示例文件不得包含真实 API Key、真实 RTSP 凭据或私有参考图片路径；示例使用占位值。`source` 的 RTSP 凭据仍需脱敏，遵循本节安全要求。
- 新增 `PyYAML` 到原型依赖（`requirements-dev.txt` 已有；`tools/camera_watch/requirements.txt` 补充），不加入 NAS 运行时的 `requirements.txt`。
- 测试：加载示例配置、默认配置、未知键/类型/越界拒绝、路径相对解析、`env:` 源展开、CLI 覆盖优先级、两种 CLI 能用同一配置；不得读取真实凭据或发起网络。
- README 必须说明配置文件位置/字段、优先级、路径解析、环境变量、敏感信息和 CLI 覆盖规则。

## 8. 测试要求

必须新增并运行：

- `tests/test_vision_models.py`：ROI 校验、IoU、面积、warp 基本逻辑。
- `tests/test_vision_roi_store.py`：版本递增、history、rollback 新版本、原子写入、损坏配置、ROI 校验、参考帧保存/hash。
- `tests/test_vision_calibrate.py`：网格标签/ROI 映射、JSON（含 code fence）解析、cells 与 boxes、非法输入、多帧共识、置信度 accepted/pending、API 错误、参考帧保存；API 必须 mock。
- `tests/test_vision_camera_watch.py`：合成参考图的小位移（投影但不改 canonical 参考/配置）、大位移/旋转（invalid）、连续 suspect、稳定帧、光照变化几何稳定、无可靠特征、状态机、自动重标定只收失效后同一姿态且健康的帧、黑/冻/断流不触发、冷却/成功防风暴、API 失败转 pending、非 canonical 检测模式输出空 ROI；并覆盖 H3b/H4b/H6b/H7b 回归。
- `tests/test_vision_settings.py`：YAML 配置加载、示例配置、默认值、未知键/错误类型/越界、相对路径解析、环境变量 `source`、CLI 覆盖优先级、两种 CLI 共用配置、敏感值不回显。
- 不得依赖真实摄像头、真实 API、真实时间或网络。
- 测试必须能在仓库 `.venv` 中运行；运行方式写进 README。
- 现有测试继续通过（排除已知私有 `truenas-custom-app.yml` 用例时按既有规则）。

## 9. 安全与可靠性

- 不记录 API Key、Authorization 头、RTSP URL 凭据、图像 Base64、完整 API 响应；原生 OpenCV/FFmpeg 日志须在 open/read/release 全周期隔离。
- 配置文件/参考帧路径做输入校验；参考帧保存不得路径穿越/覆盖已有文件；显式绝对目录作为受信操作员输入需明确边界。
- API 响应大小/端到端硬超时/重试有限；拒绝重定向；解析 JSON 安全。
- 配置文件原子写入；写入口锁内校验磁盘快照；失败不覆盖旧配置；回滚可恢复；整文件替换不得改写历史。
- 状态机要有冷却/最大重试，避免 API 调用风暴。
- 依赖：`opencv-python-headless`、`numpy` 仅本地/开发；不要改 `requirements.txt`。
- 跨平台路径（pathlib）；不要调用 Windows 专用命令。
- 不引入新的运行时网络服务/监听端口；CLI 原型即可。

## 10. 验收与审计

- impl-vision 完成代码 + 测试，运行 `pytest tests/test_vision_*.py` 和现有测试（排除私有 YAML 用例），报告精确数字；不提交。
- auditor-vision 只读审查并运行测试，重点检查：
  - 相机位移检测的误报/漏报（人移动、光照、昼夜、特征不足、PTZ）；
  - warp/重标定/参考帧更新/状态机/冷却的逻辑；
  - 配置版本/回滚/原子写；
  - API 解析、密钥/图像/URL 脱敏、超时/重试/响应大小；
  - 测试覆盖与无网络/无真实摄像头；
  - 对现有 NAS 运行时的零影响；
  - 任何阻塞/非阻塞问题及复现步骤。
- auditor 写 `VISION_CALIBRATION_AUDIT.md`，给出“可提交/阻塞”结论和残余风险；不改代码/测试/配置。
- lead 根据审计结果让 wb 修复阻塞项，必要时二次审计；最终集成/提交。

## 11. 本原型明确不做

- 不做 YOLO 人体/姿态检测、床上大动作/他人进入事件判断、峰值帧 API 转述、NAS 事件提交。
- 不做 PTZ 预置位管理，不做多相机/多路并发；可在 README 说明后续扩展。
- 不做 Web UI；CLI + JSON 配置 + 日志即可。
- 不把原型接入 `docker-compose` 或 NAS 容器。

以上为本次协作的共同约束；实现中遇到歧义，以用户的场景（一人卧床、需要检测大动作/他人进入、外接图片转述 API）和“尽量少抽帧、低成本、可审计”为准。
