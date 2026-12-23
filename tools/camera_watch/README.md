# camera_watch 本地原型：摄像头标定失效检测与自动重标定

本目录实现 `docs/camera-watch-contract.md` 的本地 Python 原型，并已按独立审计
`VISION_CALIBRATION_AUDIT.md` 的 H1–H7 与 M/L 项完成回归修复。它只做两件事：

1. 判断当前画面相对**同一版本的 canonical 参考帧**是否发生位移/旋转/缩放；
2. 位移足够小且几何可靠时，从 **canonical ROI 的原始四角**投影出当前帧的 ROI（不写回配置）；失效时用“网格叠图 + 图片转述 API”重新标定，经多帧共识后保存新版本。

**范围外**：不做 YOLO/姿态/事件流水线、Web UI、PTZ、部署、NAS 接入；不修改 `app/`、`static/`、`docker-compose*`、根目录 `README.md`、`requirements.txt` 或私有文件（`truenas-custom-app.yml`、`run.ps1`、`HANDOFF.txt`）。测试只用合成图像、fake API/transport/capture，不连接真实摄像头、RTSP、真实 API 或网络，不使用真实凭据。

## 1. 目录与架构

```text
tools/camera_watch/
  models.py        # NormalizedRoi / MotionAssessment / MotionThresholds / WatchState
                   # ROI 校验、IoU、四角 warp、严格单应校验
  roi_store.py     # 版本化 JSON、canonical 配置、原子写入、写前磁盘快照校验、
                   # 参考帧唯一保存/清理、路径 containment
  api_client.py    # OpenAI 兼容视觉聊天 API：HTTPS、禁重定向、共享截止时间、
                   # 有限重试、响应大小限制、脱敏错误
  calibrate.py     # 网格叠图、prompt、严格 JSON 解析、多帧共识、原始帧索引映射
  camera_watch.py  # 共同采样空间 ORB+RANSAC、仿射一致性、空间支持、SSIM、
                   # canonical ROI 投影、状态机、自动重标定采样、CLI
  requirements.txt # numpy / opencv-python-headless（仅本地原型）
  README.md
tests/test_vision_*.py  # 合成图像 + mock 的回归测试
```

依赖方向：`models` 最底层；`calibrate` 依赖 `api_client`、`roi_store`、`models`；`camera_watch` 依赖以上全部。`app/` 不导入本目录，NAS 运行时依赖不变。

## 2. 配置、canonical 参考与版本化

