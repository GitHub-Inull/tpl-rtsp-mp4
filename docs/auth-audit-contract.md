# 登录认证与行为审计日志协作契约

本文件是本次功能实现的共同约束。所有参与者在开始前必须先读本文件和仓库当前代码。

## 0. 范围

**要做：**

- Web 登录入口 `/login`；首次运行（`users` 表为空）在登录页创建第一个用户。
- 多用户登录，**暂不做角色/权限区分**：所有已登录用户都能使用全部功能、管理用户、查看审计日志。
- 服务端会话（HttpOnly cookie）、登录/登出/登录失败、密码修改/重置。
- 登录日志与行为审计日志，持久化到 SQLite，并提供查看页与分页/筛选 API。
- 保护 Web 页面与 API（详见 4.1）。

**不做：**

- “自定义配置”功能（用户已明确答复忽略；不要改 `CAMERA_NAME` 的 env 处理，也不要新增配置编辑页）。
- 不引入新的运行时 Python 依赖（只使用标准库 + 现有依赖）。
- 不改数据库类型（继续 SQLite）、不改 UTC 毫秒时间约定。
- 不改现有录像/媒体/事件/保留/实时预览的核心逻辑，除非是为了接入认证/审计所必需的最小改动。
- 不修改/暂存/提交 `truenas-custom-app.yml`、`run.ps1`、`HANDOFF.txt`；这些文件可能含真实凭据。不要读取后把凭据写入任何文件、日志或报告。

## 1. 角色与文件所有权

| 角色 | 模型 | 可写文件 |
|---|---|---|
| lead | 当前会话 | `docs/auth-audit-contract.md`、最终集成/提交 |
| impl-backend | `wb/deepseek-v4.1-flash` | `app/auth.py`（新建）、`app/db.py`、`app/web.py`、`app/config.py`、`app/retention.py`、`tests/_api_helpers.py`、`tests/test_auth*.py`、`tests/test_users*.py`、`tests/test_audit*.py`、`tests/test_config.py`、`tests/test_db_migration.py`、`tests/test_retention.py`、`tests/test_api_*.py`、`tests/test_deploy_static.py`、`.env.example`、`docker-compose.yml`、`docker-compose.all.yml`、`README.md` |
| impl-frontend | `wb/deepseek-v4.1-flash` | `static/login.html`（新建）、`static/login.js`（新建）、`static/index.html`、`static/app.js`、`static/style.css`、`tests/test_static_frontend.py`、`tests/test_static_auth.py`（新建） |
| auditor | `packycode/gpt-6.2-sol` | 只写 `AUTH_AUDIT_REPORT.md`；不改代码/测试/配置 |

- 不要跨所有权改文件；需要别人改时通过 lead 协调。
- 所有 agent 不要执行 `git commit` / `git reset` / `git checkout` / `git stash` / `git clean`；由 lead 统一提交。
- 只暂存/提交本次功能相关文件；`truenas-custom-app.yml`、`run.ps1` 保持未提交。

## 2. 数据模型

在 `app/db.py` 的 `SCHEMA` 中新增表（`CREATE TABLE IF NOT EXISTS`，旧库启动时自动创建）：

```sql
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL,
    last_login_ms INTEGER
);

CREATE TABLE IF NOT EXISTS auth_sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    created_at_ms INTEGER NOT NULL,
    expires_at_ms INTEGER NOT NULL,
    last_seen_ms INTEGER,
    ip TEXT,
    user_agent TEXT
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms INTEGER NOT NULL,
    actor TEXT,
    action TEXT NOT NULL,
    target TEXT,
    detail TEXT,
    ip TEXT,
    user_agent TEXT,
    success INTEGER NOT NULL DEFAULT 1
);
```

索引加入 `INDEX_SCHEMA`：`audit_logs(ts_ms DESC)`、`audit_logs(action, ts_ms DESC)`、`audit_logs(actor, ts_ms DESC)`、`auth_sessions(user_id)`、`auth_sessions(expires_at_ms)`。

`users.username` 唯一且大小写不敏感（`COLLATE NOCASE`）。密码只存哈希，不存明文。`audit_logs.detail` 为 JSON 文本（UTF-8），不得含密码、Token、Cookie、RTSP URL 或完整转述文本。

