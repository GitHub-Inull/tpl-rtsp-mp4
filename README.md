# RTSP 录像台

一个可在  Docker 上运行的 RTSP 录像台，适用于NAS 负责：

- RTSP **主码流**录像（视频 `-c copy`；音频按兼容模式复制或只转音频为 AAC）；
- 录像文件索引、A/B 时间段播放（带真实时长的 concat 清单）；
- 主页面默认实时预览 RTSP（web 进程按需把 `LIVE_RTSP_URL` 转为 HLS；建议使用摄像头子码流）；
- “分片”页按时间倒序展示已索引的 MP4 分片缩略图、起止时间、时长与大小；
- 按 A/B 时间段导出 MP4（快速复制 / 精确重编码，均校验输出是否覆盖请求区间）；
- 接收外部设备的人物检测结果和 VLM 转述结果（幂等、可修订、带重试队列）；
- 事件列表（转述文字、时间、缩略图、事件片段）；
- 录像健康状态、保留策略与磁盘水位清理。

> **外部依赖说明**：本镜像**不包含 ultralytics/torch，不包含 VLM 模型，也不直接调用转述模型 API**。人物检测、标定与可选的图片转述由独立的 YOLO 服务（`tools/yolo_monitor`，部署在另一台内网主机）完成；外部检测设备仍可通过 `POST /api/events` 提交事件。NAS Web 只负责录像、索引、切片、存储、清理、实时预览和网页展示，并通过内部 HTTP 代理提供 YOLO 监控页、把事件页已就绪的 clip 转发给该服务重新转述（见“YOLO 监控与事件重新转述”）。外部检测设备使用子码流；本容器**录像**使用主码流。实时预览可在 `.env` 中把 `LIVE_RTSP_URL` 指向子码流（推荐）或主码流，由 web 进程按需建立一个额外的 RTSP 连接并转为 HLS。

## 架构

推荐的双容器模式（`docker-compose.yml`）：

```text
摄像头主码流 ──> recorder 容器（FFmpeg，视频 -c copy）
                    ├─ 300 秒 MP4 分片 ──> /data/recordings ──> indexer ──> SQLite
                    └─ /data/status/recorder.json ──> /api/health（Web 读取）
                                                          │
外部检测设备（子码流）                                    ▼
  YOLO + 外部 caption API ──POST /api/events──> web 容器（FastAPI / Web UI /
                                                   索引器 / 媒体 Worker / HLS / 保留清理）
                                                          │
                                             播放 / 导出 / 事件片段 / 健康状态
摄像头子码流（可选 LIVE_RTSP_URL）──> web 容器 live FFmpeg ──> 实时 HLS（默认首页播放）
```

- **web**：Web/API、SQLite、索引器、媒体 Worker、HLS、实时预览 HLS、事件/导出、保留清理；
- **recorder**：只运行 RTSP 录像。更新或重启 web 容器时录像不中断，这是推荐双容器的原因；
- **all**：单容器模式，由 `app/entrypoint.py` 同时启动 Web 和录像子进程，并监督录像子进程（见“健康监控”）。

## 本次审计修复的主要行为变化

如果你从审计修复前的版本升级，请先看这一节：

- **分片默认值从 3600 秒改为 300 秒**（`app/config.py`、`.env.example`、两份 Compose、本 README 一致）。异常断电/FFmpeg 崩溃时，最坏损失从接近 1 小时降到当前 5 分钟分片。
- **音频兼容**：旧版对音频也 `-c copy`，使用 G.711 A-law/μ-law 的摄像头会反复生成 0 字节文件；新版 `RECORD_AUDIO_MODE=auto` 自动探测，MP4 可封装的音频（如 AAC）直接复制，否则只把音频转成 AAC（默认 64k），视频始终原码流复制。也支持 `copy`/`aac`/`none` 强制模式。
- **回放/导出时间轴**：concat 清单写入每个文件的真实 `duration`，修复原码流 HLS/导出定位偏移；缺口容忍从 3000 ms 降到 **500 ms**。
- **缺口与输出校验**：超过容忍值的缺口不再被静默“压缩”，播放/导出返回缺失区间错误；精确导出和事件切片都会校验源覆盖与输出时长；事件只有确认完整覆盖后才变为 `ready`。
- **事件队列**：增加 `revision`、重试/退避、失败原因；处理中事件时间被修改时旧结果作废并重生成；缺失录像不再阻塞队列；并发相同 `event_id` 不再返回 500；`caption`、`caption_json`、`model`、`prompt_version` 可独立更新。
- **索引**：删除/移动的录像会标记为 `missing`（多次扫描确认，防止挂载异常误清空），恢复后自动回到 `available`；sidecar 更新可触发重索引；近期目录增量扫描 + 低频全量校验。
- **健康监控**：`/api/health` 返回数据库、录像器、磁盘、Worker/Indexer 等真实状态；recorder 原子写入状态文件；Docker 健康检查改为**角色感知**（修复 recorder 容器因不提供 HTTP 而永远 unhealthy 的问题）。
- **保留策略**：新增录像/事件/导出保留天数与磁盘水位清理（代码默认 0，即默认不自动删除；`.env.example` 与 Compose 给出推荐值 60/90/7 天、100 GB/10%）。
- **其他**：FFmpeg 导出/切片总超时 `CLIP_TIMEOUT_SECONDS`、HLS 等待超时可配置、HLS 转码限制 GOP、转码复选框可显式覆盖默认值、缩略图兼容回退、事件毫秒精度跳转、事件/导出分页、单容器录像子进程监督。

**升级注意**

1. 旧 `.env` 中若保留了 `SEGMENT_SECONDS=3600`，仍按 3600 运行；想用 5 分钟分片请显式改为 300。旧的长录像仍可被索引和播放。
2. **保留策略**：代码默认值为 0（不删除），但 Compose 与 `.env.example` 采用推荐值（录像 60 天/事件 90 天/导出 7 天）。旧 `.env` 没有这些键时，升级后 Compose 会按推荐值启用自动清理。若你不想自动删除，请在 `.env` 中显式写入 `RECORD_RETENTION_DAYS=0`、`EVENT_RETENTION_DAYS=0`、`EXPORT_RETENTION_DAYS=0`、`MIN_FREE_SPACE_GB=0`、`MIN_FREE_SPACE_PERCENT=0`。
3. 现有 `app.db` 会自动迁移（新增列/字段），不需要删库重建。详见“索引与录像失效”。
4. 音视频默认 `auto` 只转音频，CPU 占用远低于视频转码；如已确认摄像头音频与 MP4 兼容，可改 `RECORD_AUDIO_MODE=copy`。

## 快速开始

需要 Docker Engine 和 Docker Compose（linux/amd64）。

```bash
cp .env.example .env
# 编辑 .env：填写 RTSP_URL（recorder 主码流）、LIVE_RTSP_URL（web 实时预览，建议子码流）、
# DATA_HOST_PATH、API_TOKEN 等；保留策略默认是推荐值，不想自动清理请显式设为 0（见“升级注意”）。
# 通过 HTTPS 反向代理访问时设置 AUTH_COOKIE_SECURE=true；首次打开网页会要求创建第一个用户。
# 镜像由 GitHub Actions 构建并推送到 GHCR；包为私有的话先执行：docker login ghcr.io
docker compose pull
docker compose up -d
```

> 镜像由仓库的 [GitHub Actions](.github/workflows/publish-image.yml) 在每次 push 到 `main` 时构建，默认地址为 `ghcr.io/github-inull/tpl-rtsp-mp4:latest`，同时保留每个 commit 的 SHA 标签。首次合并后请等 Actions 完成再 pull；如果 GHCR 包被设为私有，需要先 `docker login ghcr.io`。本机源码构建可用 `docker compose up -d --build`。

打开：

```text
http://NAS-IP:8080          # 网页（未登录/首次使用会跳转到 /login）
http://NAS-IP:8080/login    # 登录 / 首次创建用户
http://NAS-IP:8080/docs     # API 文档（需要登录）
http://NAS-IP:8080/api/health  # 健康与录像状态（保持公开，供健康检查使用）
```

首次打开网页且 `users` 表为空时，会要求创建第一个用户；之后所有页面（含 `/docs`）和 API（除 `/api/health`、带 `API_TOKEN` 的 `POST /api/events` 等公开项）都需要登录。所有已登录用户权限相同（见“登录认证、会话与行为审计”与“安全与访问控制”）。

查看容器与健康状态：

```bash
docker compose ps
docker inspect --format '{{.Name}} {{.State.Health.Status}}' $(docker compose ps -q)
docker compose logs -f --tail=100
```

停止：

```bash
docker compose down
```

如果只能运行一个容器（例如某些 TrueNAS Custom App 不能定义两个服务），用：

```bash
docker compose -f docker-compose.all.yml pull
docker compose -f docker-compose.all.yml up -d
```

也可以本地构建：`docker compose -f docker-compose.all.yml up -d --build`。

单容器模式由同一个进程启动录像子进程和 Web 服务，耦合度更高；**正常情况下更推荐双容器的 `docker-compose.yml`**。单容器模式会监督录像子进程，异常退出时重启，超过限制则让容器退出交给 Docker 重启（见“健康监控”）。

## Docker 镜像与角色

### GHCR 镜像（GitHub Actions 构建）

仓库在每次 push 到 `main` 后构建并发布镜像：

```text
ghcr.io/github-inull/tpl-rtsp-mp4:latest
ghcr.io/github-inull/tpl-rtsp-mp4:<full git commit sha>
```

- 构建平台固定 `linux/amd64`，适合 x86_64 TrueNAS / Docker；
- 工作流见 [.github/workflows/publish-image.yml](.github/workflows/publish-image.yml)；
- 两个 Compose 服务的镜像由 `IMAGE_REPO` 和 `IMAGE_TAG` 控制，默认分别指向 GHCR 和 `latest`；
- NAS 上无需构建源码：`docker compose pull && docker compose up -d` 即可；
- 如果 GHCR package 是私有的，请在 NAS 上 `docker login ghcr.io`（用有 `read:packages` 权限的 token）；公开 package 不需要登录；
- 回滚时把 `.env` 中的 `IMAGE_TAG` 设为某个旧 commit 的完整 SHA，再 `docker compose up -d`。

### 自动更新到最新 main

推荐用 **GitHub Actions 构建 → NAS 定时拉取**，不要在 J3455 上构建镜像：

1. 合并/推送修复到 `main`，Actions 自动构建并推送 `:latest`；
2. NAS 上的定时任务执行 [scripts/auto-update.sh](scripts/auto-update.sh)。

```cron
# 每天 04:00（Asia/Shanghai）拉取并重建；按你的时区/维护窗口调整
0 4 * * * cd /mnt/pool/apps/tpl-rtsp-mp4 && /bin/sh scripts/auto-update.sh
```

TrueNAS 可在 **System Settings → Cron Jobs** 里创建等价任务，命令填：

```text
cd /mnt/pool/apps/tpl-rtsp-mp4 && /bin/sh scripts/auto-update.sh
```

脚本执行 `docker compose pull`、`docker compose up -d`，并清理 dangling 镜像。它更新的是 GHCR 镜像，不依赖 NAS 上的 Git 工作树。Gitea/非 GitHub 场景可等价配置自己的 CI。

注意：

- 每次 `docker compose up -d` 重建容器都会让 recorder 重启；优雅停止会尽量写完当前分片，但仍有短暂录像空档。建议凌晨执行，不要每 5 分钟更新；
- 推荐双容器模式；`web` 与 `recorder` 共用镜像，镜像更新会重建两个服务；
- 更新前建议备份 `/data`（至少 `app.db`）；应用会自动执行 SQLite 迁移，数据卷不会被镜像更新删除；
- 不要用 Watchtower 代替 CI：Watchtower 只会拉 registry 镜像，不会从 Git 构建；如果镜像没有先由 Actions 推上去，它只会“保持旧镜像”。

### TrueNAS SCALE Custom App（YAML）

如果你使用 TrueNAS SCALE 的 **Custom App（YAML）**，不要使用仓库里的 `.env` / `docker-compose.yml` 直接粘贴：`.env` 不会被 Custom App 读取，容器内的 `/app/.env` 也不会持久化。

使用仓库提供的内联配置版本：

- [truenas-custom-app.yml](truenas-custom-app.yml)：推荐的双容器版本（`web` + `recorder`）；
- [truenas-custom-app-single.yml](truenas-custom-app-single.yml)：TrueNAS 版本只支持单服务时使用（`archive`，`APP_ROLE=all`）。

使用前：

1. 把 YAML 中所有占位符替换为实际值：
   - `/mnt/pool/apps/tpl-rtsp-mp4/data`（宿主机 dataset 路径）；
   - `rtsp://USER:PASSWORD@CAMERA_HOST:23456/stream1`（主码流，录像）；
   - `rtsp://USER:PASSWORD@CAMERA_HOST:23456/stream2`（子码流，实时预览）；
   - `replace-with-a-long-random-token`（`API_TOKEN`）。