`roi_store.RoiStore` 管理一个相机配置文件，默认结构：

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
    "reference": {"path": "refs/ref_20261223_120000_ab12cd34.jpg", "sha256": "…", "lighting": "day"},
    "homography": null,
    "notes": ""
  },
  "history": []
}
```

- ROI 使用归一化坐标 `[x0, y0, x1, y1]`，`0 <= x0 < x1 <= 1`、`0 <= y0 < y1 <= 1`；`NormalizedRoi` 的直接构造也会校验范围（不能绕过 `from_any`）。
- 默认 ROI 校验：床面积 `[0.02, 0.95]`、门面积 `[0.005, 0.5]`、床门 IoU ≤ `0.2`；可用 `RoiLimits` 显式放宽。
- **canonical 参考帧与 ROI 永远成对处于同一版本**。检测只读取当前版本的参考/ROI；小位移只生成“当前帧 ROI”，不改变 canonical。
- 版本号严格递增；保存把旧 `current` 追加到 `history`（默认最多 50 条）。`rollback(version)` 复制旧版本创建**新版本**（`operator="rollback"`），不删除历史。
- 原子写入：同目录临时文件 + `fsync` + `os.replace`。所有写入口在同一实例锁内**重新读取磁盘快照**：
  - 磁盘 JSON 损坏/校验失败 → `ConfigCorruptError`，绝不覆盖；
  - `save_calibration` 基于最新磁盘版本生成下一版本，缓存过期不会覆盖外部新版本；
  - `write_config` 是收窄的整文件入口：锁内重读磁盘后，候选 `history` 必须逐条等于“磁盘现有 history + 旧 current”，仅允许按 `max_history` 截断最旧；拒绝伪造/缺失/改写历史、版本倒退、版本跳跃、同版本不同内容、丢弃磁盘 current 的 history，以及损坏的磁盘文件；
  - 原子写失败保留旧文件字节并清理临时文件。
- 参考帧保存到 `<store 目录>/refs`（`RoiStore(..., reference_dir=...)` 或 CLI `--reference-dir` 可覆盖）。显式传入的目录会解析为绝对/相对配置并写入配置顶层 `reference_dir`。
  - **路径 containment**：相对 `reference_dir`（包括默认 `refs`）解析后必须仍在 store 目录内；symlink/junction 解析到目录外会被拒绝。显式绝对目录被视为受信配置（仍使用其解析后的路径）。
  - 参考文件相对路径解析后必须仍在 store 目录内（拒绝 `..` 逃逸）；绝对参考路径仅来自显式配置/命令行。
  - 文件名 = UTC 时间戳 + 随机后缀，`O_EXCL` 不覆盖；返回相对 store 目录的 POSIX 路径（store 外则为绝对路径）与 SHA-256。保存的是**干净原图**；网格图只用于 API。
  - `remove_unreferenced_reference()` 只在路径解析后、SHA-256 匹配、current/history 都未引用时删除刚创建的失败残留。
- `created_at` 必须是 `YYYY-MM-DDTHH:MM:SS[.ffffff]Z` 且日期合法；参考图片字节会校验 JPEG/PNG 魔数。
- 同一路径多 writer（M5）仍是**单写者**限制：没有跨进程锁；请勿同时运行 watcher 与人工 `calibrate` 写同一 store。原子替换不等于并发事务。历史被裁剪后旧参考图片不会自动 GC。

## 3. 位移检测

### 3.1 共同采样空间与平移定义

- 参考/当前先转灰度并缩到**同一个分析网格**（由参考分辨率决定、最长边 ≤640px）。分辨率不同但纵横比相同会被映到同一网格，因此纯分辨率变化不会被当成 zoom。
- 纵横比差超过 `aspect_ratio_tolerance`（默认 0.02）视为不支持的裁切/拉伸，直接标记 `reliable=False`、分类 `suspect`（`aspect_ratio_mismatch`）。
- 平移 = `hypot(dx_px, dy_px) / hypot(W, H)`（画面中心位移 / 画面像素对角线），W/H 为共同分析网格尺寸；不再分别除宽高。
- 单应/相似变换在共同像素坐标估计，单应再转换为归一化坐标供 ROI warp。缩放/旋转从像素坐标的 partial affine 得出。

### 3.2 背景特征、共同内点与一致性

1. ORB（默认最多 1000 个特征）+ BFMatcher(Hamming) + ratio test（0.75）。
2. **唯一匹配**：同一 query/train keypoint 只保留距离最好的一对，避免重复纹理的多对一投票。
3. RANSAC `findHomography`（阈值 0.005 × 分析图最长边）得到 H 与 H 内点。
4. 仅在 H 内点上用 RANSAC `estimateAffinePartial2D` 拟合相似变换；取 **H 内点 ∩ affine 内点**为共同内点。`inliers`/`inlier_ratio`/`affine_inliers` 都是共同内点口径，另外输出 `h_inliers` 和 `affine_inlier_ratio`（共同内点 / H 内点）。
5. 在共同内点上重新拟合 H 与 affine。H 转归一化后由 `validate_homography` 校验：有限、`H[2,2]` 非零、线性部分行列式 >0（拒绝奇异/镜像）、四个角点分母明显为正（拒绝画面内/边缘投影极点）、projection 项有限。
6. H 与 affine 在中心、四角以及可选 ROI 四角处必须一致（最大差异 ≤ `homography_affine_tolerance` × 对角线）。不一致即不可靠。
7. **空间支持**：共同内点必须横跨 `min_inlier_x_span` / `min_inlier_y_span`（默认 0.5，按估计平移的 overlap 缩小）的参考图范围，并占据至少 `min_occupied_cells` 个网格（3×3，按平移 overlap 放宽，最少 2）。一个局部移动块或重复纹理不能仅靠局部匹配通过。
8. `cam_watch` 检测时把当前 canonical `bed_roi`/`door_roi` 作为排除区传给 ORB（`background_mask_margin` 默认 0.01）；显式 `assess_motion(exclude_rois=...)` 也可用于测试。
9. 内点不足、H/affine 拟合失败、退化、空间支持不足、视角过强等 → `reliable=False`，不接受 warp。

分类阈值（`MotionThresholds`，可配置且会做 finite/一致性校验）：

| 项目 | 默认值 |
|---|---|
| 特征 / 有效匹配 / 共同内点 / 内点比例 | 1000 / ≥12 / ≥10 / ≥0.25 |
| 小移动 | 平移 ≤0.08、缩放 0.92–1.08、旋转 ≤4°、共同内点比例 ≥0.25 |
| 中间 → `SUSPECT` | 可靠但不在小/大范围 |
| 大移动（需重标定） | 平移 >0.15、缩放 <0.85/>1.15、或旋转 >8° |
| SSIM 辅助阈值 | 0.55（仅对不可靠几何判断 suspect/inconclusive） |
| 纵横比容差 / H-affine 容差 | 0.02 / 0.02 × 对角线 |

不可靠几何 + SSIM ≥ 0.55 → 评估分类 `inconclusive`；不可靠几何 + SSIM < 0.55 → `suspect`。几何可靠但 SSIM 低（如光照变化）仍按几何结果处理，不单凭 SSIM 判失效。评估为 `inconclusive` 时，状态层面仍不得宣称 `VALID`：重置连续计数并进入 `SUSPECT`（H3c）。

SSIM 是轻量全局实现（Gaussian window，无 skimage）；它只是辅助。全黑/低纹理当前帧的几何评估会失败并进入 `suspect`，不是有效标定素材。

### 3.3 多参考帧与 canonical 对齐

- 每个参考帧先经过质量检查（黑/过曝/低纹理/模糊的参考不参与选择）；可用参考全部评估。
- **canonical 优先**：若 canonical 参考的几何可靠，直接采用它，即使某个额外（可能未配准的）亮度参考看起来更匹配。否则有可靠几何时选“变换最小”的可靠参考（平移 + 缩放偏差 + 旋转偏差）；否则选 SSIM 最高者并标记 `uncertain=True`。这样旧姿态/错误姿态的参考不能遮住相对 canonical 的大位移。
- store 当前版本若带 `reference.sha256`，watcher 会把带相同 SHA 的参考标为 canonical；命令行 `--reference` 均带 SHA。**若没有任何提供参考匹配 store canonical**：`canonical_aligned=False`，只做检测（`action="detect_only"`/`"hold"`、`bed_roi/door_roi=None`、`roi_valid=false`、`uncertain=true`），不投影 ROI、不自动重标定。检测回退不会把状态保持/复位为 `VALID`：`small`/`suspect` 计入并进入 `SUSPECT`/`INVALID`，`large` 进入 `INVALID`，`inconclusive` 重置计数并进入 `SUSPECT`、保持不确定。
- 即使对齐，只有**选中参考就是 canonical** 时才允许投影 ROI；额外亮度参考可参与检测，但选中非 canonical 时同样进入检测模式（`action="detect_only"`、ROI 为空、`roi_valid=false`、`uncertain=true`，`noncanonical_reference_selected`）。这防止未配准或不同姿态的昼夜参考驱动/伪造 ROI；只有 canonical 几何可靠、恢复或重新标定后 `roi_valid` 才为 true。

## 4. canonical ROI 投影与持久化边界（H3）

- 小移动时，从 canonical `bed_roi`/`door_roi` 的**原始四角**经归一化单应变换，取外接框作为当前帧 ROI（`WatchResult.bed_roi/door_roi`）；结果仍须在画面内、面积/长宽比合理，否则转 `SUSPECT`。
- **默认不持久化小位移**：不保存新版本、不改 canonical ROI、不更新参考帧、不新建参考图片。`persist_small_motion` / `min_roi_delta` 已移除；没有“反复轴对齐 bbox 扩张”路径。
- 因此相机往返/静止抖动/重启/换用同一参考时会再次从同一 canonical 四角投影，不会叠加旧位移；显式传入旧参考会被 canonical SHA 检查拦住（仅检测）。
- 小位移后的当前帧 ROI 只存在于 `WatchResult`；`watcher.bed_roi`/`watcher.door_roi` 始终是 canonical（已保存）ROI。
- `WatchResult.roi_valid` 只有当前帧 ROI 经过 canonical 投影（`warp`）、canonical 恢复（`recovered`）或新标定保存（`recalibrated`）时才为 true；检测模式（参考不匹配或选中非 canonical 参考）恒为 false 且 ROI 为 null。其他保守状态（`SUSPECT`/`INVALID`/`PENDING`）也不宣称当前帧 ROI 可用。

## 5. 状态机与自动重标定

状态：`VALID`、`SUSPECT`、`INVALID`、`PENDING`。

- 可靠 `large` → 立即 `INVALID`。
- 可靠 `suspect` 连续计数达到 `suspect_confirmations`（默认 3）→ `INVALID`。
- 可靠 `small` → `VALID`、清零计数。
- `inconclusive` 不把低证据当作移动累计，也不保持/恢复 `VALID`：重置连续计数、进入 `SUSPECT`，输出空 ROI、`roi_valid=false`、`uncertain=true`，不落盘（H3c）。
- 灰度/黑屏当前帧：几何不可靠 + SSIM 低 → `suspect`，连续确认后 `INVALID`；它们不会成为标定素材。
- canonical 参考本身不可用（黑/低纹理/模糊）→ `INVALID`（`reference_unusable`）；当前帧恢复为可用也不代表参考可用。
- 未启用自动重标定时，`INVALID` 保持（人工重标定/重启），不会因画面恢复而静默回 `VALID`。
- 启用自动重标定时，若当前帧已可靠回到 canonical 小位移，会直接 `VALID`（`action="recovered"`，`canonical_pose_restored`）并清空采样，不花 API；这避免大移位后返回旧姿态触发错误重标定。
- 自动重标定只在 `INVALID`/`PENDING` 且 API 可用时触发；`PENDING` 不逐帧调用 API。

自动重标定的采样规则（H4）：

1. 进入 `INVALID` 时清空采样缓冲；只收集失效之后的帧。
2. 帧质量门槛：非黑/过曝、灰度标准差足够、Laplacian 清晰度足够；灰/黑、过曝、纯色、严重模糊帧被跳过。
3. 去重/冻结检测：与采样缓冲中已有的任何帧高相似（默认 SSIM ≥0.999）不计为新样本（`duplicate`）。
4. 姿态分段：与缓冲种子帧必须有可靠 `small` 几何一致；姿态改变即清空缓冲，只从当前姿态重新收集。
5. 缓冲有效期：种子采样时间超过 `calibration_sample_max_age_seconds`（默认 600s）后旧缓冲失效；网络断流/重连由 CLI 调用 `note_capture_interruption()` 主动清空缓冲，断流前后的帧绝不混合。
6. **只有当前帧是新鲜的合格同姿态样本（`collected`）才能触发**，包括冷却到期后的重试；当前帧为黑屏/冻结/重复（`unhealthy`/`duplicate`）或姿态改变时，不调用 API、不消耗 attempt、不写配置，`action="waiting_for_frames"`/`calibration_attempted=false`。
7. 达到 `min_calibration_frames`（默认 3，且必须 ≥ `calibration.min_consensus`）前**不调用 API、不消耗 attempt**；结果 `action="waiting_for_frames"`、`calibration_attempted=False`。
8. 采样最多保留最近 `frame_buffer_size` 帧（默认 5）；标定调用时若超过 `max_frames`，只取**最新**的帧。
9. 冷却：每次实际调用后 `calibration_cooldown_seconds`（默认 300s）内不再次调用；最多 `max_calibration_attempts`（默认 3）次实际尝试，用完后 `PENDING/awaiting_manual`，不再调用。
10. **成功保存后**：安装新 canonical 参考/ROI，清空采样缓冲，重置尝试计数，但**保留成功尝试时间戳**，所以新的大移位在冷却期内也不会再次调用 API（防止连续成功风暴）。
11. 成功条件：`CalibrationRunResult.status=="accepted"` 且 `saved=True`；保存失败/低置信度/API 失败 → `PENDING`，旧配置不变。
12. `--once` 只有一个当前帧（缓冲最多 1 帧且退出），因此单帧自动标定只等待、不调用 API；启动后第一次 `INVALID` 同样先等足量采样。

`--dry-run`：不构造 API 客户端、不调用 API、不写配置/参考帧；自动标定只报告 `would_recalibrate`（`INVALID`）。无 `--store` 的持久自动标定被拒绝；dry-run 可无 store。

## 6. 网格标定 API

### 6.1 网格与 prompt

- 默认 4×4（`A1`–`D4`），支持 5×5（`A1`–`E5`）与 `RxC`（2–8 行列）；单元格并集按最小外接矩形。
- `render_grid` 在副本上画网格和标签，原图不变。图像每格至少 `MIN_GRID_CELL_PX=16` 像素，否则拒绝（避免 2×2 图硬画 8×8 网格）。
- `load_image_file` 先检查文件大小上限（32 MiB）再读取，解码后检查像素数上限（40M），Unicode 路径安全。
- prompt 要求只返回一个 JSON 对象：`bed`（必填，单元列表或归一化框）、`door`（同上，可 `null`/空列表）、`confidence`（0–1，必填）、可选 `notes`。

### 6.2 API 客户端

默认 `POST https://api.openai.com/v1/chat/completions`，Key 只从环境变量读取（默认 `CAMERA_WATCH_API_KEY`；`--api-key-env` 可改）；`--api-url`/`--model` 或 `CAMERA_WATCH_API_URL`/`CAMERA_WATCH_MODEL` 可覆盖。默认 HTTPS；仅显式 `allow_http=True` 可放开（CLI 不提供该开关）。