需要的 `Database` 方法（命名可调整，但行为要满足）：

- `count_users()`、`get_user_by_username()`、`get_user(user_id)`、`list_users()`、`create_user()`、`create_first_user()`（事务内检查无用户再插入，并发时只成功一个）、`update_user_password()`、`delete_user()`、`update_user_last_login()`。
- `create_session()`、`get_session(token_hash)`（含过期检查与用户信息）、`delete_session()`、`delete_user_sessions(user_id, keep_token_hash=None)`、`delete_expired_sessions(now_ms)`。
- `insert_audit_log()`、`list_audit_logs()`、`count_audit_logs()`、`delete_audit_logs_older_than(cutoff_ms)`。

## 3. 配置（env）

新增 `Settings` 字段与 `load_settings()` 读取；同时更新 `.env.example`、两份 Compose（`web` 与 `archive` 服务，`recorder` 不需要）和 README 环境变量表：

| 变量 | 默认 | 约束 | 含义 |
|---|---:|---|---|
| `AUTH_SESSION_TTL_SECONDS` | `604800` | 300–2592000 | 会话有效期（7 天） |
| `AUTH_COOKIE_SECURE` | `false` | bool | HTTPS 反向代理后设为 true |
| `AUTH_MAX_FAILED_ATTEMPTS` | `10` | 1–100 | 同一 IP+用户名在窗口内最大失败次数 |
| `AUTH_LOCKOUT_SECONDS` | `900` | 0–86400 | 失败锁定窗口；0 表示不锁定 |
| `AUDIT_LOG_RETENTION_DAYS` | `0` | >= 0 | 审计日志保留天数；0 表示不自动删除 |

- 现有 `API_TOKEN` 继续用于 `POST /api/events`，不因登录功能改变。
- 默认值必须在 `load_settings()` 中可用，不要求部署者显式配置。
- `.env.example` 只放占位/推荐值，不得放真实凭据。

## 4. 认证规则

### 4.1 公开路径与受保护路径

**无需会话：**

- `GET /login`（登录/首次设置页）
- `GET /static/*`（登录页所需的 CSS/JS；主 SPA 的 JS 也可公开）
- `GET /api/health`（Docker healthcheck 使用）
- `POST /api/events`（继续由 `API_TOKEN` 保护；不要求会话）
- `GET /api/auth/status`
- `POST /api/setup`
- `POST /api/login`
- `POST /api/logout`
- `GET /favicon.ico`（可选）

**其他全部需要有效会话**，包括但不限于：`/`、`/docs`、`/openapi.json`、`/api/info`、`/api/status`、`/api/rescan`、`/api/coverage`、`/api/segments*`、`/api/play*`、`/api/live*`、`/hls/*`、`/live/*`、`/api/exports*`、`/api/events`（GET/详情/clip/thumbnail）、`/api/users*`、`/api/me*`、`/api/audit-logs*`。

- 未登录访问 API：返回 401 JSON。
- 未登录访问浏览器页面（`/`、`/docs`、`/redoc` 等）：302 到 `/login`。
- 路径匹配必须规范化，避免 `/api/health/`、大小写、尾部斜杠等绕过；`POST /api/events` 只允许该方法和该路径免会话，`GET /api/events` 仍受保护。
- 会话过期/无效时按未登录处理，并清除 cookie。

### 4.2 会话与 Cookie

- 会话令牌：`secrets.token_urlsafe(32)` 或同等随机性；数据库只存 SHA-256 哈希。
- Cookie 名：`tpl_session`；属性：`HttpOnly`、`SameSite=Lax`、`Path=/`、`Max-Age=TTL`；`Secure` 由 `AUTH_COOKIE_SECURE` 决定。
- 登录/首次设置成功后设置 cookie；登出删除数据库会话并清除 cookie。
- 会话 TTL 到期即失效；`Database.get_session()` 对过期行应清理或拒绝。
- 密码修改后删除该用户的其他会话（保留当前会话）；重置他人密码后删除该用户的全部会话。
- 删除用户时删除其会话；不能删除自己，也不能删除最后一个用户。
- 所有用户权限相同；用户管理/审计日志页面不需要额外角色检查。

### 4.3 登录/首次设置