2. 在 TrueNAS 上创建数据 dataset，并确认容器（root）可写；`/data` 中保存录像、`app.db`、事件、导出、缓存和状态。
3. 把 YAML 粘贴到 Custom App；配置全部在 `environment:` 里，不再需要 `.env`。
4. 修改配置时编辑 Custom App YAML 后重新部署，而不是 `docker exec` 改容器内文件。

注意：`scripts/auto-update.sh` 是给**宿主机 `docker compose` 项目**的；TrueNAS 托管的自定义应用不一定会读取宿主机的 compose 文件，因此该 cron 不能保证更新 Custom App。Custom App 的镜像更新请通过 TrueNAS 的应用更新/重新部署流程（或把 YAML 中的镜像改为目标 commit SHA 后重新部署）；如需在 Custom App 内自动跟随 GHCR，可再考虑 Watchtower（需要 Docker socket，安全性与 TrueNAS 版本兼容性需评估）。

### 本地构建

```bash
docker build --platform linux/amd64 -t ghcr.io/github-inull/tpl-rtsp-mp4:latest .
```

或：

```bash
sh scripts/build_image.sh
```

本地开发时也可以设置 `IMAGE_REPO=tpl-rtsp-mp4 IMAGE_TAG=local` 后执行 `docker compose up -d --build`，避免覆盖 GHCR tag。

镜像内的运行角色由 `APP_ROLE` 控制：

| APP_ROLE | 作用 | Docker 健康检查实际检查的内容 |
|---|---|---|
| `web` | Web、API、索引、导出任务、事件切片、保留清理 | `GET /api/health`：HTTP 200 且 `ok=true`（`ok` = 数据库 + Media Worker + Indexer 健康；recorder 状态单独上报，不属于 `ok`） |
| `recorder` | 只运行 RTSP 录像 | `/data/status/recorder.json`：心跳新鲜、`online=true`、`recording=true`、`ffmpeg_pid` 存活、`last_write_at_ms` 近期有写入 |
| `all` | 同时运行 Web 和录像（单容器） | 以上两者都要满足 |

旧版 Dockerfile 对所有角色统一检查 `http://127.0.0.1:8080/api/health`，而 `recorder` 角色不提供 HTTP，导致正常录像时 recorder 容器也会被标记 unhealthy。现在由 `scripts/healthcheck.py` 根据 `APP_ROLE` 选择检查方式：

- Dockerfile 的默认 `HEALTHCHECK` 调用 `/app/scripts/healthcheck.py`；
- 两份 Compose 为每个服务显式配置同样的健康检查（`interval: 30s`、`timeout: 10s`、`start_period: 60s`、`retries: 3`），与 `APP_ROLE` 放在一起便于阅读；
- 脚本只用 Python 标准库（镜像中没有 curl/wget），输出单行诊断信息，不包含 RTSP 凭据、Token 或 `last_error` 原文。

健康检查的判定阈值（`/api/health` 与健康检查脚本共用）：

| 变量 | 默认 | 含义 |
|---|---|---|
| `RECORDER_STATUS_MAX_AGE_SECONDS` | `15` | `recorder.json` 的 `updated_at_ms` 超过该秒数 → recorder 离线 |
| `RECORDER_MAX_WRITE_AGE_SECONDS` | `30` | `last_write_at_ms` 超过该秒数 → 不算正在录像 |

recorder 每 2 秒写一次状态；`recording` 只有在 FFmpeg 存活且最近 15 秒内观察到了录像文件写入时才为 true。所以“进程还在但不写文件”的情况会被识别为不健康。Docker 健康检查每 30 秒一次、连续 3 次失败才标记 `unhealthy`，因此从录像停止到 Docker 显示 `unhealthy` 通常需要约 1～2 分钟。

> 注意：Docker 的 `restart` 策略只会在**容器进程退出**时重启容器；容器被标记为 `unhealthy` 本身不会触发重启。双容器模式下 recorder 进程异常退出会由 `restart: unless-stopped` 重启；单容器模式下由 entrypoint 监督录像子进程（见“健康监控”）。生产环境建议对 `/api/health` 的 `recording` 或容器健康状态配置外部告警。

如果构建机不是 NAS，可以导出镜像后传到 NAS：

```bash
docker save tpl-rtsp-mp4:latest -o tpl-rtsp-mp4.tar
# NAS 上
docker load -i tpl-rtsp-mp4.tar
```

如果 TrueNAS 的 Custom App 不支持 `build:`，直接用 GHCR 镜像即可（见“GHCR 镜像”）：Compose 中 `recorder` 与 `web` 共用同一个 GHCR 镜像；两份 Compose 都固定 `platform: linux/amd64`，适配 x86_64 TrueNAS（J3455 等）。

## 数据目录

容器内统一使用 `/data`，通常映射到 NAS 上的一个数据集：

```text
/data/
  recordings/camera1/YYYYMMDD/YYYYMMDDTHHMMSSZ.mp4   # 300 秒分片（默认）
  status/recorder.json                               # recorder 运行状态（原子写入）
  app.db                                             # SQLite（WAL 模式）
  hls/                 # 临时播放会话，启动时会清理
  events/clips/        # 事件片段
  events/thumbnails/   # 事件缩略图
  exports/             # 导出任务结果
  cache/               # FFmpeg 临时文件
```

录像文件名为 UTC。容器内时区固定为 UTC，网页按浏览器本地时区显示。

- 容器内以 root 运行以兼容 TrueNAS 数据集权限。如需非 root 运行，请自行调整数据集权限并覆盖镜像用户；此时请确保 `recordings/`、`status/`、`app.db` 等路径可写（`status/` 目录会自动创建）。
- `status/recorder.json` 是运行时状态文件，不包含 RTSP URL、密码或 Token；`last_error` 会做凭据脱敏。
- 保留策略清理会更新数据库并跳过仍在写入的分片；外部手动删除录像时，索引器会先标记 `missing`（见“索引与录像失效”）。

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

判断“刚录完”的条件是 `mtime` 与 `文件名时间 + duration` 相差在 15 秒以内；如果文件是后来复制/导入的，`mtime` 会很新，这时继续使用文件名时间。文件名里的时间一律按 UTC 解释。若已有文件来自本地时间命名，请先重命名或提供 sidecar，否则时间会偏移。新补充的 sidecar 即使主视频文件大小/mtime 不变，也会触发重新索引。

## 录像

环境变量：

- `RTSP_URL`：主码流地址；
- `SEGMENT_SECONDS`：默认 `300`，即 5 分钟分片；
- `SEGMENT_AT_CLOCKTIME`：是否尽量按整点/整分切分；
- `RTSP_TIMEOUT_US`：RTSP socket 超时，默认 15 秒；
- `RECORD_AUDIO_MODE` / `RECORD_AUDIO_BITRATE`：音频兼容模式与 AAC 码率；
- `RECORD_FMP4`：可选 fMP4 开关，默认 `false`；
- `RECORD_STALL_TIMEOUT_SECONDS`：无文件写入的卡流判定时间，默认 60 秒。

分片长度与异常损失：

| 分片长度 | 每天文件数 | 单次异常中断可能损失 |
|---|---|---|
| 3600 秒（旧默认） | 24 | 接近 60 分钟 |
| 300 秒（新默认） | 288 | 接近 5 分钟 |
| 60 秒 | 1440 | 接近 1 分钟 |

普通 MP4 需要在文件结束时写入 `moov` 等元数据；突然断电、容器被强杀或 FFmpeg 崩溃时，当前未写完的分片可能无法读取（`moov atom not found`）。300 秒分片把最坏损失限制在当前分片内，同时明显缩短事件片段的等待时间。索引器会忽略/标记不可读文件，这类失败会体现在索引状态、`indexer_last_error` 与日志中，不再只是静默的 `last_error=None`。

- **正常停止/升级**：Docker 停止容器时发送 SIGTERM（`stop_grace_period: 30s`），recorder 会让 FFmpeg 收尾并写完当前 MP4（最多等待约 15 秒）；正常停止会尽量保留当前分片。Windows 上对应的是向 FFmpeg 自己的进程组发送 CTRL_BREAK（recorder 让 FFmpeg 保持独立进程组）。
- **异常强杀后的 FFmpeg 孤儿清理**（契约 §2.4）：如果 recorder 被 SIGKILL（或容器异常）而 FFmpeg 仍作为孤儿进程继续写文件，下次 recorder 启动时会读取旧状态文件：仅当旧 `recorder_pid` 已不在、`ffmpeg_pid` 仍存活、且能证明该进程属于本服务（Linux 检查 `/proc/<pid>/cmdline` 含 ffmpeg 与当前 `recordings/<camera>/%Y%m%d/%Y%m%dT%H%M%SZ.mp4` 输出模式；Windows 检查 Win32_Process 命令行）时，才优雅结束孤儿再开始录像。旧 recorder 仍存活、`recorder_pid` 缺失或无法证明归属时**不会杀进程**，只记录残留风险。容器整体停止会同时结束二者。
- **fMP4 与异常终止**：`RECORD_FMP4=false`（默认）时，FFmpeg/recorder 被强杀会丢失当前普通 MP4 分片（不可读）；开启 fMP4 后，被强杀的当前分片可恢复到最后一个完整 fragment（合成样本验证：恢复约 2.3 秒 vs 普通 MP4 为 0 秒），但跨过截断尾部的导出/seek 可能提前结束或报错。因此 fMP4 仍需真实摄像头验证，默认关闭。

### 音频兼容

FFmpeg 写法固定为视频 `-c:v copy`，音频由模式决定：

| `RECORD_AUDIO_MODE` | 行为 | 适用场景 |
|---|---|---|
| `auto`（默认） | 启动/重连时探测 RTSP 音频 codec：MP4 可直接封装的（AAC、MP3、AC-3/E-AC-3、ALAC）原样复制；其余（G.711 A-law/μ-law、PCM、G.722/G.726、Opus 等）只把音频转成 AAC（`-c:a aac -b:a 64k`） | 大多数摄像头，尤其 G.711 A-law/μ-law |
| `copy` | 音频原样复制 | 已确认音频与 MP4 兼容、想完全不做音频转码 |
| `aac` | 音频转 AAC，视频仍复制 | 明确想统一成 AAC |
| `none` | 只录视频，不带音频 | 不需要声音或排查音频问题 |

G.711 A-law/μ-law 在 `auto` 下会被转成 AAC，不再出现“不断失败、0 字节文件”的循环。`auto` 还有两级兜底：探测失败时直接回退为“只转音频 AAC”；若原样复制的音频被 MP4 封装器拒绝，下一次重连会自动升级为 AAC，而不是无限重试同一个失败命令。音频转码的计算量远低于 4K 视频转码，适合 J3455 一类低功耗 NAS。`RECORD_AUDIO_BITRATE` 默认 `64k`。

### fMP4（可选，默认关闭）

`RECORD_FMP4=true` 时 recorder 改用 fragmented MP4（`movflags=+frag_keyframe+empty_moov+default_base_moof`），分片仍由 segment muxer 按 `SEGMENT_SECONDS` 生成；FFmpeg 被强杀时，当前分片可恢复到最后一个完整 fragment（合成样本验证约 2.3 秒，可读内容显著多于普通 MP4 的 0 秒），但跨过截断尾部的导出/seek 可能提前结束或报错。该功能**默认 `false`**，启动时 recorder 会打印“实验性”警告；开启前必须用真实摄像头验证索引、HLS 播放、导出、事件切片，以及强制中断/断电后的文件可读性与截断尾部行为。未验证前请保持 `false`：普通 MP4 + 300 秒分片仍是默认与推荐配置，300 秒分片已把最坏损失限制在当前分片内，不要用 fMP4 代替分片缩短。

### 断流重连与状态文件

- 摄像头断流或 FFmpeg 退出后，recorder 会重连：重连延迟从 2 秒开始指数退避，最长 30 秒；连续失败时重复的 FFmpeg 错误行会被抑制，失败原因写入日志与状态文件的 `last_error`（已脱敏）。一次失败尝试留下的 0 字节占位分片会被清理，不会堆积成“0 字节文件循环”。
- `auto` 音频模式在重连时会重新探测音频；一次稳定写入超过约 10 秒的尝试会把重连延迟复位，并清除自动音频回退状态。
- 如果 FFmpeg 进程存活但长时间没有文件写入（默认 `RECORD_STALL_TIMEOUT_SECONDS=60`；启动宽限约 20 秒，`recording` 在约 15 秒无写入后转为 false），recorder 会结束卡住的 FFmpeg 并重连。
- 状态文件 `/data/status/recorder.json` 至少每 2 秒原子写入一次（临时文件 + `fsync` + `os.replace`），包含：