- 请求体：`model`、`messages`（文本 + `data:image/jpeg;base64,...`）、`max_tokens`（默认 600）、`temperature=0`。
- **拒绝所有重定向**（自定义 opener handler）：301/302/303/307/308 直接转成 HTTP 错误，不向新域/降级目标发送 `Authorization`。
- **端到端硬截止**（默认 30s，覆盖连接、响应头、分段正文和所有重试）：client 用 daemon worker + 剩余预算等待，到期立即向调用方抛 `ApiTimeoutError`，不会让实时循环等 transport 返回后才报错；默认 transport 另设 watchdog 在截止时关闭 response/socket，并在每次 `read` 前后检查 deadline（写入 socket 剩余超时），慢速分段响应会在到点停止读取。HTTP 非成功响应体不读取；读取阶段超时/传输错误归类为 `ApiTimeoutError`/`ApiTransportError` 并参与有限重试。
- **有界 in-flight**：`max_in_flight_requests`（默认 1，范围 1–16；也可用 CLI `--max-in-flight`）。额度由 worker 在退出（含线程启动失败）时释放；已有超时 worker 尚未退出时，新的 `chat()` 快速安全失败为 `ApiInFlightLimitError`，不新建 worker、不进入重试风暴，直到旧 worker 完成释放额度后才恢复。迟到结果只写入旧调用的局部结果，不会污染后续标定（H6c）。
- 仅超时、网络传输失败、HTTP 408/429/5xx 重试，最多 1+`max_retries`（默认 3 次尝试）；重试共享同一总预算。
- 响应体/消息内容上限 1 MB（`--max-response-bytes`），图片上限 8 MB；错误信息不含 Key、Authorization、base64、URL 或响应体。
- 错误类型：`ApiHttpError`（只含状态码）、`ApiTimeoutError`、`ApiTransportError`、`ApiInFlightLimitError`（有界并发额度已占用）、`ApiProtocolError`、`ApiResponseTooLargeError`、`MissingApiKeyError`。

