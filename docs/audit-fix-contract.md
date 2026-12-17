# 审计修复协作契约（Audit Fix Contract）

本文件是 DSH Team 修复 `TrueNAS-RTSP-代码审计报告.txt` 所发现问题的共同约束。所有 agent 开始前必须先读本文件和审计报告。

## 0. 基线

- 分支：`fix/audit-p0-p1`
- 基线标签：`baseline-2026-12-17`
- 目标：保留现有架构，按 P0 → P1 → P2 修复，补齐自动化测试，不推倒重写。
- 所有 agent **不要执行 git commit**；由 lead 统一审查、提交。
- 只修改自己负责的文件；发现别人的文件需要改动时，用消息通知对应角色或 lead，不要直接改。
- 不引入新运行时依赖（除测试依赖），不改数据库类型（继续 SQLite），不改变 UTC 时间约定。
- 不把 RTSP 密码、API Token 等敏感值写入代码或日志。

## 1. 文件所有权

| 角色 | 可写文件 |
|---|---|
| lead | `docs/**`、`.gitattributes`、最终集成；必要时协调冲突 |
| recorder | `app/recorder.py`（如需可新建 `app/recorder_status.py`） |
| media | `app/media.py`、`app/utils.py`、`app/probe.py` |
| backend | `app/config.py`、`app/db.py`、`app/web.py`、`app/worker.py`、`app/indexer.py`、`app/entrypoint.py`、新建 `app/retention.py` |
| frontend | `static/app.js`、`static/index.html`、`static/style.css` |
| deploy | `Dockerfile`、`docker-compose.yml`、`docker-compose.all.yml`、`.env.example`、`README.md`、`scripts/**` |
| qa | `tests/**`、`requirements-dev.txt` |
| reviewer | `AUDIT_FIX_REVIEW.md`（只写审查结论，不改生产代码） |

共享后端文件（`app/config.py`、`app/db.py`、`app/web.py`、`app/worker.py`、`app/indexer.py`、`app/entrypoint.py`）由 **backend 独占**。其他角色需要配置项、DB 字段或 API 变化时，先按本契约提出，由 backend 落地。

## 2. 录像器（recorder）

### 2.1 音频兼容

新增配置（backend 加，recorder 使用）：

- `RECORD_AUDIO_MODE=auto|copy|aac|none`，默认 `auto`；
- `RECORD_AUDIO_BITRATE=64k`。

语义：

- `auto`：启动/重连时探测 RTSP 音频 codec；MP4 可直接封装的（如 AAC）使用 copy，否则仅把音频转 AAC，视频始终 `-c:v copy`；
- `copy`：音频原样复制（用于确认兼容的场景）；
- `aac`：视频复制、音频转 AAC；
- `none`：只录视频。

目标：G.711 A-law / μ-law 摄像头在 `auto` 下也能录制，不能出现“不断失败、0 字节文件”的循环。

### 2.2 分片与异常恢复

- `SEGMENT_SECONDS` 默认值改为 **300 秒**（`config.py`、`.env.example`、Compose、README 一致）。
- 保留 `SEGMENT_AT_CLOCKTIME`。
- 允许 recorder 评估并实现可选的 `RECORD_FMP4`（建议默认 false，只有验证索引、HLS、导出都正常时才可启用）。即使不做 fMP4，也必须把分片缩短到 300 秒，保证异常终止的最坏损失不超过当前分片。
- 重连循环不能无限打印失败；失败状态要进入 recorder 状态文件。

### 2.3 Recorder 状态文件

Recorder 定期（至少每 5 秒）原子写入：

```text
/data/status/recorder.json
```

实际路径为 `settings.data_dir / "status" / "recorder.json"`。写入方式：写临时文件后 `os.replace`。

至少包含：

```json
{
  "camera_id": "camera1",
  "online": true,
  "recording": true,
  "recorder_pid": 1233,
  "ffmpeg_pid": 1234,
  "updated_at_ms": 0,
  "last_write_at_ms": 0,
  "last_segment_path": "",
  "last_segment_started_at_ms": 0,
  "last_error": "",
  "last_error_at_ms": 0
}
```