- `POST /api/setup`：仅当 `users` 为空时可用；事务内检查并创建第一个用户；返回用户信息并建立会话。已有用户时返回 409。并发 setup 只能成功一个。
- `POST /api/login`：校验用户名/密码；失败返回通用 401（不要泄露用户是否存在）；成功更新 `last_login_ms`、建立会话。
- 登录失败按 `AUTH_MAX_FAILED_ATTEMPTS`/`AUTH_LOCKOUT_SECONDS` 做内存限流（按 IP+用户名）；超限返回 429；成功后清空计数。
- 用户名：3–32 位，`[A-Za-z0-9_.-]`；密码：至少 8 位、最长 200；哈希使用 PBKDF2-HMAC-SHA256（随机盐，至少 210000 次迭代）或 scrypt；比较使用常量时间。
- 登录页/API 不得返回密码哈希。

### 4.4 CSRF 防护

- 对会改变状态的请求（`POST`/`PUT`/`PATCH`/`DELETE`），除 `POST /api/events`（API_TOKEN 外部设备）外，要求请求头 `X-Requested-With: XMLHttpRequest`；缺失返回 403。
- 前端 `api()` 与登录页的 fetch 都要带该头；直接 `fetch`（停止播放等）也要带。
- 该要求适用于 `POST /api/login`、`/api/setup`、`/api/logout`，登录页也要带头。
- 不要依赖 CORS；应用不开放跨域。

## 5. API 契约

以下响应都使用 JSON；错误用 `{"detail": "..."}`。除特别说明外，均需会话。

### 5.1 认证

- `GET /api/auth/status`（公开）：
  ```json
  {"setup_required": true, "authenticated": false, "username": null}
  ```
  已登录时 `authenticated=true`、`username` 为当前用户名。
- `POST /api/setup`（公开，仅无用户）：body `{"username":"admin","password":"..."}`；200 `{"user": {...}}` 并设置会话；409 已有用户；422/400 校验失败。
- `POST /api/login`（公开）：body `{"username":"admin","password":"..."}`；200 `{"user": {...}}` 并设置会话；401 通用失败；429 限流。
- `POST /api/logout`（公开，幂等）：200 `{"ok": true}`，清除 cookie。
- `GET /api/me`（会话）：200 `{"user": {"id","username","created_at_ms","last_login_ms"}}`。
- `POST /api/me/password`（会话）：body `{"current_password":"...","new_password":"..."}`；200 `{"ok": true}`；当前密码错误 400/401；新密码校验失败 422。
- 用户管理（会话；所有用户可用）：
  - `GET /api/users` → `{"items": [{"id","username","created_at_ms","last_login_ms"}], "total": n}`
  - `POST /api/users` → body `{"username","password"}`；201 `{"user": {...}}`；重名 409。
  - `DELETE /api/users/{user_id}` → 200 `{"ok": true}`；删除自己 400；删除最后一个 409。
  - `POST /api/users/{user_id}/password` → body `{"new_password":"..."}`；200 `{"ok": true}`；删除该用户全部会话。

### 5.2 审计日志

- `GET /api/audit-logs`（会话）查询参数：`limit`（默认 50，最大 200）、`offset`、`action`（精确匹配）、`actor`（精确匹配）、`since`、`until`（ISO 或毫秒，按现有 `parse_time_value` 处理）。
  ```json
  {"items": [{"id","ts_ms","actor","action","target","detail","ip","user_agent","success"}], "total": n, "limit": 50, "offset": 0}
  ```
- `detail` 为 JSON 字符串或 `null`；UI 用 `textContent` 展示，禁止 `innerHTML` 注入。

### 5.3 现有接口

- 现有 `/api/health`、`/api/info`、`/api/status`、`/api/events`（POST）、`/api/events`（GET）、`/api/exports`、`/api/play`、`/api/live`、`/api/segments` 等保持响应结构兼容，只增加认证/审计。
- `POST /api/events` 仍使用 `API_TOKEN`；`require_api_token` 可增加 `Request` 参数以设置审计 actor（`api-token` 或 `anonymous`），但不要改变现有 token 校验语义。
- 现有 API 测试必须继续通过；测试客户端默认登录（见第 8 节）。

## 6. 审计日志行为

记录到 `audit_logs` 的 action（稳定字符串）：