### 6.3 解析、去重与共识

- JSON 仅用 `json.JSONDecoder`，允许 code fence/前后说明；找第一个可解码对象。**拒绝重复 key、超长/超大整数、非有限浮点、过深嵌套**；最多扫描 256 个 `{` 候选；响应文本上限 1 MB；不使用 eval/exec，模型文本不当路径/命令。
- 解析拒绝：缺少 `bed`/`confidence`、空床区、非法单元、越界/非有限/零面积框、空门合法、confidence 非 0–1、notes 非字符串、床门重叠超限等。
- 多帧（最多 `max_frames`，取**最新**帧；默认 5）分别请求；相同/近重复帧（128×128 灰度平均绝对差 ≤0.25）只请求一次，记为 `duplicate_frame`，不参与投票。
- 两两一致 clique：床 IoU ≥ `min_iou`（默认 0.5）且门一致（都为空或门 IoU ≥阈值）；clique 平均置信度和最小置信度都 ≥ `min_confidence`（默认 0.7）才接受；代表帧取 clique 内置信度最高者。
- **原始帧索引映射**：每个成功观察保留 `source_index`（原始帧列表下标，含 `max_frames` 偏移）；共识/代表 `representative_index` 是原始下标。保存参考帧和 watcher 内存参考都用同一个代表帧。
- 结果只包含解析后的 ROI/confidence/source_index；模型原始文本（及 notes）不写配置/日志。
- 成功保存顺序：先保存**干净代表帧**，再保存新版本；配置保存失败时安全删除本次未被引用的新图片（`remove_unreferenced_reference`），若清理失败才在结果中暴露孤儿路径。保存失败不声称已保存。历史图片不做自动 GC（单机原型限制）。