- `online`：recorder 进程存活；
- `recording`：FFmpeg 正在运行且最近有文件写入；
- `recorder_pid`：recorder Python 进程 PID（供启动时孤儿检查）；
- `last_write_at_ms`：当前或最近录像文件 mtime 的毫秒值；
- `last_error`：最近一次 FFmpeg 失败原因（脱敏），**恢复后仍保留**，用于诊断；
- `last_error_at_ms`：最后一次错误发生时间；
- 正常退出时至少把 `online` 写成 false，或让 web 端根据 `updated_at_ms` 判定过期。

### 2.4 启动孤儿 FFmpeg 清理（防重复录像）

当 recorder 进程本身被 SIGKILL（容器仍存活、supervisor 准备重启）时，旧 FFmpeg 子进程可能成为孤儿并继续写分片。Recorder 启动时必须：

1. 读取旧 `recorder.json` 的 `recorder_pid` / `ffmpeg_pid`；
2. 若旧 `recorder_pid` 仍存活则跳过清理（不要杀正在正常工作的 recorder）；
3. 若旧 recorder 已死、旧 `ffmpeg_pid` 仍存活，并且能证明它是本项目的 FFmpeg（Linux 读取 `/proc/<pid>/cmdline`，必须同时匹配 ffmpeg 与当前录像输出路径/模式；Windows 至少核对 ffmpeg 映像及命令行），才终止旧进程并等待退出；
4. 无法证明归属或平台不支持检查时，**不要杀**，只记录日志，保留 residual risk；
5. 清理后继续正常启动。

该逻辑必须有 kill/restart 路径测试，并在文档中说明残余风险。

## 3. 媒体与时间轴（media）

### 3.1 concat 时长

`ffconcat` 清单必须写入真实时长，例如：

```text
ffconcat version 1.0
file '/data/recordings/camera1/20261217/20261217T100000Z.mp4'
duration 300.120
```

- 所有 HLS、导出、事件切片路径统一使用带 duration 的 concat 清单；
- 用实际摄像头 HEVC 主码流验证 HLS 起点、`-ss` 定位和导出内容。

### 3.2 缺口与覆盖

- 严格区分“录像时间轴”和“文件连续播放时间轴”。
- 默认缺口容忍值从 3000ms 降低到 **500ms**（可新增 `RANGE_GAP_TOLERANCE_MS` 配置，默认 500）。
- 存在超过容忍值的缺口时：不得继续拼接；返回缺失区间信息，播放/导出返回可解释错误；事件切片保持等待/重试，不能生成错误片段。
- 大于容忍值的重叠需要裁剪或去重；很小的边界重叠可以容忍，但必须在测试中覆盖。

### 3.3 输出校验

- `run_clip()` 在生成前必须确认源区间完整覆盖，生成后用 FFprobe 校验输出时长/终点；
- 未达到请求范围时不得返回请求的结束时间冒充实际结束时间；应抛出可识别的“源不完整”或“生成失败”错误；
- 返回实际开始/结束时间；worker 只有在确认输出覆盖完整事件时才标记 `ready`；
- FFmpeg 导出必须有总超时（建议配置 `CLIP_TIMEOUT_SECONDS`，默认 1800），避免长期阻塞 worker。

### 3.4 其他媒体项

- `app/media.py` 的 `transcode = bool(transcode or settings.playback_transcode)` 改为显式请求可覆盖默认值；
- HLS 转码显式限制 GOP（保证分片时长可控）；
- 修复缩略图在部分 MJPEG/色彩范围下的兼容问题，必要时提供 PNG 或备用提取路径；
- 快速导出的实际起止时间要回写并展示；
- HLS 等待时间与超时策略在低配 NAS 上可配置，避免无限或过长阻塞。

## 4. 后端（backend）

### 4.1 数据库迁移