| 字段 | 含义 |
|---|---|
| `camera_id` | 摄像头 ID |
| `online` | recorder 进程存活 |
| `recording` | FFmpeg 正在运行且最近（默认 15 秒内）有录像文件写入 |
| `ffmpeg_pid` | 当前 FFmpeg PID；无 FFmpeg 时为 0 |
| `updated_at_ms` | 状态文件心跳时间（毫秒，UTC） |
| `last_write_at_ms` | 当前或最近录像文件 mtime（毫秒）；从未写入时为 0 |
| `last_segment_path` | 最近观察到的录像文件路径 |
| `last_segment_started_at_ms` | 最近分片开始时间 |
| `last_error` | 最近一次失败原因（脱敏，恢复后保留到被新错误替换） |

附加字段（`last_segment_end_ms`、`current_segment_bytes`、`consecutive_failures`、`next_retry_at_ms`、`last_error_at_ms`、`audio_codec`、`audio_action`、`recorder_pid`）为增量信息，旧消费者可忽略。正常退出（SIGTERM/SIGINT）时会把 `online`/`recording` 写为 false。

### 事件片段的可见延迟

默认 300 秒分片下，事件发生在当前分片时，主码流 MP4 要等当前分片写入完成并进入索引后，NAS 才能生成“事件片段/缩略图”：

- 事件条目、转述文字可以立即出现（建议外部设备在 POST 事件时带缩略图）；
- 没有外部缩略图时，事件刚出现会先显示占位图；NAS 从主码流生成的缩略图/事件片段可能需要等当前分片关闭（最多约 5 分钟）加索引间隔（默认 30 秒）；
- 如果希望事件片段更快出现，可把 `SEGMENT_SECONDS` 改小，例如 60，代价是文件数量增加（1440 个/天）；不要用极端小的分片替代转码或保留策略；
- 事件片段只有在录像完整覆盖事件区间、且输出校验通过后才会变成 `ready`；录像暂缺时会等待/重试，而不是生成不完整片段（见“事件接入”）。

## 播放与导出

界面：

- 顶部标签顺序：`回放与导出`、`分片`、`事件`；
- **主页面播放器默认播放 RTSP 实时 HLS**（静音自动播放；原生控件可开声音）；
- `实时播放` 按钮（位于“播放区间”之前）：重新连接/切换到实时预览；浏览器允许时会先尝试带声音播放，被拦截则退回静音；
- `分片` 标签：按开始时间倒序列出已索引的 `available` MP4 分片，显示缩略图、起止时间（本地时间）、时长、编码/分辨率/大小；可翻页、刷新，`在回放中打开` 会把该分片起止时间（含毫秒）填入回放；
- `回放与导出`：选择 A/B 时间；页面打开时如果实时预览可用会自动进入直播，点击 A/B 播放前会切换到录像回放；
- `播放区间`：按需生成 HLS 会话；
- `快速导出`：原码流复制，起点落在关键帧；
- `精确导出`：重新编码，按选定的 A/B 时间切边并校验输出；默认 `原始分辨率`。3.5 GB 内存的 NAS 上，4K 源按原始分辨率重编码可能被内存不足触发 OOM killer，ffmpeg 会以 `code -9` 终止；失败时请改用 720p/1080p 或快速导出，错误信息会提示 OOM；
- `兼容转码播放` 复选框：显式控制本次**录像回放**是否转码，不再被环境变量默认值“强行开启”；
- 分片缩略图按需生成并缓存在 `cache/segment-thumbnails/`；每个分片第一次请求会调用一次 FFmpeg 抽帧，之后复用；
- 实时预览使用 `settings.live_dir`（`/data/hls/live`）下的临时 HLS 会话，页面关闭/无访问后 `LIVE_IDLE_SECONDS`（默认 60 秒）自动停止；打开页面会重新启动。

浏览器播放说明：

- 4K HEVC 需要浏览器支持 HEVC 解码。部分 Chrome/Edge 在支持硬件 HEVC 的机器上可以播放，Safari 兼容性较好；
- 原码流（copy）HLS 对带 HEVC B 帧的流可能因重排序延迟产生时间偏移；当前 TP-Link 主码流实测为 HEVC Main、`has_b_frames=0`、PTS==DTS，不触发该问题。若将来更换为带 B 帧的码流且对 A/B 时间对齐敏感，请使用转码播放/精确导出并在真实摄像头上重新验证；
- 如果不能播放，勾选“兼容转码播放”，NAS 会生成 H.264 720p HLS。J3455 上转码较慢，不建议作为常态；
- HLS 转码会显式限制 GOP（关键帧间隔），让分片时长可控；
- **实时预览**由 web 容器按需运行一个 FFmpeg，把 `LIVE_RTSP_URL` 转成 HLS。默认 `LIVE_TRANSCODE=true`，按 `TRANSCODE_HEIGHT` 上限缩放（例如子码流 640×360 不会被强行放大到 720p）；如果客户端能直接解码源码流，可设 `LIVE_TRANSCODE=false`。4K 主码流做实时转码在 J3455 上不可行，请在 `.env` 中把 `LIVE_RTSP_URL` 指向子码流；
- 实时预览和录像主码流会各占一个摄像头 RTSP 连接；如果摄像头连接数限制导致断流，请降低预览并发或改用支持多连接的账号/配置；
- 实时预览默认静音自动播放以兼容浏览器自动播放策略；需要声音请在播放器控件中取消静音，或点击“实时播放”；
- 事件片段默认按 H.264 720p 生成，浏览器兼容性更好，但同样消耗 NAS CPU；
- 快速导出是 stream copy，不能保证帧级精确（起点对齐关键帧）；精确导出会重编码并校验实际输出覆盖范围；
- 缩略图在部分 MJPEG/色彩范围场景下会自动回退到兼容的提取路径（必要时输出 PNG），避免旧版本 FFmpeg 的编码错误导致缩略图一直失败。

### 时间轴、缺口与输出校验

- 每个 concat 清单中的录像文件都带真实 `duration`，HLS、导出和事件切片使用同一套带 duration 的清单，修复原码流回放起点偏移；
- 原码流（copy）HLS 从请求起点之前最近的关键帧开始生成，会话返回 `start_position_ms`（相对预卷起点的偏移），播放器据此跳过预卷、从接近请求 A 点的位置开始播放；转码 HLS 与精确导出按请求时间切边。精确切片/事件片段要求源区间无缺口覆盖；快速导出返回实际关键帧起点（`actual_start_ms`）；
- 录像时间轴与文件连续播放时间轴严格区分：两段录像之间缺口超过 `RANGE_GAP_TOLERANCE_MS`（默认 500 ms）时**不会继续拼接**，播放/导出返回可解释错误并给出缺失区间；事件切片保持等待/重试，不生成错误片段；
- 回放可选择显式开启“允许跳过缺口播放（仅本次回放）”：`POST /api/play` 的 `allow_gaps: true` 会跳过超过容忍值的缺口，只要请求区间仍有可用录像覆盖；仍有覆盖范围才会成功，完全没有覆盖时依旧返回 409。该选项默认 `false`，不影响事件片段或导出；`exact=True` 仍拒绝任何缺口。会话信息中的 `allow_gaps`、`has_gaps`、`missing_intervals` 用于前端展示被跳过的真实时间区间；
- 相邻分片的毫秒级边界抖动（默认 |下一段.start − 上一段.end| ≤ `SEGMENT_BOUNDARY_SNAP_MS`=100 ms）由索引器吸附为连续：下一段起点对齐上一段终点、时长保持不变，避免把编码时间基的几毫秒抖动误判成真实缺口；超过阈值的缺口/重叠保持真实，仍按缺口/重叠规则处理。该吸附只改变数据库索引时间轴，不修改媒体文件；设为 0 可关闭；
- 大于容忍值的重叠会被裁剪/去重；很小的边界重叠可容忍，并由测试覆盖；
- `run_clip()` 在生成前确认源区间完整覆盖，生成后用 FFprobe 校验输出时长/终点；输出不足时抛出可识别的“源不完整/生成失败”，不会把请求的结束时间冒充实际结束时间；
- 返回实际开始/结束时间；快速导出/精确导出的实际起止时间会回写到任务并展示；worker 只有在确认事件片段完整覆盖事件区间时才标记 `ready`；
- FFmpeg 导出/切片有总超时 `CLIP_TIMEOUT_SECONDS`（默认 1800 秒），超时进程会被结束，避免长期阻塞唯一的媒体 Worker；
- HLS 首片等待时间可配置：`HLS_WAIT_SECONDS`（复制模式，默认 45 秒）、`HLS_TRANSCODE_WAIT_SECONDS`（转码模式，默认 180 秒）；低配 NAS 上不会无限等待；
- `PLAYBACK_TRANSCODE` 只作为默认值：`POST /api/play` 省略 `transcode` 时使用该默认值，显式 `true`/`false`（前端复选框）会覆盖默认值，`false` 会真正关闭转码；

对应接口：

```text
GET  /api/health      # 健康快照（见“健康监控”）
GET  /api/status      # 与 /api/health 相同的丰富字段，兼容旧字段
GET  /api/info        # 摄像头、分片、转码默认值、实时预览可用性等基础信息
POST /api/live/start  # 启动/复用实时预览 HLS，返回 playlist_url/session_id
GET  /api/live        # 实时预览状态（available/active/session_id/last_error）
DELETE /api/live      # 停止实时预览
GET  /live/{session_id}/{filename}  # 实时 HLS 播放列表/分片
GET  /api/segments    ?limit=12&offset=0  # 分片列表（items/limit/offset/total）
GET  /api/segments/{id}/thumbnail   # 分片缩略图（按需生成并缓存）
POST /api/play        { "start": "...", "end": "...", "transcode": false, "allow_gaps": false }
GET  /api/play/{id}
DELETE /api/play/{id}
GET  /hls/{session_id}/{filename}
POST /api/exports     { "start": "...", "end": "...", "exact": true, "height": 720 }
GET  /api/exports     ?limit=50&offset=0          # 返回 items/limit/offset/total
GET  /api/exports/{id}
GET  /api/exports/{id}/download
GET  /api/coverage    ?from=...&to=...
POST /api/rescan      # 唤醒索引器并强制一次全量扫描
```

时间支持 ISO-8601（带时区）或 13 位毫秒时间戳。内部统一 UTC。分页参数 `offset` 与响应中的 `total` 用于历史任务较多时翻页；原有默认值（导出 50 条/页、事件 100 条/页）保持兼容。

常见错误语义：

- 请求区间超出录像覆盖或存在超过 `RANGE_GAP_TOLERANCE_MS` 的缺口：`POST /api/play` 与 `POST /api/exports` 返回 **409**，`detail` 包含缺失/不可用区间信息；不会生成错误内容。仅 `POST /api/play` 可用显式 `allow_gaps: true` 跳过缺口，且请求区间必须仍有录像覆盖；`exact=True`、事件片段和导出仍拒绝缺口；
- HLS 会话数达到 `MAX_HLS_SESSIONS`：`POST /api/play` 返回 **429**；
- 媒体处理/生成失败：`POST /api/play` 返回 **500**；`POST /api/exports` 在入队前的范围/媒体校验失败返回 **400**（入队后的失败体现在导出任务的 `status=failed` 与 `error`）；
- 导出任务列表/详情中的 `actual_start_ms`、`actual_end_ms` 是实际输出起止时间；快速导出因关键帧对齐可能与请求时间略有差异，精确导出校验输出覆盖请求区间，覆盖不足时任务失败而不是返回虚假的结束时间；
- 事件片段未就绪时 `GET /api/events/{id}/clip` 返回 **404**；外部缩略图不存在时缩略图接口返回 **404**。

## 事件接入