- 登录/账号：`auth.setup`、`auth.login.success`、`auth.login.failure`、`auth.login.blocked`、`auth.logout`、`user.create`、`user.delete`、`user.password.change`、`user.password.reset`。
- 配置修改：当前没有自定义配置，账号/密码管理即为“配置修改”范围；不要新增配置编辑接口。
- 行为：`play.start`、`play.stop`、`live.start`、`live.stop`、`export.create`、`export.download`、`event.list`、`event.view`、`event.clip`、`segment.list`、`rescan`、`event.ingest`。
- **列表轮询不记录**：前端的事件/分片列表每 15 秒轮询一次。`event.list`/`segment.list` 只在用户主动打开或刷新列表时记录：前端非 quiet 的列表请求必须带查询参数 `audit=1`，后端只在 `audit=1` 时写日志；quiet 轮询不带该参数，不记录。`event.view`（详情）和 `event.clip` 仍按实际请求记录。
- **不要记录**：`/api/health`、`/api/info`、`/api/status`、`/api/live` 状态轮询、`/api/exports` 列表轮询、不带 `audit=1` 的 `/api/events` 与 `/api/segments` 列表轮询、`/api/segments/{id}/thumbnail`、`/api/events/{id}/thumbnail`、`/api/audit-logs` 查看、`/api/users` 列表、`/api/me`、静态资源、`/hls/*`、`/live/*` 分片请求、`/docs`、`/openapi.json`。
- 登录成功/失败、用户管理、密码修改、导出创建、播放开始、事件提交、重扫等需要精确 target/detail 的，在端点内显式记录；读类行为可在中间件按路径/方法映射记录。避免同一请求重复记录。
- 每条记录包含：`ts_ms`、`actor`（用户名；未登录为 `anonymous` 或 `api-token`）、`action`、`target`、`detail`（JSON）、`ip`、`user_agent`（截断）、`success`。
- 审计写入失败不能影响业务请求；捕获异常并写 Python logger。不得把密码、Token、Cookie、RTSP URL、完整 caption 写入 detail。
- `audit_logs` 的清理：若 `AUDIT_LOG_RETENTION_DAYS > 0`，在 `RetentionManager.run_once()` 中按 cutoff 清理并记录结果；默认 0 不删除。过期会话也应定期清理。
- 审计日志查看页/API 需要会话；所有用户可查看。日志查看本身不写日志（避免递归/噪声）。

## 7. UI

### 7.1 登录页 `/login`

- 新增 `static/login.html` + `static/login.js`，使用现有 `style.css` 的视觉风格，移动端可用。
- 加载时 `GET /api/auth/status`：
  - `setup_required=true`：显示“创建管理员”表单（用户名、密码、确认密码）；提交 `POST /api/setup`；成功后跳转 `/`。
  - 否则显示登录表单；提交 `POST /api/login`；成功后跳转 `/`。
  - 已登录则直接跳转 `/`。
- 错误显示：用户名/密码错误、两次密码不一致、限流、网络错误。表单提交期间禁用按钮。
- 登录页 fetch 必须带 `X-Requested-With: XMLHttpRequest` 和 `Content-Type: application/json`。
- 登录页不加载 `app.js`（主 SPA），不加载 HLS 播放器。

### 7.2 主 SPA

- 头部显示当前用户名 + “退出登录”按钮；退出调用 `POST /api/logout` 后跳转 `/login`。
- `api()` 遇到 401 跳转 `/login`；所有直接 `fetch` 也要处理 401，并带 `X-Requested-With: XMLHttpRequest`。
- 新增 tab（建议顺序，便于测试）：
  - `playback` 回放与导出
  - `segments` 分片
  - `events` 事件
  - `users` 用户
  - `audit` 行为日志
- “用户”页：用户列表（用户名、创建时间、最后登录）、创建用户、删除用户（自己/最后一个禁用或提示）、修改自己的密码、重置其他用户密码。所有登录用户权限相同，页面要提示这一点。
- “行为日志”页：表格/列表显示时间、用户、动作、目标、详情、IP、成功/失败；支持动作/用户筛选和分页；详情用 `textContent`，长文本截断/展开。
- 事件/分片列表：非 quiet 的 `loadEvents()`/`loadSegments()`（用户主动打开 tab、点击刷新）请求带 `audit=1`；quiet 轮询不带，避免日志被 15 秒轮询刷满。后端只在该参数存在时记录 `event.list`/`segment.list`。
- 现有 tab 的 DOM ID、分页、毫秒精度、转码、健康轮询、实时预览功能不能回归。
- 更新 `tests/test_static_frontend.py` 的 tab 断言和新增 ID 检查。