`Database.init()` 必须兼容已有 `app.db`，使用 `ALTER TABLE`/检测列方式补列，不能要求删库重建。

新增字段至少包括：

- `events.revision INTEGER NOT NULL DEFAULT 1`
- `events.retry_count INTEGER NOT NULL DEFAULT 0`
- `events.next_retry_at_ms INTEGER`
- `events.last_attempt_ms INTEGER`
- `events.failure_reason TEXT`
- `segments.status TEXT NOT NULL DEFAULT 'available'`（`available|missing|corrupted|recording`）
- 导出任务的实际开始/结束时间（如 `actual_start_ms`、`actual_end_ms`）。

### 4.2 事件接收与幂等

- `POST /api/events` 必须使用 SQLite 原子 upsert 或 `BEGIN IMMEDIATE` 事务，处理并发相同 `event_id`；两个并发请求不能返回 500。
- `caption`、`caption_json`、`model`、`prompt_version` 可独立更新；只更新 `caption_json` 时不能丢失。
- 事件时间修改必须递增 `revision`，并让正在处理旧版本的 worker 结果失效。

### 4.3 事件 Worker 与队列公平性

- 查询按重试到期时间/顺序执行，避免 50 条永久缺失事件把后面的新事件饿死。
- 使用 `retry_count`、`next_retry_at_ms`、`last_attempt_ms`、`failure_reason`。
- 暂时无录像：设置退避和下次重试时间，不阻塞其他事件；永久缺失或超过等待上限的事件要标记失败并解释。
- 处理事件时记录 revision；FFmpeg 完成后先确认 revision 未变化，再原子接受输出；否则丢弃旧结果并按新时间重生成。
- 事件视频使用临时文件 + 原子替换，避免覆盖新版本文件。
- 导出与事件处理要公平调度：持续有导出任务时，事件不能长期得不到处理。

### 4.4 索引、录像状态与健康

**段边界连续性（新增）**：真实录制/索引会得到毫秒级的相邻分片边界差（媒体验证：+2/+8/+2 ms 缺口、−11/−35 ms 重叠）。精确事件切成要求 gap-free；若索引保留这些毫秒差，跨分片事件会错误地等待/失败。因此在索引层增加 `SEGMENT_BOUNDARY_SNAP_MS`（默认 100ms）：

- 对按时间排序的可用分片，若 `|next.start_ms - prev.end_ms| <= snap`，将下一分片起点归一到上一分片终点（或等价地使二者连续）；
- 超过 snap 的缺口/重叠不得悄悄归一，继续按缺口/重叠规则处理；
- 归一化后更新 DB（以及 A/B 时间轴），必要时对已有 DB 做一次校正；
- 必须测试“毫秒级边界差 → 连续时间轴 → 精确事件切成成功”和“大于 snap 的真实缺口不被归一”。

- Indexer 需要：
  - 标记被删除的录像为 `missing`，多次扫描/挂载异常保护；
  - 文件恢复后可恢复为 `available`；
  - 支持 sidecar 更新触发重新索引；
  - 增加近期目录增量扫描，低频全量校验，避免长期全量遍历 10 万+ 文件。
- 健康信息至少提供：

```json
{
  "ok": true,
  "camera_id": "camera1",
  "database": true,
  "recorder_online": true,
  "recording": true,
  "last_write_at_ms": 0,
  "last_segment_end_ms": 0,
  "current_segment_bytes": 0,
  "disk_free_bytes": 0,
  "disk_total_bytes": 0,
  "pending_events": 0,
  "pending_exports": 0,
  "indexer_healthy": true,
  "worker_healthy": true,
  "indexer_last_scan_ms": 0,
  "worker_last_heartbeat_ms": 0,
  "recorder_last_error": "",
  "recorder_last_error_history": "",
  "recorder_last_error_at_ms": 0
}
```