外部检测设备检测到人后，调用它自己的转述 API（caption API 是外部服务，不在本镜像内），得到文字后把事件 POST 给本服务：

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
  "prompt_version": "v3",
  "person_count": 1,
  "confidence": 0.92,
  "source": "external-yolo",
  "event_types": ["bed_motion"],
  "thumbnail_base64": "<JPEG/PNG/WebP base64，可省略>"
}
```

字段说明：

- `event_id`：外部事件的幂等键，建议必填；重复 POST 同一 `event_id` 会更新已有事件，不会重复插入。并发提交相同 `event_id` 由 SQLite 原子 upsert/事务保护，不再出现唯一约束 500 或重复记录；
- `start` / `end`：检测事件时间，**不是整个录像范围**。事件片段按这两个时间从主码流中截取；
- `caption`：转述 API 返回的文字；`caption_json`：结构化转述结果；`model` / `prompt_version`：模型与提示词版本。**这些字段可独立更新**：只提交 `caption_json` 不会把已有的 `caption`/`model` 清空，单独更新 `model` 或 `prompt_version` 也会保留其他字段；
- 修改 `start` / `end` 会递增事件的 `revision`，并让正在处理旧版本的 Worker 结果失效、按新时间重新生成片段；
- `thumbnail_base64`：可选，建议外部设备从子码流截取缩略图一起上传；不传时 NAS 会在主码流文件可用后自己截取；
- `source` / `person_count` / `confidence` 等字段用于展示和追溯；
- `camera_id`：必须等于本部署的 `CAMERA_ID`；NAS 不会把事件静默映射到其他物理相机，也不会重命名既有录像目录。YOLO 服务的 `event_camera_id`（默认 `camera1`）应与此一致；`stream_id`（默认 `camera2`）只是 `/stream2` 源标签；
- `event_types`：可选，只允许 `bed_motion` / `other_person` 列表；旧发送端不带该字段仍兼容。NAS 会校验、持久化并在事件响应和 `raw_json` 中保留（合并事件可同时包含两类）；
- `caption` / `caption_json` 的写入有来源保护：NAS 记录 `caption_source`（`external` / `manual` / `recaption`）和 `caption_version`。设备重试（包括旧发送端）可更新尚未被人工接管的 caption；人工编辑或重新转述后，后续旧的设备 caption/caption_json 不会覆盖它。完全相同的重试是幂等的（不重复写缩略图/审计）。人工编辑只改 caption，未提供 `caption_json` 时保留旧结构化值；重新转述在服务未返回 `caption_json` 时清空旧结构化值，二者语义有意不同；
- 事件缩略图超过 NAS 2 MiB 存储限制时会被丢弃而不是让整个事件失败（事件仍入库，可由 NAS 后续从录像生成缩略图）。

API Token：

- `.env` 里设置 `API_TOKEN` 后，`POST /api/events` 需要 `Authorization: Bearer ...`；
- `POST /api/events` 不要求浏览器登录会话；未设置 `API_TOKEN` 时该接口不鉴权，请仅在可信局域网使用或始终配置 `API_TOKEN`；
- Web 页面与其它 API 由登录会话保护（见“登录认证、会话与行为审计”）；API Token 只用于事件提交，不会传给 recorder 容器；RTSP 凭据只传给 recorder，不会传给 web 容器。

外部检测设备可直接使用 `scripts/post_event.py` 作为发送示例（支持 `--caption-json`、`--prompt-version`；未提供的字段不会发送，因此可用来做局部更新）：

```bash
python scripts/post_event.py \
  --server http://NAS-IP:8080 \
  --token <API_TOKEN> \
  --event-id demo-1 \
  --start 2026-12-17T10:00:03Z \
  --end 2026-12-17T10:00:06Z \
  --caption "黑衣男子在床边拿起枕头" \
  --caption-json '{"summary": "黑衣男子在床边拿起枕头", "actions": ["拿起枕头"]}' \
  --model mimo-vl --prompt-version v3 \
  --thumbnail event.jpg
```

后续只补充转述结果时，可再次 POST 同一个 `event_id`，只带要更新的字段（`start`/`end` 仍需带上，或保持原值）：

```bash
python scripts/post_event.py --server http://NAS-IP:8080 --event-id demo-1 \
  --start 2026-12-17T10:00:03Z --end 2026-12-17T10:00:06Z \
  --caption-json '{"summary": "黑衣男子在床边拿起枕头", "actions": ["拿起枕头", "转身"]}'
```

### 事件队列、等待与重试

主码流文件可用后，Worker 会：

1. 在事件时间范围内确认源录像完整覆盖；暂缺时把事件保持在 `pending`，记录 `retry_count`、`next_retry_at_ms`、`last_attempt_ms`、`failure_reason`，按指数退避重试（基础 30 秒，最长 1800 秒），不阻塞其他事件；
2. 生成事件片段到临时文件，确认输出完整覆盖事件区间后原子替换为 `events/clips/<event_id>.mp4`；提交前再次检查 `revision`，若事件时间已被修改则丢弃旧结果，由新 revision 重新生成；
3. 生成缩略图（如果外部没有带；优先从已生成片段提取，其次从录像提取）；
4. 只有片段与缩略图都确认完成后才全部置为 `ready`。无法完成时按原因区分：
   - **历史区间已有索引但不覆盖**：连续 `EVENT_MISSING_CONFIRMATIONS`（默认 2）次尝试后标记 `failed`，`failure_reason` 以 `recording_missing` 开头；
   - **事件靠近/超过当前录像前沿**（可能还在写当前分片）：保持 `pending` 等待，超过 `EVENT_MAX_RETRIES`（默认 20）或创建后超过 `EVENT_MAX_WAIT_SECONDS`（默认 7200 秒）后标记 `failed`（`recording_missing_timeout`）；
   - **FFmpeg/媒体处理失败**：退避重试，达到最大重试次数或等待上限后标记 `failed`（`processing_failed`）。

队列不会因为历史缺失录像而饿死新事件：50 条缺少录像的旧事件不会阻塞后续新事件（旧实现只取最早 50 条导致确定性饥饿）；`pending_events` 查询只返回已到重试时间的待处理事件。导出任务与事件处理在同一个媒体 Worker 中交替公平调度，持续提交导出时事件不会长期得不到处理。重试/退避参数见 `EVENT_RETRY_BASE_SECONDS`、`EVENT_RETRY_MAX_SECONDS`、`EVENT_MAX_RETRIES`、`EVENT_MAX_WAIT_SECONDS`、`EVENT_MISSING_CONFIRMATIONS`（通常保持默认即可；`EVENT_MAX_WAIT_SECONDS=0` 表示不按等待时间上限失败）。

事件/缩略图状态通过 `GET /api/events/{event_id}` 或列表接口查看：

- `clip_status`：`pending`（等待录像/重试中）、`ready`（片段可用）、`failed`（永久失败，`clip_error` 与 `failure_reason` 说明原因）、`disabled`（`EVENT_CLIP_ENABLED=false`）；
- `thumbnail_status`：`pending`、`ready`、`failed`；外部已提供缩略图时立即为 `ready`（`thumbnail_source=external`），否则等待生成；
- 其他字段：`revision`、`retry_count`、`next_retry_at_ms`、`last_attempt_ms`、`failure_reason`、`clip_error`、`has_clip`、`has_thumbnail`、`clip_url`、`thumbnail_url`、`clip_start_ms`/`clip_end_ms`（实际片段起止，片段生成后可能因关键帧对齐略有调整）、`event_types`、`caption_source`、`caption_version`。

`GET /api/events` 返回 `{items, limit, offset, total}`（默认 `limit=100`，最大 500；`offset` 翻页；`q` 可按转述文字/外部 ID 搜索）。`GET /api/exports` 返回 `{items, limit, offset, total}`（默认 `limit=50`，最大 200）。

## 事件页面

`/` 页面中的“事件”页签显示：

- 视频缩略图（右下角叠加片段实际起止时间）；
- 转述文字；
- 人物数量、事件日期、合并事件类型（床上活动/其他人进入）、描述来源（人工/重新转述）、片段/缩略图状态；
- “播放片段”；
- “在回放中打开”（把毫秒级 A/B 填回主回放页，不再因 700 ms 精度丢失而无法播放）；
- 事件与导出列表支持分页，可查看超过 200/50 条的历史记录。

事件页和健康状态会自动轮询刷新；页面长时间打开时录像在线/正在录像/磁盘/待处理任务状态也会更新。

## YOLO 监控与事件重新转述

YOLO 检测/标定/可选图片转述由独立的 YOLO 服务（`tools/yolo_monitor`，部署在独立 Debian 主机，使用 **camera2 子码流**）完成。本镜像**不安装 ultralytics/torch**，也不直接连接摄像头或 caption API；NAS Web 只通过内网 HTTP 代理，并把事件 clip 转发给 YOLO 的 `/caption/clip`。YOLO 服务不可达时 YOLO 页显示错误，事件描述仍可手动编辑，重新转述失败会保留旧描述。

**相机 ID 映射**：YOLO 的 `stream_id`（默认 `camera2`）只表示 `/stream2` 源标签；真正 POST 到 NAS 的事件字段是 `camera_id = event_camera_id`（默认 `camera1`）。NAS 保持严格校验 `camera_id == CAMERA_ID`，不做隐式映射、不重命名既有录像目录。YOLO 页显示 YOLO 的 `stream_id`、`event_camera_id` 与本 NAS 的 `CAMERA_ID`，两者不一致时明确警告；请在部署时对齐（YOLO 默认 `event_camera_id=camera1` 即匹配 NAS 默认/现有录像；若确实要把该流记作 `camera2`，需有意把 NAS `CAMERA_ID` 也改为 `camera2`，并接受既有 `camera1` 录像不会自动迁移）。

配置（`.env`；只注入 web/all，不会传给 recorder；`YOLO_SERVICE_TOKEN` 不会进入浏览器、日志或审计详情）：

| 变量 | 默认 | 说明 |
|---|---|---|
| `YOLO_SERVICE_URL` | 空 | 内网 YOLO 服务地址（如 `http://192.168.1.10:8000`）；为空则禁用 |
| `YOLO_SERVICE_TOKEN` | 空 | YOLO 内部 Bearer Token；为空则禁用。仅服务端使用，不要填进文档/镜像 |
| `YOLO_SERVICE_TIMEOUT_SECONDS` | `10` | 状态/标定/自动开关的内部请求超时（1–120 秒） |
| `YOLO_PREVIEW_TIMEOUT_SECONDS` | `5` | 预览请求超时（1–30 秒，可选） |
| `YOLO_CAPTION_TIMEOUT_SECONDS` | `120` | 重新转述请求超时（1–300 秒，可选） |

`YOLO_SERVICE_URL` 与 `YOLO_SERVICE_TOKEN` 必须同时设置；只设置其中一个时按“未配置”处理，YOLO 页显示未配置且不发任何内部请求。`.env.example` 中这两项默认留空，仅以注释给出示例，直接复制示例不会启用 YOLO 或带入可用凭据；若 YOLO 超时变量不是数字，会回退到上述安全默认值而不是阻止 NAS 启动。两份公开 Compose 的 web/all 服务已注入前三个变量；可选超时未显式传递，使用代码默认值（如需修改可自行加入对应服务 environment）。若 YOLO 服务调用 Vision API 生成提案较慢，请把 `YOLO_SERVICE_TIMEOUT_SECONDS` 调到大于其 `vision.timeout`（例如 45）。`truenas-custom-app*.yml` 是私有部署文件，本仓库不自动修改；使用 Custom App 时请在 web 的 environment 中手动加入这三个变量（Token 用部署密钥）。

YOLO 页签（登录后可见）提供：

- **状态**：YOLO 进程/模型/pose 模型/设备/相机连接/最近帧（含 `latest_frame_id`/帧龄）/stream ID/事件摄像头 ID/NAS `CAMERA_ID`/转述模型/NAS 事件上报/自动重标状态，以及脱敏后的最近错误；服务器端参考帧路径不会回显到浏览器。事件摄像头 ID 与 NAS `CAMERA_ID` 不一致时显示明确警告。
- **预览**：camera2 最近帧（含 YOLO 人体框和当前 ROI）由服务端叠加；可切换查看 pending 提案参考帧。pending 预览显式携带 `proposal_id` 请求 YOLO `/preview?variant=pending&proposal_id=...`，使用该提案自己的参考帧而非最新帧；若提案已变化/消失/参考帧失效，YOLO 返回 409，界面会刷新提案列表并提示重新查看。预览响应为 `image/jpeg`，NAS 只接受上游精确 200、`image/jpeg` 且 JPEG 魔数的响应，带 `private, no-store`，**不会缓存为 public**。普通 current 预览不创建帧租约；若服务返回 `X-Yolo-Frame-Stale: 1`，NAS 会转发给界面（陈旧/断流预览不能用于手动标定）。只有“抓取当前帧”调用 `POST /api/yolo/preview/lease`（代理到 YOLO `GET /preview?variant=current&lease_seconds=30`），返回 `X-Yolo-Frame-Id`（当前为 `lease:<epoch>:<seq>` 不透明字符串）、`X-Yolo-Frame-Lease: 1` 与 TTL；陈旧/断流时 lease 返回 409，不创建租约。
- **手动标定**：先点击“抓取当前帧”（或“重新抓取”）调用 `POST /api/yolo/preview/lease`，界面等待该 JPEG 真正 `load`/解码成功（并核对请求与 lease 身份）后才把 lease 标为 active 并允许画框/保存；加载中只显示“正在加载冻结帧”，不能画框。抓取后会暂停 YOLO 预览轮询，然后在这个冻结画面上按住拖动绘制床区（`bed_roi`）、主人物（`person_roi`）和可选的其他人物（`other_person_roi`）。`POST /api/yolo/calibration/manual` 与 YOLO `/calibration/manual` 都**要求字符串 `frame_id`**（缺失/非法为 422；不接受数字、路径、控制字符或空值）；YOLO 的 lease `frame_id` 是带每进程随机 epoch 的字符串，每次抓取唯一；服务重启后旧 epoch/旧租约 ID 会被拒绝，同一源帧重复租用也不复用旧 ID。等待期间采集继续产生的更新帧不会替换已冻结帧；过期/已消费/断流或 `X-Yolo-Frame-Stale` 后 YOLO 返回 409/410，界面提示“重新抓取”，不会静默使用新帧。加载失败、过期、断流、切到 pending/离开页签也会清除 active 并禁止保存。点击“保存并应用”即人工确认并直接成为 current；pending 参考帧视图不能用于手动标定。不提供也不转发 `door_roi`。
- **API 标定与待确认提案**：点击“API 生成建议”只生成 pending 提案；若已有 pending，YOLO 返回 409，需先确认/拒绝。pending 带不可复用 `proposal_id`/`base_version`/`auto_generation`；UI 必须先用 `proposal_id` 加载并渲染该 pending 的参考帧（记录已加载的 proposal ID），确认/拒绝按钮仅在已加载同一 proposal 时可用，并携带该 `proposal_id`；状态轮询出现新 proposal 或参考帧未加载完成时不能确认，提案变化/过期返回 409 并提示重新查看。自动开关或 current 变化后的迟到提案不会自动应用。自动重标定开关开启后，相机位移触发的 API 提案仍然只是 pending，不能自动覆盖 current。
- **轮询节制**：状态每 10 秒、预览每 5 秒，仅在 YOLO 页签处于激活且页面可见时请求；页面隐藏或离开时停止，`pagehide` 时清理定时器与预览对象 URL。预览由 YOLO 服务复用后台最近帧，不会为每个轮询新建 RTSP 连接。