## 7. CLI

环境：仓库根目录、`.venv`（numpy 2.5.5 / opencv-python-headless 5.1.0.95，Python 3.12）。

### 7.1 标定

```powershell
.\.venv\Scripts\python.exe -m tools.camera_watch.calibrate `
  --images ref_day.jpg ref_night.jpg `
  --store .\data\camera.json `
  --reference-dir .\data\refs `
  --api-url https://example.test/v1/chat/completions `
  --model vision-model `
  --api-key-env CAMERA_WATCH_API_KEY `
  --grid 4 --min-confidence 0.7 --min-consensus 2
```

- 读取图片、逐帧网格叠图、调用 API、解析、去重、共识、校验；成功保存干净代表参考帧与新版本配置，stdout 一行 JSON 摘要（含每帧 index/lighting/ok、`representative_index`、`saved/version/reference` 等）。
- 退出码：`0` 已接受并保存；`2` pending（未达共识/置信度）或 `--dry-run`；`1` 输入/配置/运行时错误（argparse 参数错误也固定为 1）。
- `--dry-run`：只校验图片、输入参数、API 配置（构造客户端校验 URL/HTTPS/model/超时，不读取 Key、不调用 `chat`）以及已存在的 store；不写任何文件。不调 API、不写配置/参考帧，退出 2。
- `--lighting` 数量必须与 `--images` 一致；`--timeout/--max-retries/--max-response-bytes/--max-in-flight/--max-frames/--min-iou/--operator/--notes/--camera-id` 可选。
- API/配置/参数错误只输出安全摘要；argparse 错误不原样回显未知 token（可能含凭据）。

### 7.2 持续监测

```powershell
.\.venv\Scripts\python.exe -m tools.camera_watch.camera_watch `
  --source <rtsp-url-or-video-file> `
  --store .\data\camera.json `
  --reference .\data\refs\ref_day.jpg `
  --interval 1.0 --once --dry-run