## 8. 测试要求

- 更新 `tests/_api_helpers.py`：`client` 默认创建测试用户并登录（或使用 `/api/setup`），使现有 API 测试继续通过；增加未认证客户端/首次设置测试所需的 fixture。
- 新增测试至少覆盖：
  - 首次 `GET /api/auth/status` → `setup_required=true`；`POST /api/setup` 创建并登录；第二次 setup 409；并发 setup 只成功一个。
  - 登录成功/失败/未知用户/错误密码/限流；登录失败响应不泄露用户是否存在。
  - 登出后受保护 API 401；会话过期后 401；cookie 属性（HttpOnly/SameSite）检查。
  - 受保护页面/API 未登录返回 401/302；`/api/health` 和 `POST /api/events`（API_TOKEN）保持可用。
  - 密码哈希不是明文；密码修改需要当前密码；修改后其他会话失效；重置密码后该用户会话失效。
  - 多用户创建/列表/删除；不能删除自己/最后一个用户；重名 409。
  - CSRF：缺 `X-Requested-With` 的 POST 返回 403；`POST /api/events` 不受该限制。
  - 审计日志：登录成功/失败、登出、用户创建/删除/密码、播放/实时/导出/事件查看/下载/重扫、事件提交；健康/信息/状态轮询不记录；分页/筛选；日志中不含密码/Token/RTSP URL。
  - 审计日志保留清理（若实现）。
  - 静态前端：登录页存在、登录/设置表单、401 跳转、退出、用户/日志 tab、CSRF header、直接 fetch 也带头。
  - 部署配置：`.env.example`、两份 Compose 的 auth env 键与默认值（web/all 有，recorder 无）。
- 运行：`.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider`（无 RTSP 源）以及有源 `RTSP_TEST_DIR` 可选。实现者必须跑通相关测试并报告数字。
- 不要用 `pytest.mark.skip`/xfail 掩盖本次功能的真实问题。

## 9. 安全要求（审计重点）

- 密码哈希/盐/迭代、常量时间比较；日志/API/报告不得泄露密码或哈希。
- 会话 token 随机性、哈希存储、过期、登出、删除用户/改密码后的失效。
- 认证绕过：路径规范化、尾部斜杠、大小写、`/api/health`、`/api/events`、静态资源、`/docs`、`/openapi.json`。
- CSRF（`X-Requested-With`）、XSS（审计日志 detail、用户名）、SQL 注入（参数化查询）、开放重定向。
- 暴力破解/限流、用户枚举、错误信息一致性。
- 审计日志完整性与可用性；日志注入（换行/控制字符）；日志泄露敏感信息。
- 首次 setup 的竞态；多用户无角色带来的越权风险需在 README/UI 明确说明。
- 不得为了测试在 production 中加认证绕过开关（如 `AUTH_DISABLED`）。

## 10. 工作流

1. lead 写本契约。
2. impl-backend 与 impl-frontend 并行实现；各自完成后运行相关测试并报告。
3. lead 检查冲突/运行测试。
4. auditor（`packycode/gpt-6.2-sol`）独立审计，写 `AUTH_AUDIT_REPORT.md`；不改代码。
5. 实现者（`wb/deepseek-v4.1-flash`）修复 auditor 报告的问题；再跑测试。
6. auditor 复验并更新报告。
7. lead 跑全量测试、检查 `git diff`/secret、只暂存本次功能文件、提交（不提交 `truenas-custom-app.yml`/`run.ps1`/真实凭据）。

## 11. 独立审计后的修复要求（2026-12-19）

独立审计报告见 `AUTH_AUDIT_REPORT.md`。审计结论为阻塞；以下问题必须在提交前修复并由审计者复验：