事件页每个事件新增“编辑描述”按钮：可编辑并保存 `caption`（`POST /api/events/{event_id}/caption`），不会调用外部 API，也不改事件时间、片段或缩略图。人工编辑会设置 `caption_source=manual` 并递增 `caption_version`；未提供 `caption_json` 时保留旧结构化值。该版本同时用于阻止设备旧重试覆盖人工描述，并作为重新转述的并发校验。对于 clip 已 `ready` 的事件，同一对话框提供“重新转述”：

- 可选填写片段内起止（秒，转换为 `start_ms`/`end_ms`）；两者都留空表示整个事件 clip，只填一侧时另一侧按片段边界处理（只填结束必须大于 0）。
- NAS 从数据库记录解析 clip、校验文件位于 `EVENT_DIR` 内后，以 multipart（字段名 `file`）转发到 YOLO `/caption/clip`。请求开始时记录事件 `revision`、clip 路径/状态/起止、文件大小/mtime 与 `caption_version`；YOLO 返回后只有这些仍匹配才条件更新。期间事件时间/clip/revision 变化、clip 文件被替换或另一会话编辑描述时返回 409，保留新值并要求重新查看。
- 成功更新 `caption` 并设置 `caption_source=recaption`/递增 `caption_version`；若服务返回 `caption_json` 也一并更新，否则清空旧结构化值，避免与新描述不一致。失败保留旧描述并返回明确错误。因此 `caption_json` 缺省语义是：人工编辑保留、重新转述清空（服务返回时则采用服务值）。
- caption 模型未配置时 YOLO 返回 503，界面显示错误；手动编辑仍可用。YOLO 未配置、服务不可达或 clip 未就绪也分别返回明确错误，不会崩溃或泄露 Token/内部路径。
- 重新转述不修改检测/片段起止时间、`revision` 或缩略图；clip 文件路径只存在于服务端。为限制资源滥用，单个重转述 clip 上限 128 MiB，`caption` 上限 4000 字符、`caption_json` 上限 32 KiB。

代理路由（全部要求登录会话；所有 POST 还需要 `X-Requested-With: XMLHttpRequest`）：

- `GET /api/yolo/status`、`GET /api/yolo/preview`（只读，不写审计；未配置时 status 返回 `configured:false`，内部服务不可达返回 502/503）
- `POST /api/yolo/calibration/api`、`/calibration/manual`（必须带 lease 字符串 `frame_id`）、`/calibration/confirm`、`/calibration/reject`、`/api/yolo/auto-recalibrate`
- `POST /api/yolo/preview/lease`（抓取并冻结手动标定帧；只读预览不会创建租约）
- `POST /api/events/{event_id}/caption`、`POST /api/events/{event_id}/recaption`

所有写操作在 NAS 侧审计：`yolo.calibration.api`、`yolo.calibration.manual`、`yolo.calibration.confirm`、`yolo.calibration.reject`、`yolo.auto_recalibrate`、`event.caption`、`event.recaption`。审计不保存 caption 自由文本、clip 路径、YOLO Token 或服务 URL；失败路径也记录安全原因。YOLO 服务返回的响应在代理时递归去除 `path`/`*_path`、`*base64*` 和凭据类字段，字符串中的已配置 Token/URL 会被脱敏。

> 本阶段只完成 NAS Web 代理、界面与测试；真实 YOLO 模型下载、GPU/CUDA 驱动、Debian 部署与真实摄像头验证属于后续步骤。新增 Web 测试使用 fake YOLO HTTP，不连接真实 YOLO 服务/API/摄像头。

## 健康监控