- Recorder 状态从 `status/recorder.json` 读取并判断新鲜度；worker/indexer 心跳由本进程维护。
- `recorder_last_error` 只在 recorder 离线、未录像或状态过期时暴露当前错误（用于前端红色告警）；`recorder_last_error_history` 始终保留最近一次错误供诊断，健康恢复后不应让前端长期显示红色错误。
- `/api/health` 与 `/api/status` 保持兼容；`/api/health` 可被 Docker 健康检查使用。
- 前端轮询使用新字段；页面长时间打开时录像状态要更新。

### 4.5 保留策略和磁盘水印

新增配置并由 backend 实现定时清理：

- `RECORD_RETENTION_DAYS`：录像保留天数；
- `EVENT_RETENTION_DAYS`：事件/片段/缩略图保留天数；
- `EXPORT_RETENTION_DAYS`：导出文件保留天数；
- `MIN_FREE_SPACE_GB`、`MIN_FREE_SPACE_PERCENT`：磁盘低于阈值时清理旧文件并暴露健康状态。

要求：

- 保留值为 0 时禁用自动删除；
- 默认代码值建议 0，避免意外删档；`.env.example`/Compose 可给推荐值（录像 60 天、事件 90 天、导出 7 天）；
- 删除文件时必须同步更新数据库，并跳过正在写入的分片；
- 清理失败要记录日志，不使 Web 或 worker 崩溃。

### 4.6 单容器监督与 API

- 单容器 `APP_ROLE=all` 必须持续监视 recorder 子进程；子进程异常退出时要么重启并进入状态，要么让主容器失败退出，不能出现“Web 正常、录像已停”却无人发现。
- 事件/导出列表支持分页（`limit`/`offset`，返回 `total`）；现有默认值保持兼容。
- 补丁后的 API 变化同步给 frontend/deploy。

## 5. 前端（frontend）

- 修复事件 700ms 跳转丢失：在回放页保留毫秒级起止时间（可用隐藏 ms 状态/更高精度控件；最终 `/api/play` 请求必须带毫秒精度）。
- 事件页和导出列表支持分页；不再只显示 200/50 条。
- 转码复选框与环境变量默认值一致：取消勾选必须能真正关闭转码。
- 增加录像健康状态展示（摄像头在线、正在录像、磁盘、待处理事件/导出、worker/indexer 状态），轮询更新。
- 保留现有中文视觉风格和移动端布局。

## 6. 部署（deploy）

- 修复 Dockerfile 的 HEALTHCHECK 与 `web`/`recorder` 角色不匹配：新增角色感知的 `scripts/healthcheck.py` 或等价方案。
- `docker-compose.yml` / `docker-compose.all.yml` 同步新增配置项，保留双容器模式推荐。
- `.env.example` 提供音频模式、300 秒分片、保留策略、磁盘水印、健康检查相关配置。
- README 更新：新默认值、缺口行为、保留策略、健康查看、音频兼容、fMP4 状态、事件重试/版本、未验证的 Docker/TrueNAS 限制。
- 不覆盖用户的真实 `.env`；所有真实 RTSP 凭据不写入文档或代码。

## 7. 测试（qa）

优先覆盖审计报告的验证项：

- 录像音频兼容：AAC、G.711 A-law、G.711 μ-law、无音频；
- 异常终止后的当前文件/索引行为；
- concat 带 duration 后的 A/B 定位；
- 缺口/重叠/导出时长与内容；
- 事件边界、缺失录像等待、50 条缺失队列公平性；
- 并发相同 `event_id`、处理中修改时间、caption_json 单独更新；
- 移除录像后的索引失效与恢复；
- 分页、毫秒精度、健康接口、保留策略。

测试应能在本机 Python/FFmpeg 环境运行；无法测试 Docker 时在报告中明确说明。

## 8. 独立复核（reviewer）

reviewer 不修改生产代码，复核：

- 审计报告 P0-01～P0-06、P1-01～P1-06 是否都有对应修复和测试；
- 是否引入回归、竞态或数据丢失风险；
- 最终测试和接口行为是否与报告/契约一致；
- 在 `AUDIT_FIX_REVIEW.md` 写明结论、残余风险和未验证项。