- **H1 缓存**：所有需要会话的响应（页面、API、媒体 200/206、缩略图、HLS/直播分片、事件片段、导出下载、重定向/错误）必须输出 `Cache-Control: private, no-store`（可同时 `Pragma: no-cache`、`Expires: 0`）。`/api/auth/status`、`/api/health`、`/login`、登录/设置/登出响应也不得被缓存。公开静态资源（CSS/JS/hls.min.js 等）可继续缓存；主 SPA 模板不再位于公开静态目录（见 M4）。不要只改某一个 FileResponse；在中间件统一覆盖，并为媒体/API 增加响应头回归测试。
- **H2 会话/密码原子性**：密码更新与撤销会话必须在同一 `BEGIN IMMEDIATE` 事务内提交；登录在验证通过后，必须在写事务中再次确认密码哈希/版本未变化后才插入会话（可新增 `create_session_for_password` 或独立版本列）。本人改密也要比对刚验证的哈希，避免覆盖并发重置；重置他人密码/删除用户撤销会话同样原子。补充交错操作和事务失败回滚测试。
- **M1 本人重置**：`POST /api/users/{user_id}/password` 拒绝当前用户（返回 400，提示使用 `/api/me/password` 并校验当前密码）；保留其他用户重置。前端“重置密码”按钮已对本人隐藏，保持不变。更新 `tests/test_users.py`。
- **M2 审计自由文本**：`event.ingest` 审计不再保存外部自由文本 `source`/`external_id`；只保留系统生成的内部事件 ID（或安全哈希）、camera_id、created/revision 等可信值。登录失败/阻止的 `target` 只保留符合用户名规则的文本，否则用固定标识；`event.view`/`event.clip`/`segment.list` 等路径/查询来源的标识也需校验或哈希。**不保存原始 User-Agent**（可存空/哈希）；审计 detail 不得包含密码、Token、Cookie、RTSP URL、完整 caption。增加合成标记测试，确认持久化和 API 输出都不含自由文本秘密。
- **M3 root_path**：认证/CSRF/审计路径判断必须与 Starlette 路由使用同一“有效路径”（`root_path` 被正确剥离），不能直接依赖 `scope["path"]` 与路由不一致。补非空 `root_path` 的 ASGI 集成测试；默认根挂载行为不变。
- **M4 主 SPA 模板**：把主 `index.html` 移出公开 `static/` 目录，建议放到 `app/templates/index.html`；`app/web.py` 的 `/` 从该路径读取（Dockerfile 已复制 `app/`），公开静态目录只保留登录页和 CSS/JS/HLS 等资源。前端测试改为读取新路径，并增加匿名访问 `/static/index.html` 被拒绝/不存在的断言。
- **M5 登录限流**：限流器增加原子“预占尝试”接口，避免并发请求同时通过预检查；被阻止的审计记录按短时间桶聚合（保留首条+计数），不要每个 429 都写库。保留单进程/重启清零/反代 IP 聚合的 README 说明。
- **M6 日志与阻塞**：把 async 中间件中的同步 SQLite 会话查询/审计写入放到线程池；审计写入使用短 busy timeout（避免 30 秒拖住请求），失败只记 Python 日志/可观测计数；设备 Bearer 认证失败记录 `event.ingest` 失败；高价值变更拒绝（如重复用户、删自己/最后用户、本人重置、错误当前密码）记录安全失败类别。明确并文档化“成功业务动作记录、非安全业务异常不逐条记录”的审计边界。读取审计的 `success` 按实际结果区分（至少记录状态码）。
- **L1**：拒绝保留用户名 `anonymous`/`api-token`（大小写不敏感），避免与匿名/设备 actor 混淆。
- **L2**：认证/账号接口的 FastAPI 422 错误不得回显提交的 `input`（可全局自定义 `RequestValidationError` 处理器，只保留 `loc`/`msg`/`type`）。
- **L3**：`AUDIT_LOG_RETENTION_DAYS` 等浮点配置在启动时校验有限值，非有限值拒绝或回退默认。

修复后运行功能相关测试（排除会读取用户私有部署文件的 `test_truenas_custom_app_yamls_are_self_contained`）并报告；独立审计者复验 H1/H2/M1–M4 与 M5/M6 边界后，lead 再提交。不要修改/读取/提交 `truenas-custom-app.yml`、`run.ps1`、`HANDOFF.txt`。