`GET /api/health` 在 Web 进程存活时返回 HTTP 200 JSON，字段如下（`ok` 只表示 Web 自身的数据库、Media Worker 与 Indexer 状态；recorder 状态单独上报）：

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
  "worker_last_heartbeat_ms": 0
}
```

| 字段 | 含义 |
|---|---|
| `ok` | `database && worker_healthy && indexer_healthy`；**不包含** recorder 状态 |
| `database` | SQLite 可访问 |
| `recorder_online` | 状态文件新鲜（`updated_at_ms` 不超过 `RECORDER_STATUS_MAX_AGE_SECONDS`，默认 15 秒）且 `online=true` |
| `recording` | recorder 在线、`recorder.json` 的 `recording=true`、`last_write_at_ms>0` 且最近写入不超过 `RECORDER_MAX_WRITE_AGE_SECONDS`（默认 30 秒） |
| `last_write_at_ms` | 最近录像文件写入时间（来自 recorder 状态，毫秒，UTC） |
| `last_segment_end_ms` | 已索引录像的最新结束时间（与 `latest_end_ms` 相同） |
| `current_segment_bytes` | 当前/最近分片文件大小（recorder 在线且状态里的文件存在时统计） |
| `disk_free_bytes` / `disk_total_bytes` | `/data` 所在文件系统的剩余/总空间 |
| `pending_events` / `pending_exports` | 待处理事件/导出数量 |
| `indexer_healthy` / `worker_healthy` | 心跳是否在 `INDEXER_HEARTBEAT_STALE_SECONDS`（默认 120 秒）/ `WORKER_HEARTBEAT_STALE_SECONDS`（默认 15 秒）内；Web 启动后线程运行即会上报心跳 |
| `indexer_last_scan_ms` / `worker_last_heartbeat_ms` | 最近索引扫描/Worker 心跳时间 |

`/api/health` 还返回以下附加字段（增量，供页面与排障使用，旧消费者可忽略）：

- recorder 细节：`last_segment_path`、`last_segment_started_at_ms`、`ffmpeg_pid`、`recorder_updated_at_ms`、`recorder_last_error`（健康时为 `""`，仅在 recorder 当前不健康且存在错误时给出可见错误）、`recorder_last_error_history`（最近一次错误，即使已恢复）、`recorder_last_error_at_ms`、`recorder_consecutive_failures`、`recorder_next_retry_at_ms`；
- 时间与索引：`latest_end_ms`（旧字段，等于 `last_segment_end_ms`）、`server_time_ms`、`indexer_last_full_scan_ms`、`indexer_last_error`、`indexer_last_scan_mode`、`indexer_mount_outage`；
- 磁盘与保留清理：`disk_free_percent`、`disk_low`、`disk_watermark_bytes`、`retention_enabled`、`retention_last_run_ms`、`retention_last_error`、`retention_last_deleted_segments`、`retention_last_deleted_events`、`retention_last_deleted_exports`、`retention_watermark_freed_bytes`。

`/api/status` 现在返回与 `/api/health` 相同的丰富字段（并保留旧的 `latest_end_ms`、`indexer_last_scan_ms`、`indexer_last_error`、`server_time_ms` 等字段），可直接替换旧的轮询实现。`/api/info` 在原有字段外新增 `transcode_height`、`range_gap_tolerance_ms`。

**三种角色与健康的关系（重要）**

- 双容器模式下，`web` 容器的 Docker 健康只代表“Web/API、数据库和后台线程正常”，不代表正在录像；recorder 是否在线/正在录像请看 recorder 容器的健康状态，以及 `/api/health` 的 `recorder_online` 与 `recording`。
- 因此可能出现“web healthy、recorder unhealthy”的组合——这正说明录像侧出了问题，应告警；修复后 recorder 会恢复；`/api/health` 的 `recorder_online`/`recording` 会在约 15～30 秒内反映变化。
- 单容器 `APP_ROLE=all` 的 Docker 健康检查**同时要求** `/api/health` 的 `ok=true` 和 recorder 状态文件新鲜且正在录像；任一不满足即 unhealthy。因此摄像头断开（`recording=false`）时 `all` 容器会按设计变为 unhealthy，这正表示录像已停；Docker 重启策略或外部告警应据此介入。
- Docker 健康状态不会自动重启容器（见“Docker 镜像与角色”）；请结合外部监控或日志告警。

排查命令：

```bash
curl -fsS http://NAS-IP:8080/api/health | python -m json.tool
docker compose ps
docker compose logs -f --tail=200 web recorder
# 在容器内手动运行健康检查（与 Docker HEALTHCHECK 相同；退出码 0=健康，1=不健康）
docker compose exec web python /app/scripts/healthcheck.py
docker compose exec recorder python /app/scripts/healthcheck.py
# 在 NAS 的 data 目录查看 recorder 状态（路径按 DATA_HOST_PATH 调整）
# type /mnt/pool/apps/tpl-rtsp-mp4/data/status/recorder.json
```

常见不健康原因：

- `recorder_online=false` / recorder 容器 `unhealthy`：状态文件过期（recorder 进程退出/被强杀）或 RTSP 连接/认证失败；查看 recorder 日志与 `last_error`。
- `recording=false`：FFmpeg 退出/重连中、摄像头卡流（最近 15 秒无文件写入）、磁盘写满或音频/封装错误；查看 `last_error` 与 recorder 日志。
- `ok=false`：`database`、`worker_healthy`、`indexer_healthy` 中某项为 false；查看 `worker_last_heartbeat_ms`、`indexer_last_scan_ms` 与日志。
- `disk_free_bytes` 持续下降：调整保留策略/容量，见“保留策略与磁盘水位”。

**单容器监督（`APP_ROLE=all`）**

entrypoint 不再只启动录像子进程就不管：它会持续监视录像子进程。子进程异常退出时按 `RECORDER_RESTART_DELAY_SECONDS`（默认 2 秒）延迟重启；在 `RECORDER_RESTART_WINDOW_SECONDS`（默认 300 秒）窗口内最多重启 `RECORDER_MAX_RESTARTS`（默认 5 次；设为 0 表示不限制，不建议）。窗口内退出次数超过上限后，supervisor 会通知 Web 优雅退出，主容器以**退出码 1** 结束，由 Docker `restart` 策略（Compose 中为 `restart: unless-stopped`）重启整个容器，而不是出现“Web 正常、录像已停”却无人发现的情况。正常退出的 recorder 也会在状态文件里写 `online=false`。

## 保留策略与磁盘水位

长期运行时原始录像、导出、事件片段/缩略图、临时文件会持续增长；单摄像头 8 Mbps 主码流约 86 GB/天、2.6 TB/月。新版提供可配置的保留策略和磁盘水位清理：

| 变量 | 代码默认 | `.env.example` / Compose 推荐 | 说明 |
|---|---|---|---|
| `RECORD_RETENTION_DAYS` | `0` | `60` | 录像保留天数；`0` 关闭自动删除 |
| `EVENT_RETENTION_DAYS` | `0` | `90` | 事件、片段与缩略图保留天数；`0` 关闭 |
| `EXPORT_RETENTION_DAYS` | `0` | `7` | 导出文件保留天数；`0` 关闭 |
| `MIN_FREE_SPACE_GB` | `0` | `100` | 剩余空间低于该值（GB）时触发清理旧文件；`0` 关闭 |
| `MIN_FREE_SPACE_PERCENT` | `0` | `10` | 剩余空间低于该百分比时触发清理；`0` 关闭 |
| `RETENTION_INTERVAL_SECONDS` | `3600` | `3600` | 保留/水位清理运行间隔（高级） |
| `RETENTION_TEMP_MAX_AGE_SECONDS` | `3600` | `3600` | `cache/` 等残留临时文件的清理阈值（高级） |

行为：

- **代码默认值全部为 0（关闭自动删除）**，避免升级时意外删档；`.env.example` 与 Compose 采用推荐值，复制/使用后会启用清理。请按自己的容量和保留需求调整；升级前请阅读“升级注意”。
- 按时间清理：先删除结束时间早于录像保留期的分片（连同对应 sidecar 与数据库记录），再删除早于事件保留期的非待处理事件（片段、缩略图与数据库记录），最后删除早于导出保留期的已结束导出（非排队/运行中；输出文件与日志）。
- 磁盘水位：目标剩余空间 = `max(MIN_FREE_SPACE_GB, 磁盘总容量 × MIN_FREE_SPACE_PERCENT%)`。剩余空间低于目标时，依次清理最旧的录像分片 → 最旧的已结束导出 → 最旧的非待处理事件，每删一项就重新检查剩余空间，直到达到目标或没有可删文件。**保留天数为 0 只关闭“按时间”清理；只要 `MIN_FREE_SPACE_GB`/`MIN_FREE_SPACE_PERCENT` 仍大于 0，水位触发时仍会清理最旧文件**（两者都设为 0 才完全关闭自动清理）。
- 保护规则：recorder 状态新鲜且在线时，`last_segment_path` 指向的当前分片不删；状态为 `recording`、或结束时间在 `max(SEGMENT_SECONDS, 60 秒)` 内的刚写完分片不删；与任何 `pending` 事件（片段或缩略图仍待处理）所需时间区间重叠的分片不删。正在写入的分片始终跳过。
- 清理失败（文件删不掉、数据库更新失败等）会记录日志与 `retention_last_error`，不会让 Web 或 Worker 崩溃。分片/事件/导出只有在文件删除成功（或文件本就不存在）后才删除对应数据库记录；若某个文件删除失败，会保留数据库记录并在下次清理时重试（本次已删掉的其他文件会被跳过），避免出现“数据库已删、文件还在”的孤儿文件。
- 残留临时文件（导出/事件片段/缩略图目录及 `cache/clips` 下名为 `.tmp-*` 或 `*.tmp` 且超过 `RETENTION_TEMP_MAX_AGE_SECONDS` 的文件）会被清理。
- 当前磁盘/清理状态会出现在 `/api/health` 的附加字段中：`disk_free_bytes`、`disk_total_bytes`、`disk_free_percent`、`disk_low`、`disk_watermark_bytes`、`retention_enabled`、`retention_last_run_ms`、`retention_last_error`、`retention_last_deleted_segments/events/exports`、`retention_watermark_freed_bytes`。
- 保留策略负责“按时间/空间删除”；索引器负责“文件被外部删除后标记 `missing`、恢复后回到 `available`”。两者配合：外部删除（如 TrueNAS 定时任务）不会留下可播放但不存在的幽灵录像。
- **ZFS 快照提醒**：即使应用删除了旧录像，如果 ZFS 快照仍引用这些数据块，可用空间不会立即恢复。建议为录像使用独立 Dataset，并单独配置配额与快照策略/保留周期。
- 真实容量估算（不含音频/其他开销）：2 Mbps ≈ 21.6 GB/天；4 Mbps ≈ 43.2 GB/天；8 Mbps ≈ 86.4 GB/天（约 2.6 TB/月）；12 Mbps ≈ 129.6 GB/天。请根据码率与保留天数规划数据集容量。

## 索引与录像失效

- 录像记录有状态：`available`（可用）、`missing`（文件缺失）、`corrupted`（文件仍在但无法探测）、`recording`（保留给正在写入的分片）。旧数据库会自动迁移补列/补字段，不需要删库；旧记录默认视为可用。
- 文件被外部删除/移走后，索引器不会立刻清空索引，而是先标记 `missing`：连续 `INDEX_MISSING_CONFIRMATIONS`（默认 2）次扫描确认后才失效。文件恢复后会自动回到 `available`。近期录像的确认由增量扫描完成；较旧的录像只参与全量校验，因此可能需要更久（取决于 `INDEX_FULL_SCAN_INTERVAL_SECONDS`，默认 6 小时）。
- 文件仍存在但 FFprobe 连续失败时，已有记录会标记为 `corrupted`，不参与正常播放/导出；文件可读后再恢复到 `available`。
- 挂载异常保护：录像根目录或摄像头目录不可用、遍历出错、或“已有索引却一个文件都没扫描到”时，直接跳过失效处理；此外，若范围内已有至少 10 条索引而单次缺失候选超过 `INDEX_MISSING_MAX_RATIO`（默认 0.9）的比例，也视为挂载异常并跳过本次失效。这样 NAS 数据集临时掉线不会清空索引。
- 索引器扫描策略：每 `INDEX_INTERVAL_SECONDS`（默认 30 秒）扫描近期目录（`INDEX_RECENT_DAYS`，默认 2 天）；全量校验最多每 `INDEX_FULL_SCAN_INTERVAL_SECONDS`（默认 21600 秒 = 6 小时）运行一次，避免长期对 10 万+ 文件每 30 秒全量遍历。可按需 `POST /api/rescan` 唤醒并强制立即执行一次全量扫描。
- 每次扫描后，索引器会对相邻分片做边界吸附（`SEGMENT_BOUNDARY_SNAP_MS`，默认 100 ms）：差值在阈值内的起点对齐到上一段终点并保持时长，避免毫秒级抖动产生假缺口；更大缺口/重叠保持原样。该操作只改数据库索引时间轴，不改媒体文件；`0` 关闭。即使 `INDEX_ON_START=false`，索引器启动时也会对已有数据库执行一次吸附；增量扫描只处理近期范围及其前一个分片。
- 主视频文件大小和修改时间不变时，后续补充的 sidecar JSON 时间信息也会触发重新索引。
- 播放/导出遇到 `missing`/`corrupted` 片段会返回可解释错误或缺失区间，而不是假装成功。

## 环境变量

常用项（代码默认值与 Compose/.env 推荐值不同处在表中注明；完整说明见 `.env.example` 与 `app/config.py`）：

| 变量 | 默认 | 说明 |
|---|---|---|
| `APP_ROLE` | `all` | `web` / `recorder` / `all`；Compose 按服务设置 |
| `IMAGE_REPO` | `ghcr.io/github-inull/tpl-rtsp-mp4` | Compose 使用的镜像仓库（无需传入容器） |
| `IMAGE_TAG` | `latest` | 镜像标签；回滚可设为某个 commit 的完整 SHA |
| `RTSP_URL` | 空 | recorder 必需；仅传给 recorder/all |
| `LIVE_RTSP_URL` | 空（回退到 `RTSP_URL`） | web 实时预览源；Compose 只传给 web/all，建议使用摄像头子码流 |
| `CAMERA_ID` | `camera1` | 摄像头/事件 ID；需与 YOLO 的 `event_camera_id` 一致（不自动映射或重命名目录） |
| `CAMERA_NAME` | `室内监控` | 网页显示名 |
| `DATA_DIR` | `/data` | 容器内数据目录 |
| `DATA_HOST_PATH` | `./data` | Compose 中 NAS 主机目录 |
| `WEB_PORT` | `8080` | 主机暴露端口（容器内固定 8080） |
| `API_TOKEN` | 空 | `POST /api/events` 的 Bearer Token；仅传给 web/all |
| `YOLO_SERVICE_URL` | 空 | 可选内网 YOLO 服务地址；与 Token 同时为空/只设置一个时禁用 YOLO 功能；仅 web/all |
| `YOLO_SERVICE_TOKEN` | 空 | 可选 YOLO 内部 Bearer Token；仅服务端使用，不返回浏览器/不写日志；仅 web/all |
| `YOLO_SERVICE_TIMEOUT_SECONDS` | `10` | YOLO 状态/标定/自动开关请求超时（1–120 秒）；仅 web/all |
| `YOLO_PREVIEW_TIMEOUT_SECONDS` | `5` | YOLO 预览请求超时（1–30 秒，可选） |
| `YOLO_CAPTION_TIMEOUT_SECONDS` | `120` | 重新转述请求超时（1–300 秒，可选） |
| `AUTH_SESSION_TTL_SECONDS` | `604800` | 登录会话有效期（秒，300–2592000，默认 7 天）；仅 web/all |
| `AUTH_COOKIE_SECURE` | `false` | 会话 cookie 的 `Secure` 属性；HTTPS 反向代理后应设为 `true`；仅 web/all |
| `AUTH_MAX_FAILED_ATTEMPTS` | `10` | 同一客户端 IP + 用户名在锁定窗口内允许的最大失败次数（1–100） |
| `AUTH_LOCKOUT_SECONDS` | `900` | 登录失败锁定窗口（秒，0–86400；`0` 关闭锁定） |
| `AUDIT_LOG_RETENTION_DAYS` | `0` | 行为审计日志保留天数；`0` 不自动删除（`>0` 时由保留任务清理） |
| `SEGMENT_SECONDS` | `300` | 录像分片秒数（旧版 3600） |
| `SEGMENT_AT_CLOCKTIME` | `false` | 按整点/整分切分 |
| `RTSP_TIMEOUT_US` | `15000000` | RTSP socket 超时（微秒） |
| `RECORD_AUDIO_MODE` | `auto` | `auto`/`copy`/`aac`/`none` |
| `RECORD_AUDIO_BITRATE` | `64k` | 音频转 AAC 时的码率 |
| `RECORD_FMP4` | `false` | 可选 fMP4（实验性，见“录像”） |
| `RECORD_STALL_TIMEOUT_SECONDS` | `60` | 无文件写入的卡流判定 |
| `INDEX_INTERVAL_SECONDS` | `30` | 索引扫描间隔 |
| `INDEX_STABLE_SECONDS` | `15` | 文件稳定后才索引的等待 |
| `INDEX_ON_START` | `true` | 启动时扫描 |
| `INDEX_RECENT_DAYS` | `2` | 增量扫描的近期天数（高级） |
| `INDEX_FULL_SCAN_INTERVAL_SECONDS` | `21600` | 全量校验周期（高级） |
| `INDEX_MISSING_CONFIRMATIONS` | `2` | 标记 missing 前需连续确认的扫描次数（高级） |
| `INDEX_MISSING_MAX_RATIO` | `0.9` | 范围内 ≥10 条索引且缺失候选超过该比例时视为挂载异常，跳过失效（高级） |
| `SEGMENT_BOUNDARY_SNAP_MS` | `100` | 相邻分片边界差值 ≤ 该值时吸附为连续；`0` 关闭（仅改索引时间轴，高级） |
| `INDEX_MISSING_MAX_RATIO` | `0.9` | 单次扫描缺失比例超过该值视为挂载异常，跳过失效（高级） |
| `PLAYBACK_TRANSCODE` | `false` | 播放默认是否转码（可被请求显式覆盖） |
| `TRANSCODE_HEIGHT` | `720` | 转码高度 |
| `HLS_SEGMENT_SECONDS` | `4` | HLS 分片秒数（转码时同时作为 GOP 目标） |
| `HLS_SESSION_TTL_SECONDS` | `1800` | HLS 会话有效期 |
| `MAX_HLS_SESSIONS` | `2` | 最大同时录像回放 HLS 会话数 |
| `LIVE_TRANSCODE` | `true` | 实时预览是否转 H.264（`false` 时源码流复制，浏览器需支持） |
| `LIVE_HLS_SEGMENT_SECONDS` | `2` | 实时预览 HLS 分片秒数 |
| `LIVE_HLS_LIST_SIZE` | `6` | 实时预览保留的最近分片数（约 12 秒窗口） |
| `LIVE_IDLE_SECONDS` | `60` | 无浏览器访问后自动停止实时 FFmpeg 的秒数 |
| `LIVE_START_TIMEOUT_SECONDS` | `25` | 实时预览等待首个可播放分片的超时 |
| `MAX_PLAY_SECONDS` | `14400` | 单次播放最大时长 |
| `MAX_EXPORT_SECONDS` | `14400` | 单次导出最大时长 |
| `HLS_WAIT_SECONDS` | `45` | 复制模式等待首片超时 |
| `HLS_TRANSCODE_WAIT_SECONDS` | `180` | 转码模式等待首片超时 |
| `EVENT_CLIP_ENABLED` | `true` | 是否自动生成事件片段 |
| `EVENT_CLIP_TRANSCODE` | `true` | 事件片段是否转 H.264 |
| `EVENT_CLIP_HEIGHT` | `720` | 事件片段高度 |
| `RANGE_GAP_TOLERANCE_MS` | `500` | 缺口容忍（毫秒；旧版 3000） |
| `CLIP_TIMEOUT_SECONDS` | `1800` | 单次导出/切片 FFmpeg 总超时 |
| `EVENT_RETRY_BASE_SECONDS` | `30` | 事件重试基础退避（高级） |
| `EVENT_RETRY_MAX_SECONDS` | `1800` | 事件重试最大退避（高级） |
| `EVENT_MAX_RETRIES` | `20` | 事件最大重试次数（高级） |
| `EVENT_MAX_WAIT_SECONDS` | `7200` | 事件等待录像的最长时间（高级） |
| `EVENT_MISSING_CONFIRMATIONS` | `2` | 判定永久缺失前的确认次数（高级） |
| `RECORD_RETENTION_DAYS` | `0`（代码）/ `60`（Compose/.env） | 录像保留天数，`0` 关闭 |
| `EVENT_RETENTION_DAYS` | `0`（代码）/ `90`（Compose/.env） | 事件/片段/缩略图保留天数 |
| `EXPORT_RETENTION_DAYS` | `0`（代码）/ `7`（Compose/.env） | 导出保留天数 |
| `MIN_FREE_SPACE_GB` | `0`（代码）/ `100`（Compose/.env） | 磁盘水位（GB） |
| `MIN_FREE_SPACE_PERCENT` | `0`（代码）/ `10`（Compose/.env） | 磁盘水位（百分比） |
| `RETENTION_INTERVAL_SECONDS` | `3600` | 清理间隔（高级） |
| `RETENTION_TEMP_MAX_AGE_SECONDS` | `3600` | 残留临时文件阈值（高级） |
| `RECORDER_STATUS_MAX_AGE_SECONDS` | `15` | recorder 状态心跳过期阈值（健康接口与健康检查共用） |
| `RECORDER_MAX_WRITE_AGE_SECONDS` | `30` | 最近录像写入过期阈值（健康接口与健康检查共用） |
| `WORKER_HEARTBEAT_STALE_SECONDS` | `15` | Worker 心跳过期阈值（高级） |
| `INDEXER_HEARTBEAT_STALE_SECONDS` | `120` | Indexer 心跳过期阈值（高级） |
| `RECORDER_RESTART_DELAY_SECONDS` | `2` | 单容器录像子进程重启延迟（仅 all 模式） |
| `RECORDER_MAX_RESTARTS` | `5` | 单容器窗口内最大重启次数（仅 all 模式） |
| `RECORDER_RESTART_WINDOW_SECONDS` | `300` | 单容器重启计数窗口（仅 all 模式） |
| `LOG_LEVEL` | `INFO` | 日志级别 |

其他已有变量（`RECORD_DIR`、`HLS_DIR`、`EXPORT_DIR`、`EVENT_DIR`、`CACHE_DIR`、`DB_PATH`、`WEB_HOST`、`FFMPEG_BIN`、`FFPROBE_BIN`、`TRANSCODE_PRESET`、`TRANSCODE_CRF`、`EXPORT_PRESET`、`EXPORT_CRF`、`EVENT_CLIP_PRESET`、`EVENT_CLIP_CRF` 等）见 `app/config.py`；Compose 未显式传递这些变量，使用代码默认值，如需修改请在对应服务的 `environment` 中自行添加。

两份 Compose 的环境变量需保持一致（`docker-compose.all.yml` = web + recorder 的并集 + 单容器监督项）；修改后请对照检查，避免双容器与单容器行为不一致。

## 资源与部署建议

- 4K HEVC 主码流录像使用 `-c:v copy`，CPU/内存压力低；默认 300 秒分片，不要把 `SEGMENT_SECONDS` 调小到极端值来替代转码；
- **实时预览建议使用子码流**：`.env` 中 `LIVE_RTSP_URL` 指向 `stream2`，`LIVE_TRANSCODE=true`；640×360 HEVC → H.264 在 J3455 上压力远小于 4K 主码流转码。不要把 `LIVE_RTSP_URL` 指向 4K 主码流并在低配 NAS 上开启实时转码；
- 实时预览是一个额外的摄像头连接；如果摄像头连接数有限，请把 `LIVE_IDLE_SECONDS` 调小或避免多页面同时打开；
- 音频 `auto` 只转音频（G.711 → AAC 64k），CPU 开销远低于视频转码；`copy` 可用于已确认兼容的场景；
- 浏览器播放 HEVC 的兼容性取决于客户端；NAS 转码 H.264 是 CPU 密集操作；`PLAYBACK_TRANSCODE=false` 为默认，按需勾选转码；
- 事件片段转码、A/B 精确导出和 HLS 转码都会争用 CPU。本服务只有一个媒体任务 Worker，一次只处理一个导出/事件片段，并对导出与事件公平调度；
- J3455 这类低配 NAS 上建议：保持 5 分钟分片、关闭默认转码、按需转码；如转码等待过长，可调低 `HLS_TRANSCODE_WAIT_SECONDS` 或使用更低的 `TRANSCODE_HEIGHT`；
- 审计报告给出的低配试运行参考（均为可选项，按需写入 `.env`）：`INDEX_STABLE_SECONDS=10`、`HLS_SESSION_TTL_SECONDS=600`、`MAX_HLS_SESSIONS=1`、`MAX_PLAY_SECONDS=7200`、`MAX_EXPORT_SECONDS=7200`、`INDEX_INTERVAL_SECONDS=30`；
- 未实现 Intel Quick Sync/VAAPI 等硬件转码；4K HEVC → H.264 720p 的软件转码可能成为性能瓶颈；
- 容器内 root 用户用于兼容 TrueNAS 挂载目录权限；若需非 root 运行，请调整数据集权限后自行覆盖镜像用户；
- 建议为录像使用独立 ZFS Dataset，配置配额与快照策略，并将保留策略与快照保留周期对齐；
- 正式上线前建议完成至少一次 24 小时连续录像、断流恢复、强制断电/重启、事件积压和磁盘水位测试。

## 登录认证、会话与行为审计

- 除登录页、静态资源、`GET /api/health` 和带 `API_TOKEN` 的 `POST /api/events` 外，所有 Web 页面与 API 都要求有效会话；未登录访问页面会 302 到 `/login`，访问 API 返回 401。`/docs`、`/openapi.json`、`/redoc`、`/hls/*`、`/live/*` 同样受保护。
- 所有需要会话的响应（页面、API、媒体 200/206、缩略图、HLS/直播分片、事件片段、导出下载、重定向和错误）统一带 `Cache-Control: private, no-store`（并带 `Pragma: no-cache`、`Expires: 0`）；`/api/auth/status`、`/api/health`、`/login`、登录/设置/登出响应也禁止缓存；公开静态 CSS/JS/HLS 资源返回 `Cache-Control: no-cache`（保留 ETag/Last-Modified 让浏览器重新验证，避免部署后继续使用旧 `app.js`/`style.css`）。主 SPA 模板位于 `app/templates/index.html`，不在公开 `static/` 目录，匿名访问 `/static/index.html` 不会得到模板。
- 首次部署且 `users` 表为空时，打开 `/login` 会要求创建第一个用户（`POST /api/setup`）；之后由任意已登录用户创建/删除用户或重置密码。所有登录用户权限相同：都能使用全部功能、管理用户、查看行为日志，暂不做角色/权限区分。首次 setup 的用户创建、首会话插入和 last_login 更新在同一个 SQLite 写事务内完成，失败会整体回滚，并发 setup 只可能成功一个。用户名 `anonymous`、`api-token`（大小写不敏感）保留给审计标识，不能用于创建账号；若数据库中已存在同名账号，其登录和已有会话会被拒绝。
- 浏览器只保存会话令牌（`tpl_session` cookie）：`HttpOnly`、`SameSite=Lax`、`Path=/`、`Max-Age=AUTH_SESSION_TTL_SECONDS`；`AUTH_COOKIE_SECURE=true` 时额外带 `Secure`。数据库 `auth_sessions` 只存令牌的 SHA-256 哈希。退出登录、会话过期、修改/重置密码、删除用户后，相应会话立即失效；修改自己的密码只保留当前会话。密码修改与“撤销其他会话”在同一 SQLite 写事务内提交；登录在插入会话前会再次确认刚验证的密码哈希未变化；重置他人密码、删除用户同样在事务内撤销会话。`POST /api/users/{id}/password` 拒绝当前用户（请用 `/api/me/password` 并校验当前密码）。
- 密码只存 PBKDF2-HMAC-SHA256 哈希（随机盐、210000 次迭代、常量时间比较），登录/用户 API 不返回哈希；登录失败按“客户端 IP + 用户名”做内存限流（`AUTH_MAX_FAILED_ATTEMPTS`/`AUTH_LOCKOUT_SECONDS`），超限返回 429。每次登录先原子预占尝试额度，避免并发请求绕过预检查；被阻止（429）的审计按 60 秒时间桶聚合（首条立即写入、计数在桶滚动/进程退出时更新），不会每个 429 都写库。未知用户与错误密码返回同一 401 文案，未知用户也会执行一次等成本校验，避免明显的用户枚举。
- 修改状态的请求（`POST`/`PUT`/`PATCH`/`DELETE`）除 `POST /api/events` 外都必须携带 `X-Requested-With: XMLHttpRequest`，否则返回 403；登录、首次设置、退出也适用。前端脚本已自带该头；直接调用 API 时请加上，应用不开放 CORS。
- 行为审计写入 SQLite `audit_logs`：`auth.setup`、`auth.login.success`、`auth.login.failure`、`auth.login.blocked`、`auth.logout`、`user.create`、`user.delete`、`user.password.change`、`user.password.reset`、`rescan`、`play.start`、`play.stop`、`live.start`、`live.stop`、`export.create`、`export.download`、`event.ingest`、`event.list`、`event.view`、`event.clip`、`event.caption`、`event.recaption`、`yolo.calibration.api`、`yolo.calibration.manual`、`yolo.calibration.confirm`、`yolo.calibration.reject`、`yolo.auto_recalibrate`、`segment.list`。其中 `event.list` / `segment.list` 只在列表请求带查询参数 `audit=1`（用户主动打开或刷新列表）时记录；前端每 15 秒的 quiet 轮询不带该参数，不产生日志。完全相同的 `event.ingest` 重试不产生新的缩略图文件或审计行；同一 `(camera_id, external_id)` 的并发请求在 NAS 进程内按事件键串行化（覆盖缩略图保存、DB upsert 与审计的整个副作用路径），因此并发重放也只写一次缩略图和一条业务审计；真正不同的内容仍按旧 sender 语义更新并审计。不会记录 `/api/health`、`/api/info`、`/api/status`、`/api/yolo/status`、`/api/yolo/preview`、`/api/live` 状态轮询、`/api/exports` 列表轮询、不带 `audit=1` 的 `/api/events` / `/api/segments` 列表轮询、缩略图、HLS/直播分片、`/api/audit-logs` 查看、`/api/users` 列表、`/api/me`、静态资源和文档请求；不记录密码、Token、Cookie、RTSP URL、完整 caption、YOLO Token/服务 URL、clip 路径、原始 User-Agent（只存哈希）或 `event.ingest` 的外部自由文本 `source`/`external_id`（只保留内部事件 ID、camera_id、created/revision）。登录失败的 target 只保留合法且非保留的用户名，否则记 `invalid`；读取类审计的 detail 记录实际 HTTP 状态码。
- 审计边界：成功的高价值业务动作记录；安全相关拒绝（重复用户名、删除自己/最后用户、本人重置、错误当前密码、设备 Bearer 失败）记录 `success=false` 及固定原因类别；未纳入审计动作表的普通业务/校验异常（媒体缺失、区间错误等）不逐条记录。已纳入读取动作表的事件查看/clip/导出下载等即使失败也记录，并在 detail 中带实际状态码和 `success`。审计写入是 best-effort：使用约 1 秒的短数据库 busy timeout，失败只写 Python 日志并累计到 `/api/health` 的 `audit_write_failures`，不影响业务响应。
- `GET /api/audit-logs` 支持 `limit`（默认 50、最大 200）、`offset`、`action`、`actor`、`since`、`until` 筛选；所有登录用户可查看“行为日志”页。日志查看本身不写日志。`AUDIT_LOG_RETENTION_DAYS > 0` 时由保留任务按天清理；过期会话也会在保留任务中清理。
- 登录失败限流计数保存在 Web 进程内存中（重启清零，当前只支持单个 Web 容器，不跨实例共享）。应用按直接连接的客户端地址计数；如果部署在反向代理后，代理需要自行做额外限流/访问控制，否则所有客户端可能共用一个 IP。
- 没有自助找回密码/邮件重置功能：多用户时可由其他已登录用户重置；只有一个用户且忘记密码时，需要运维在数据库层面处理（见“限制与已知未验证项”）。审计日志存于 SQLite，未做防篡改或异地备份。

## 安全与访问控制

- 所有 Web 页面/API 默认要求登录；登录/会话机制见上一节。**所有已登录用户权限相同**，都可管理用户、重置他人密码、查看行为日志；请只给可信人员账号，暂不支持角色/权限细分。
- 需要会话/认证交互的响应带 `Cache-Control: private, no-store`；请在反向代理/CDN 层不要覆盖或共享缓存这些响应（公开静态 CSS/JS/HLS 资源默认 `Cache-Control: no-cache`，由浏览器重新验证）。不要把 `8080` 直接暴露到公网；如需远程访问，请在前方增加 HTTPS 反向代理、统一身份认证/访问控制和额外的登录限流，并在 `.env` 设置 `AUTH_COOKIE_SECURE=true`。`AUTH_COOKIE_SECURE` 为 `false` 时，会话 cookie 可能经明文 HTTP 传输。
- 首次 `setup`（`users` 表为空时）无需登录即可创建第一个用户；请在部署完成后尽快打开页面完成初始化，或在初始化前用防火墙/反向代理限制访问来源。
- `API_TOKEN` 仅用于 `POST /api/events`，不用于 Web 登录；未设置时该事件接口不鉴权。`/api/info` 只报告是否已配置 Token，不返回 Token 本身。`API_TOKEN`、会话 Cookie 和 RTSP 密码不应写入 URL、日志或文档。
- `YOLO_SERVICE_TOKEN` 仅用于 NAS 服务端到内网 YOLO 服务的代理请求；浏览器只携带 NAS 会话，永远拿不到该 Token。YOLO 页面与代理路由仍要求 NAS 登录会话，写操作还需要 CSRF 标记；YOLO 服务 URL 若带 userinfo 会被忽略，代理错误和审计只使用脱敏文本。预览/提交的个人图像不进入仓库，也不写入日志。
- 密码使用 PBKDF2-HMAC-SHA256（随机盐、210000 次迭代）；会话令牌在数据库中只保存 SHA-256 哈希。不要把数据库文件或 `.env` 交给不可信的人。
- RTSP 密码、API Token 不写入代码、文档或日志；recorder 日志与 `last_error` 会脱敏 RTSP URL；健康检查脚本不输出 `last_error` 或 RTSP URL。行为日志不记录密码、Token、Cookie、RTSP URL、完整 caption 或会话令牌。
- `.env` 已被 `.gitignore` 忽略；不要提交真实 `.env`。`.env.example` 中只有占位符，请勿填入真实凭据。认证/账号等接口的 FastAPI 校验错误只返回 `loc`/`msg`/`type`，不回显提交的 `input`；`AUDIT_LOG_RETENTION_DAYS` 等浮点配置遇到 NaN/Inf 会回退到安全默认值。
- 行为审计查看需要登录，但暂不做角色限制；日志保存在 SQLite 中，拥有文件写权限的人可修改。生产环境请通过文件权限/备份/外部日志收集保护数据目录。

## 限制与已知未验证项

限制：

- 当前版本只支持一个摄像头；
- 实时预览和录像各占一个摄像头 RTSP 连接；`LIVE_RTSP_URL` 未配置时首页显示“实时预览未配置”，A/B 回放仍可用；
- 实时预览依赖浏览器 HLS 与 H.264 转码；`LIVE_TRANSCODE=false` 时浏览器需要能解码源码流（例如 HEVC）；
- 分片缩略图是首次访问时按需用 FFmpeg 抽帧生成的，4K 分片可能需要短暂等待；生成结果缓存后返回；
- 本镜像不包含 ultralytics/torch、VLM 模型或直接 caption API 调用；YOLO 检测/标定/转述依赖独立的 YOLO 服务。该服务未配置或不可达时 YOLO 页显示错误；事件仍可手动编辑描述，重新转述失败保留旧描述；
- 登录用户没有角色/权限区分：任意已登录用户都可以管理用户、重置密码、查看行为日志；不适合需要按人员隔离审计日志或操作权限的场景；
- 登录失败限流是单 Web 进程内存计数，进程重启后清零，也不跨容器/实例共享；按直接客户端 IP + 用户名计数，反向代理后可能所有用户共用代理 IP；
- 首次 setup 在 `users` 为空时公开，请部署后立即创建第一个用户；没有邮件/自助找回密码功能，只有单个用户且忘记密码时需要运维在数据库层面处理；
- 审计日志只保存在本地 SQLite，没有防篡改、异地备份或外部转发；日志查看本身不记录；
- 登录会话存放在 `auth_sessions` 表（SQLite），不是无状态 JWT；多 Web 实例部署需要共享同一数据库时方可共享会话，但目前 Compose 只运行一个 web 服务；
- 默认使用 HLS，不使用 MPD/DASH；
- 没有硬件转码（仅 libx264 软件编码）；
- 原码流（copy）HLS 在带 HEVC B 帧的流上可能因重排序延迟产生时间偏移；当前 TP-Link 主码流为 HEVC Main、`has_b_frames=0`、PTS==DTS，不触发。更换为带 B 帧的码流且时间对齐敏感时请使用转码模式（转码播放/精确导出）并重新验证；
- 不保证 4K HEVC 在所有浏览器可播放，必要时使用转码模式或外部播放器；
- 事件片段依赖主码流文件已写入完成并已建立索引；300 秒分片下最大等待约 5 分钟加索引间隔；
- Docker `unhealthy` 不会自动重启容器，需要外部告警/监控；
- 异常强杀后的孤儿 FFmpeg 清理依赖能证明进程归属：`/proc` 不可用、cmdline 被隐藏、`CAMERA_ID`/输出路径模式变化，或 FFmpeg 由非 ffmpeg 包装器启动时不会杀进程，只记录残留风险（孤儿 FFmpeg 可能继续写文件；容器整体停止会结束它）；
- 保留策略无法替代 ZFS 配额/快照管理；ZFS 快照仍引用旧数据时空间不会立即释放；
- fMP4 为可选实验项，未验证前保持 `false`。

**未验证项（正式上线前必须验收）**

本次审计修复环境（以及审计报告环境）**没有可用的 Docker Engine**，因此以下项目没有实际执行，仅做了静态/逻辑验证：

- 真实 Docker `compose up`、双容器/单容器实际运行；镜像已由 GitHub Actions 成功构建并推送 GHCR（本机仍无 Docker Engine）；
- 容器内 `HEALTHCHECK` 的真实执行与状态切换（web/recorder/all 三种角色、unhealthy→healthy 恢复、`/proc` 中 FFmpeg PID 检查）；
- 容器重启/停止/信号处理、单容器录像子进程监督与重启上限、双容器升级时录像不中断；
- 孤儿 FFmpeg 清理在真实 Linux/Docker 容器内的 `/proc/<pid>` 归属判定与终止路径（recorder 在 Windows 上做过杀进程/重启路径测试；容器内未验证）；
- TrueNAS SCALE Custom App YAML 的实际导入、是否支持多 service、应用更新/重新部署是否拉取新的 GHCR 镜像、TrueNAS Cron 任务；本机仅对 YAML 结构和字段做了静态校验；
- TrueNAS Dataset 挂载权限、root/非 root 运行、ZFS 配额/快照对空间回收的影响；
- 真实 TP-Link 摄像头（4K HEVC 主码流）与真实 G.711 A-law/μ-law 音频；HLS/导出定位与事件切片在真实 HEVC 上的正确性；
- 实时预览在 Docker/TrueNAS/长时间断流下的自动重连、空闲停止、多客户端并发和摄像头连接数上限；本机已用真实 TP-Link 子码流验证 HLS 生成；
- 分片缩略图在 4K HEVC/JPEG 色彩范围、并发请求和大量分片下的耗时与失败回退；本机仅验证了 API/缓存与真实子码流 HLS，未做 4K 批量缩略图压测；
- 带 B 帧的 HEVC 码流：当前 TP-Link 主码流实测为 HEVC Main、`has_b_frames=0`、PTS==DTS，不触发原码流 HLS 的重排延迟；若更换带 B 帧的码流，copy HLS 的时间对齐需重新验证，时间敏感场景请用转码；
- 浏览器 HEVC 解码与转码播放体验、J3455 上的转码耗时；
- 镜像内 Debian Bookworm 的 FFmpeg 5.1 系列与本地测试所用 FFmpeg 版本的行为差异（concat duration/seek、HEVC、G.711 转 AAC、缩略图回退等）；本地验证不能完全代替镜像内验证；
- 24 小时以上连续录像、强制断电/容器强杀后的文件可读性、288 文件/天长期运行下的增量索引与保留清理效果；
- fMP4 模式（`RECORD_FMP4=true`）未验证，默认关闭；
- 磁盘写满、ZFS 快照占用、挂载临时失效时的保留/索引保护行为；
- 真实 YOLO 服务/模型/GPU(CUDA) 与 camera2 子码流集成、真实标定 API 建议/相机位移自动提案、真实 caption API 与 GPU 推理性能；Web 侧只用 fake YOLO HTTP 测试覆盖代理、审计、错误降级与重新转述流程，未连接真实 YOLO/API/摄像头。

已在本机完成的验证（无 Docker）：

- 两份 Compose YAML 用 PyYAML 解析通过；环境变量键集合、默认值、健康检查配置、镜像/平台/卷/端口等用脚本逐项核对；
- `scripts/healthcheck.py` 用模拟状态文件与本地 HTTP 服务做了 33 项自检（缺失/过期/离线/未录像/无写入/FFmpeg PID 死亡/HTTP 非 200/ok=false/worker/indexer 异常/角色组合等），全部通过；
- Python 语法检查（`py_compile`）与 shell 脚本语法检查；
- 无凭据扫描：`.env.example`、README、Compose、Dockerfile、`scripts/healthcheck.py` 中无真实凭据或 Token；
- `tests/` 下由 QA 补充的自动化回归测试（不依赖 Docker；Docker 相关项按测试内说明跳过或静态校验）。

> 审计报告的验证范围说明同样适用：FFmpeg 版本差异（本机验证所用版本 vs 镜像内 Debian Bookworm 的 FFmpeg 5.1 系列）、真实摄像头、真实 TrueNAS、4K HEVC 与长时间稳定性仍需在部署环境验收。

## 本地开发测试

本仓库不附带录像样本。测试时把实际录像按上述目录结构和命名规则放到 `RECORD_DIR`，或自行用 FFmpeg 生成短测试片段。

```bash
python -m venv .venv
. .venv/bin/activate       # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m uvicorn app.web:app --host 0.0.0.0 --port 8080
```

启动后访问 `/docs` 查看所有 API；事件接口可以从 `scripts/post_event.py` 发起一次测试请求。

自动化回归测试（新增）：

```bash
pip install -r requirements-dev.txt
# 按仓库约定排除私有 TrueNAS YAML 的静态断言；其余全量测试应全部通过
python -m pytest --deselect tests/test_deploy_static.py::test_truenas_custom_app_yamls_are_self_contained
```

测试覆盖录像音频模式、状态文件、concat 时长/缺口/重叠/导出校验、事件幂等/修订/队列公平性、索引失效与恢复、健康接口、分页、保留策略等；本机没有 Docker 时，Docker/Compose 相关项只做 YAML/脚本静态验证并在测试输出中标注跳过，不声称已运行容器。

YOLO Web 集成测试位于 `tests/test_yolo_web*.py`：使用 fake YOLO HTTP 服务覆盖状态/预览/lease 帧冻结（load 成功前不可画框、慢解码/过期/断流清除 active）/手动与 API 标定（包括 `proposal_id`、pending 参考帧与 leased `frame_id` 绑定）/确认/拒绝/自动开关、未登录/CSRF/审计、YOLO 不可达、事件类型持久化、旧发送端重试不覆盖人工描述与缩略图幂等、同事件并发重放只写一次缩略图/审计、事件描述编辑与重新转述 CAS（clip 未就绪/已就绪、caption API 缺失、YOLO 失败、成功、事件变化/另一会话编辑冲突）；另有真实 NAS ASGI→真实 YOLO ASGI（fake 采集帧）的 lease/断流端到端回归；不连接真实 YOLO 服务/API/摄像头。

测试需要 PATH 中有 FFmpeg/FFprobe；HEVC 相关用例还要求 FFmpeg 带 libx265，否则自动跳过。默认不依赖真实摄像头、网络或 Docker。真实 RTSP 录制、硬杀恢复与孤儿清理用例默认跳过；把 `RTSP_TEST_DIR` 指向包含 `mediamtx` 可执行文件及 `alaw.mkv`/`mulaw.mkv`/`aac.mkv`/`noaudio.mkv` 样本的目录后可启用（测试只在本机回环地址起临时 RTSP 源，不访问真实摄像头）。Windows 下 tasklist/taskkill 相关用例只在 Windows 运行；Linux `/proc` 归属判定与 SIGTERM 行为仍需在目标容器/主机验证。

单独检查健康检查脚本（容器外调试）：

```bash
# recorder 角色：读取 DATA_DIR/status/recorder.json
APP_ROLE=recorder DATA_DIR=./data python scripts/healthcheck.py
# web 角色：访问本机 WEB_PORT 的 /api/health
APP_ROLE=web WEB_PORT=8080 python scripts/healthcheck.py
# 单容器角色：两者都检查
APP_ROLE=all DATA_DIR=./data WEB_PORT=8080 python scripts/healthcheck.py
```

脚本支持用 `--role`、`--data-dir`、`--port` 覆盖环境变量；在 Windows/开发机上没有 `/proc`，FFmpeg PID 存活检查会自动跳过，容器内（Linux）会实际检查 `/proc/<ffmpeg_pid>`。脚本还识别 `HEALTHCHECK_HOST`（默认 `127.0.0.1`）与 `HEALTH_HTTP_TIMEOUT_SECONDS`（默认 4 秒）；Compose 未显式传递，使用默认值即可（若修改了容器内 Web 监听地址，可在对应服务的 `environment` 中设置 `HEALTHCHECK_HOST`；Docker 健康检查的 `timeout` 需大于该 HTTP 超时）。