```

- `--source` 支持视频文件/RTSP（OpenCV 为本地原型后端）；每帧输出 JSON，`source` 脱敏（RTSP 仅保留 scheme/host/port，不输出 userinfo/path/query）。
- 参考来源：`--reference`（可重复）或 store 当前 `reference`（校验 SHA-256）；至少一个。若同时存在 store canonical 而不匹配，则进入仅检测模式（见 §3.3）。
- `--once` 读一帧后退出；默认循环到文件 EOF；收到 Ctrl-C 以 0 退出。
- `--auto-calibrate` 启用自动重标定（必须同时有 `--store`，除非 `--dry-run`）；`--dry-run` 不构造客户端、不调 API、不写文件；`--reference-dir` 保存新参考目录；`--min-calibration-frames`（默认 3）/`--max-attempts`（默认 3）/`--cooldown`（默认 300）/`--reconnect-attempts`（0–10，默认 2）控制采样与重连。
- 退出码：`0` 正常完成/Ctrl-C/本地文件读完；`1` 源无法打开、**RTSP/网络断流（有界重连失败）**、本地文件一帧都没有读到、输入/配置错误。持续性检测状态（VALID/SUSPECT/INVALID/PENDING）在每帧 JSON 中，不用退出码表达；API/标定异常被捕获为 `PENDING`，不崩溃循环。
- 原生后端诊断隔离：OpenCV/FFmpeg 的 fd 2 在 `open_capture`、`capture.read` 和 `capture.release`（正常退出、重连前、打开失败、Ctrl-C finally）期间都重定向到空设备；网络源若无法建立 open 阶段的隔离则拒绝打开。RTSP URL/凭据不会被 native stderr 泄漏。网络读取失败/重连会通知 watcher 清空标定采样缓冲。argparse 错误只打印固定安全文案。
- 参数：`--api-url/--model/--api-key-env/--timeout/--max-retries/--max-response-bytes/--max-in-flight/--grid/--min-confidence/--min-consensus/--min-iou/--max-frames/--suspect-confirmations/--min-calibration-frames/--cooldown/--max-attempts/--reconnect-attempts/--camera-id`。旧小位移持久化开关（`--min-roi-delta`/`--no-persist-warp`）已删除。

## 8. 测试

```powershell
# 新增/更新后的视觉原型测试
.\.venv\Scripts\python.exe -m pytest tests/test_vision_models.py tests/test_vision_roi_store.py tests/test_vision_calibrate.py tests/test_vision_camera_watch.py -q -p no:cacheprovider

# Windows PowerShell 不展开传给原生程序的通配符；显式列出四个文件
.\.venv\Scripts\python.exe -m pytest tests/test_vision_models.py tests/test_vision_roi_store.py tests/test_vision_calibrate.py tests/test_vision_camera_watch.py -q -p no:cacheprovider

# 或由 PowerShell 先收集文件名再传给 pytest
$files = Get-ChildItem tests/test_vision_*.py | ForEach-Object { $_.FullName }
.\.venv\Scripts\python.exe -m pytest @files -q -p no:cacheprovider

# 全量：排除既有私有 truenas-custom-app.yml 用例（不读取/不修改该私有文件）
.\.venv\Scripts\python.exe -m pytest tests -q -p no:cacheprovider --deselect tests/test_deploy_static.py::test_truenas_custom_app_yamls_are_self_contained
```

当前视觉测试结果：**201 passed, 1 skipped**（skip 为当前 Windows 环境不允许创建 symlink 时的 containment 用例；其余用例仍在其他路径验证）。测试覆盖：common 采样空间的平移/分辨率/纵横比、四角投影、canonical 对齐/重启/显式旧参考、局部运动前景/重复纹理/透视不一致、共同内点、退化/镜像/极点单应、姿态分段采样、黑/冻结/低纹理、冷却/成功风暴/单次尝试、--once/断流/EOF、H3b/H3c 检测模式空 ROI/`roi_valid=false`/inconclusive 也不回 VALID（含初始 VALID、VALID 后回退、显式不匹配、局部纹理参考）、H4b 就绪+过期时黑/冻/断流不重试与恢复同姿态重试、H6b 端到端硬截止/慢分段读停止/release 原生日志隔离、H6c 有界 in-flight 与迟到结果隔离、H7b 整文件写入精确历史与伪造历史拒绝、API 重定向/读取超时/总预算/重复 key/超大数字、参考 SHA/清理/路径逃逸/写前快照。测试不依赖真实摄像头、真实 API、真实时间或网络。

全量（排除既有私有 YAML 用例）结果：**677 passed, 8 skipped, 1 deselected, 1 xfailed**（1 个 Starlette/AnyIO 弃用警告）。未排除时唯一的失败仍是既有私有 `truenas-custom-app.yml` 的 volume 路径断言；本原型不读取也不修改该私有文件。

## 9. 安全与可靠性

- Key、Authorization、Base64、RTSP 凭据、完整 API 响应不写日志/配置/错误；API 重定向被拒绝；native stderr 被隔离；argparse 不回显未知 token。
- 超时/重试/响应体/图片大小/输出 token/冷却/最大尝试次数都有上界。
- 配置原子写入、损坏拒绝覆盖、写前重读磁盘快照、版本不倒退、history 不丢失；参考帧唯一命名、路径 containment、symlink/junction 不可逃逸；失败重标定不写坏配置。
- 检测只在可靠的背景几何上接受小位移 ROI 投影；不持久化小位移，不把轴对齐 bbox 当原始几何。
- 自动标定只用失效后同一稳定姿态的足量、互不重复、质量合格的帧；不足时等待，不调用 API、不消耗尝试。

## 10. 限制与可能延期的 M/L 项

- **单写者**：无跨进程文件锁；同一 store 并发写仍是未支持场景（M5 已在 README 明确记账）。
- 参考图片不做历史 GC（裁剪 history 后旧图片可能保留）；失败标定本次创建的孤儿参考会被清理，清理失败时结果会暴露路径。
- 现场验证未完成：真实昼夜/红外切换、运动模糊、被褥/人体大面积遮挡、低纹理/重复纹理、PTZ/调焦和真实相机噪声尚无数据；模型置信度/共识阈值需要授权样本校准。当前实现只能保证在合成/离线回归下保守拒绝，不代表现场零误报。
- 平面单应/相似变换假设不能覆盖强视差、深度变化或大面积前景运动；这类场景应保守弃权/人工确认。
- 网格标定仍是 4×4/5×5 及 cells→外接框原型；模型可能对多个有效帧输出一致但语义错误的 ROI（数据质量问题，不是几何校验能解决的）。
- RTSP 读取使用 OpenCV 后端，重连次数有界但没有独立的逐帧读取超时/重连退避状态机；生产部署需加后端读取超时与网络健康监控。
- 参考图可能包含人像；本地保存/发送网格图给所配 API 需要明确授权、留存策略和权限控制。未验证现场误报/漏报和隐私边界前，不应直接用本状态触发 NAS 事件。
- H1–H7、M1–M4、M6（输入/网格/EOF/断流/有界重连）、M7（去重、黑参考/低纹理拒绝、红外式灰度/周期纹理回归）与 L1 已按审计清单修复；第二轮 H3b（检测模式空 ROI/`roi_valid=false`、不回 `VALID`）、H4b（当前帧健康且同姿态才触发，黑/冻/断流/过期缓冲不重试）、H6b（端到端硬截止、慢读停止、release 原生日志隔离）与 H7b（整文件写入精确历史校验）已修复并有回归。第三轮 H3c（含 inconclusive 的未验证参考永不 `VALID`、空 ROI、不计移动累计）与 H6c（有界 in-flight 并发额度、超时 worker 不累积、迟到结果不污染）已修复并有回归。M5 保留为单写者限制；M6 的逐帧硬件读取超时仍依赖 OpenCV 后端（见上）；真实昼夜/遮挡数据仍需现场验证。
