# 摄像头标定失效检测与自动重标定：独立审计

## YAML 配置最终独立复核：可提交为本地原型

**H9b 已闭合，未发现新的提交阻塞。** 配置加载器现在检查结构、类型和单字段范围；[标定语义](tools/camera_watch/settings.py#L108-L152)与[监测语义](tools/camera_watch/settings.py#L174-L254)在命令合并显式 CLI 覆盖后再执行。人工标定[仅完整验证最终标定配置](tools/camera_watch/calibrate.py#L1066-L1085)，监测[完整验证合并后的标定和监测配置](tools/camera_watch/camera_watch.py#L1846-L1891)。最终语义无效时两个命令均以脱敏 `config_error` 退出，而不是静默接受。

| 复核场景（内存 YAML、合成帧、捕获替身） | 独立重跑 |
|---|---|
| `calibration: {min_consensus: 3, max_frames: 2}` + `--max-frames 3` | `watch` 退出 0，`calibrate --dry-run` 退出 2；两者无覆盖时均退出 1 / `config_error`。 |
| `watch: {min_calibration_frames: 2}` + `calibration: {min_consensus: 3}` + `--min-consensus 2` | `watch` 退出 0，`calibrate --dry-run` 退出 2。无覆盖时 watch 退出 1 / `config_error`；人工 `calibrate --dry-run` 不受无关 watcher 约束，正常退出 2。 |
| 库层加载后由调用方验证 | 两份输入均可通过 `load_settings()` 的结构检查。第一份的 `calibration.validate()` / `watch.validate()` 都拒绝；第二份的 `calibration.validate()` 成功，`watch.validate()` 拒绝。库调用方须对最终使用的配置执行完整校验。 |

[新增合并回归](tests/test_vision_settings.py#L1054-L1196)通过。[配置文档](tools/camera_watch/README.md#L75-L105)明确了两阶段校验，不把无关 section 的交叉约束施加给另一个命令。既有 H8（实际掩码 margin 和 YAML/CLI `lighting`）、H9（API 延迟、覆盖和未使用环境默认）、H10（物理边界、API/解析错误脱敏与预算）及 M8/M9/L2 回归均通过；前期几何、状态机、存储及 API/捕获隔离回归未见失败。

**最终独立测试：** 五个视觉模块 `241 passed, 1 skipped in 7.89s`（本机 Windows 不允许创建 symlink）；全量排除指定私有 YAML 用例 `717 passed, 8 skipped, 1 deselected, 1 xfailed, 1 warning in 86.67s`（既有 Starlette/AnyIO 弃用警告）；两个 `--help` 均退出 0。只编辑本报告，不读取私有文件，不读取真实凭据，不连接真实 API 或摄像头。

**残余风险（不阻塞本地原型提交）：** YAML 路径由受信操作员控制，不是路径沙盒；在能创建符号链接的环境补跑对应回归。维持单写者规则；底层相机硬件 I/O 与原生日志隔离、昼夜/遮挡/视差的实际误报率、远端网络取消及参考图隐私仍需在获授权的现场另行验证。通过本地原型审计不授权 NAS 接入或生产部署。

---

## YAML 修复前一轮独立复核（历史结论：当时仍有一项优先级阻塞）

本轮关闭 H8、原 H9 的 API 部分、H10 的已报复现，以及 M8/M9/L2 的已报边界。前期视觉原型回归没有新增失败。但[契约 §7.3](docs/camera-watch-contract.md#L238-L254)要求显式 CLI 覆盖配置；API 现已按此处理，`calibration` / `watch` 的语义校验仍在覆盖之前，因此当前 YAML 增量**仍不建议提交为已通过验收**。

**H9b — 非 API 的低优先级字段仍可否决有效 CLI 覆盖。** [配置构造](tools/camera_watch/settings.py#L705-L707)先构造并校验 `CalibrationConfig` 和 `WatchConfig`，尤其是[标定/监测语义验证](tools/camera_watch/settings.py#L545-L586)。CLI 后续才应用 [watch 覆盖](tools/camera_watch/camera_watch.py#L1846-L1883)和[calibrate 覆盖](tools/camera_watch/calibrate.py#L1065-L1081)。使用内存 YAML `calibration: {min_consensus: 3, max_frames: 2}`，两个 CLI 均传 `--max-frames 3` 和合成输入；最终有效值 `3 / 3` 合法，但两者均在 I/O 前退出 1：`config_error … min_consensus must not exceed max_frames`。其次 `watch: {min_calibration_frames: 2}` 配 `calibration: {min_consensus: 3}`，两者加 `--min-consensus 2` 也会在覆盖前失败；对人工 `calibrate`，该约束甚至来自不使用的 watcher 行为。

**放行条件：** 保留 YAML 结构、已知键、字段类型和资源边界校验；对支持 CLI 覆盖的值先合并再验证选定命令的最终语义组合，与 API 路径一致。两个 CLI 分别验证“被正确覆盖可运行”和“最终仍无效则拒绝”；watch 仍验证自己的采样组合，人工 `calibrate` 不因不使用的 watcher 组合无法执行。若项目确实要求源 YAML 本身在覆盖之前即达到所有非 API 语义约束，应先明确修改契约和 README（不要继续宣称无条件 CLI 覆盖）。

| 之前问题 | 本轮结果 |
|---|---|
| **H8 已闭合** | 独立内存 YAML 设置 `watch.background_mask_margin: 0.4`，记录实际 `_feature_mask` 参数为 **0.4**；[底层接线](tools/camera_watch/camera_watch.py#L990-L1015)完整。[示例](tools/camera_watch/config.example.yaml#L21-L24)包含 `lighting`。[标定](tools/camera_watch/calibrate.py#L1043-L1063)按有效 `images` 与 YAML/CLI 标签配对、拒绝空标签和不一致长度，[回归](tests/test_vision_settings.py#L647-L746)验证 CLI 覆盖与生效；watch 不使用这些标签做运行或写入。 |
| **原 H9 API 路径已闭合** | [API 构造器](tools/camera_watch/settings.py#L590-L627)应用 env/YAML/CLI 后验证有效 API，API 不用时可跳过语义校验。两个 CLI 覆盖无效 env、无 API 的无配置 watch、配置无效 URL 被合法 CLI 修复、最终无效安全拒绝及合法 env 继承均有[回归](tests/test_vision_settings.py#L748-L829)及[最终无效 watch 回归](tests/test_vision_settings.py#L1009-L1027)。独立额外复现确认合法 CLI API URL 确可修复原 YAML URL，calibrate 进入预期 dry-run 状态。保留上面的 H9b。 |
| **H10 已报复现闭合** | 独立重跑比例 2、特征数 0、3×3 网格配置 10 个单元、亮度 300/400、非法 API 端口/凭据/环境名、显式空 watch section、anchor/alias、malformed YAML、400 位 interval：均抛脱敏的 `SettingsError`；巨大整数报 `interval is out of range`，没有裸 `OverflowError`，格式化 traceback 不包含合成 YAML 原文标记。`_api_key()` 缺失返回固定安全文案，不回显合法占位环境名。[实际读大小、深度、事件数](tools/camera_watch/settings.py#L314-L359)限制先于构造；[API 验证与缺失 Key](tools/camera_watch/api_client.py#L359-L416)／[固定缺失诊断](tools/camera_watch/api_client.py#L472-L477)只输出安全诊断；[安全回归](tests/test_vision_settings.py#L831-L970)涵盖边界。 |
| **M8/M9/L2 已报复现闭合** | 独立确认 YAML `${not-valid}` 与 NUL 拒绝，`CalibrationConfig(grid=GridSpec(4,4)).validate()` 正常。空 CLI 值、非法 env 语法有[回归](tests/test_vision_settings.py#L972-L1007)，相对路径和[可信操作员边界](tools/camera_watch/README.md#L97-L105)已明确；不把 operator YAML 当沙盒，版本化 store 的内部参考边界仍保留。 |

**测试与范围。** 五个视觉模块独立运行：`237 passed, 1 skipped in 7.73s`（Windows 未授权创建 symlink）；全量按要求排除指定私有 YAML 用例：`713 passed, 8 skipped, 1 deselected, 1 xfailed, 1 warning in 84.05s`（既有 Starlette/AnyIO 弃用警告）；两个 CLI `--help` 均退出 0。视觉套件包含 H1–H7、H3b/H4b/H6b/H7b、H3c/H6c 的既有回归。额外探针用隔离环境、合成帧、内存 YAML 和替身，不读取真实 Key，不连接网络/摄像头。只编辑本报告，不读取私有文件内容。

**残余风险。** 修复 H9b 后再独立复核；局部 YAML 验证不等同现场可靠性或可信路径沙盒。符号链接/重解析点应在支持环境测试；现场灯光、硬件后端、网络取消语义及参考图隐私仍需单独验证；维持单写者规则。

---

## YAML 配置支持首次审计（历史结论：当时仍阻塞）

新增 YAML 支持改变了提交范围。此前原型状态机/几何的放行结论仍是历史基线；当前增量不满足[契约 §7.3](docs/camera-watch-contract.md#L238-L254)。两个 CLI 与普通配置已连通，但配置存在被接受后不生效、低优先级劫持运行和安全诊断边界不完整的问题。

| 项目 | 证据、复现与建议 |
|---|---|
| **H8 可调项缺失或静默失效** | [示例](tools/camera_watch/config.example.yaml#L31-L46)允许 `watch.background_mask_margin`，但[运行时](tools/camera_watch/camera_watch.py#L386-L395)固定用 0.01，[reference 选择](tools/camera_watch/camera_watch.py#L975-L989)不传配置；离线实际运行 watcher、记录 mask 调用：设置 0.4，实际仍为 **0.01**。`--lighting` 是已有可调标定项，[只来自 CLI](tools/camera_watch/calibrate.py#L994-L1008)，`lighting: [day]` 被 YAML 当成未知键。**放行：** 把 margin 接到实际背景掩码，加运行行为回归；支持与有效 images 配对的 YAML lighting 和显式列表覆盖，并补示例/文档。 |
| **H9 先校验低优先级 API 值，CLI 覆盖失败；无配置路径回归** | [`load_settings(None)` 和 `_build_api`](tools/camera_watch/settings.py#L502-L525)提前应用和校验 API 环境默认，两个 CLI 分别在[监测](tools/camera_watch/camera_watch.py#L1720-L1726)、[标定](tools/camera_watch/calibrate.py#L975-L980)加载后才合并覆盖。清空真实环境，用假 `CAMERA_WATCH_API_URL=http://bad-env.test`，两 CLI 再显式指定有效 HTTPS 地址，均在读图/打开捕获之前返回 1 `config_error`。没启用 API 的无配置 watcher 也会被此前未使用的无效 API env 拦截；配置内的组合校验还可能先于一次合法的 CLI 修复。**放行：** 分离 YAML 解析/结构/type 校验与最终有效值校验，先合并默认/env/YAML/CLI 再校验有效组合；无配置且不使用 API 时不校验 API env；两个 CLI 均测试错误 env 被合法更高优先级值覆盖、缺省 env 正常继承、最终无效值明确拒绝。 |
| **H10 配置入口可接受无效值或回显敏感材料** | [阈值校验](tools/camera_watch/models.py#L412-L440)接受 `min_inlier_ratio: 2`、`max_features: 0`、默认 3×3 网格下 `min_occupied_cells: 10`；[帧质量配置](tools/camera_watch/settings.py#L175-L193)接受亮度下限 300/上限 400；[API 校验](tools/camera_watch/api_client.py#L348-L364)接受带非法端口的 HTTPS URL 和任意非空 `api_key_env` 字符串。已离线验证：错误地将合成秘密占位字符串填为 `api_key_env` 后，查找失败时[`_api_key`](tools/camera_watch/api_client.py#L451-L458)回显该完整值（这是 CLI 可打印的实际错误路径）；独立库调用中，[YAML 解析异常的链](tools/camera_watch/settings.py#L278-L298)会在 traceback 打出合成原文标记，尽管 CLI 仅打 `str(exc)` 时不回显。另 `watch: null`/`api: null` 被当成默认，400 位整数转 interval 引发裸 `OverflowError` 而非字段级 `SettingsError`；[加载器](tools/camera_watch/settings.py#L237-L298)允许 alias，只有预读 stat 文件上限，没有实际读字节/深度/alias 约束。本轮未构造大爆炸负载。**放行：** 校验阈值物理范围和内部关系、API 端口/authority、env 名结构和数值边界；错误中不回显环境字段实际内容（即使恰好也是合法标识符），且从公共错误去除不可信底层异常文本。拒绝显式非映射 section、递归/无界 aliases，对读取、结构深度和转换资源设预算；用合成标记测试 CLI 与库异常，包括 malformed YAML、误填 API key、巨大整数、YAML alias 等。 |

**M/L（非阻塞独立项）。** **M8**：[源展开](tools/camera_watch/settings.py#L333-L363)正确推迟到 watchdog 需要的配置源，仅 `calibrate` 或显式 `--source` 时不依赖 RTSP env；但 `${not-valid}` 目前当本地路径接受，含 NUL 的源在这台 Windows 上亦被接受，CLI 空字符串（如 `--store ''`、`--operator ''`）与 YAML 严格性不一致。建议仅对最终生效的输入做明确定义的空值/控制字符/插值校验。**M9**：现有 `CalibrationConfig` 类从原 CLI 模块 re-export（同对象测试通过），但移动后 [grid 验证](tools/camera_watch/settings.py#L49-L81)不再接受之前受支持的公开 `GridSpec` 对象；实际调用 `CalibrationConfig(grid=GridSpec(4,4)).validate()` 报错。恢复兼容或声明库 API 变更。**L2**：[路径](tools/camera_watch/settings.py#L301-L329)按 YAML 所在目录、CLI 按 CWD；直接 operator YAML 的 `..`/symlink 属可信显式路径，`resolve()` 后传入绝对路径，没有把 YAML 格式误当成沙盒。建议在 README 区分可信 YAML 路径与版本化 store 内部记录的 containment，并为外部目录、异常本地路径加回归。与 CLI 同名参数全部同步后，更新[字段表](tools/camera_watch/README.md#L75-L108)和示例。README 可以明确多视角运行参数与人工 `operator`/`notes` 的作用范围。

**已验证通过的路径。** 配置 schema 通过 dataclass 字段动态覆盖 MotionThresholds、RoiLimits、CalibrationConfig 和 VisionApiConfig，除上述遗漏/执行问题；[`limits` 已传给 watcher 的 RoiStore](tools/camera_watch/camera_watch.py#L1831-L1837)和[标定的 RoiStore](tools/camera_watch/calibrate.py#L1049-L1055)。正常有效 env 默认、YAML scalar 和 CLI 替换列表、true-only 布尔、共用一个配置、延迟 `source`、重复/非字符串/未知键、常见类型、绝大多数普通越界和 CLI 正常错误脱敏均已有回归。[新测试](tests/test_vision_settings.py)使用合成图像、临时配置、环境标记和捕获/API 替身；API 配置验证本身未读取实际 Key 或连接网络。[示例](tools/camera_watch/config.example.yaml)为占位值；PyYAML 已是开发依赖，只新增于[原型依赖](tools/camera_watch/requirements.txt)，非 NAS 运行时。

**独立测试结果。** 五个视觉测试模块 `221 passed, 1 skipped in 5.96s`（Windows 当前权限不能创建 symlink）；全量按要求排除指定私有 YAML 用例 `697 passed, 8 skipped, 1 deselected, 1 xfailed, 1 warning in 104.20s`（既有 Starlette/AnyIO 弃用警告）；两个 CLI `--help` 均退出 0。负面探针使用合成配置/内存替身，无真实 API、摄像头或凭据。只改审计报告，未读取私有文件。

**提交门槛与残余风险。** 修复 H8–H10、补端到端覆盖并重跑两组测试后复核。配置应仅由受信操作员维护，非沙盒；真实 RTSP 日志隔离、跨平台链接、图像隐私、网络和现场可靠性仍受前述原型限制。

---

## YAML 增量之前的独立复核（历史结论：可提交为本地原型）

H3c、H6c 已闭合；已重跑 H3b、H4b、H6b、H7b 和原始几何/状态机/存储复现，未发现新的提交阻塞。此结论仅针对[原型契约](docs/camera-watch-contract.md#L121-L157)，不等于批准接入真实摄像头、自动化事件或 NAS。以下为最终快照的检查结果；后面的记录是各轮历史证据。

| 复核项 | 最终证据 |
|---|---|
| **H3c、H3b 闭合：检测参考不能验证 ROI** | [未验证参考分支](tools/camera_watch/camera_watch.py#L1443-L1486)对 `inconclusive` 清零 streak、设置 `SUSPECT`，始终清空 bed/door、返回 `roi_valid=false` 和 `uncertain=true`。逐项重放第三轮的局部低纹理 640×480 参考：启动即检测、前一帧由 canonical 确认 `VALID` 后回退、显式不匹配，连续三帧均 `SUSPECT/hold`、streak 始终 0、两 ROI 均 null、不持久化。可靠额外参考仍是 `SUSPECT → SUSPECT → INVALID`，不输出可用 ROI、不回 `VALID`。[新增回归](tests/test_vision_camera_watch.py#L731-L904)通过。 |
| **H6c 闭合：每 client 限制尚未退出的运输操作** | [额度校验和 worker](tools/camera_watch/api_client.py#L329-L345)默认 1，[范围和执行](tools/camera_watch/api_client.py#L387-L449)强制 1–16、非阻塞获取额度，worker 在运输结束（含异常和迟到返回）后释放，线程启动失败也归还额度；[重试分支](tools/camera_watch/api_client.py#L521-L535)不重试 `ApiInFlightLimitError`；每次调用结果盒独立。复跑默认 opener Event 阻塞探针：40 ms 配置下首次约 46 ms 返回 `ApiTimeoutError`，后续四次立即返回 `ApiInFlightLimitError`，**只启动一个 worker**；释放阻塞后额度归零，下一次获得新结果。[迟到/FRESH、连接卡住、线程起不来、头/慢正文](tests/test_vision_calibrate.py#L1203-L1363)通过。 |
| **H4b 无回归** | [质量与姿态采样](tools/camera_watch/camera_watch.py#L1115-L1178)和[重试门禁](tools/camera_watch/camera_watch.py#L1319-L1353)保持。首次 fake 失败之后将时钟拨到冷却结束，依次输入黑、过曝、平坦、重模糊、冻结，**调用和尝试均止于 1**；四种质量失败报 unhealthy，冻结报 duplicate。原 4 个 `BASE` + 3 个冻结的大位移帧仍触发零调用。断流清缓冲、恢复同姿态才可重试、不同姿态不混合、成功保留冷却的回归均通过。 |
| **H6b 无回归** | [默认传输](tools/camera_watch/api_client.py#L150-L310)仍拒绝 redirect、不读 HTTP 错误正文，分段读检查 deadline；连接/头阻塞时调用方仍能按总预算结束。库的 worker 和默认运输 watchdog 是双层保护，但底层网络强制取消仍属尽力而为。CLI 打开、读取以及失败/重连/退出时释放的 native fd 隔离回归通过；只用测试替身，未声称已验证任意真实后端。 |
| **H7b 无回归** | [写入保护](tools/camera_watch/roi_store.py#L357-L408)仍按磁盘历史和 `max_history` 精确校验；伪造相同 v1 的 ROI 被拒绝，原子写替身零调用。离线确认相对参考帧和目录的父级逃逸均拒绝；误删/错截历史、版本倒退/跳跃和原子失败回归通过。实际 symlink 分支为本机权限跳过。 |

**此前关键探针。** 640×360 帧横移 120 px `0.163308/large`，横移 60 px `0.081753/suspect`，纵移 43 px `0.058651/small`；原局部运动前景被 `insufficient_spatial_support` 拒绝。相机 +2° → 原位连续六次，床框面积在转动时约 0.270535，每次回原位都是 0.250000。代表帧（首帧失败后索引、保存与 watcher 内存一致）、重启、HTTP redirect 和相对路径边界通过相应离线回归。

**最终独立测试：** 四个视觉模块 `201 passed, 1 skipped in 5.94s`（Windows 未允许创建符号链接）；全量排除指定私有 YAML 用例 `677 passed, 8 skipped, 1 deselected, 1 xfailed, 1 warning in 85.62s`（既有 Starlette/AnyIO 弃用警告）；两个 CLI `--help` 均退出 0。未连接真实摄像头或 API，未读取私有文件内容；`git status` 中既有私有状态码不变，未发现非私有范围外改动。最终复核只编辑本报告。

**残余风险（不阻塞本地原型提交）。** 持续阻塞的底层运输可能占住该 client 的有限额度，直到 I/O 退出；有界降级不是保证远端取消。维持[单写者限制](tools/camera_watch/README.md#L250-L263)，不要同时运行监测和人工标定写同一配置；未验证真实 Win32 FFmpeg 日志渠道与硬件读超时。发布或现场接入前，用允许创建链接的环境补跑 symlink 回归，并用获授权的现场样本验证昼夜/红外切换、遮挡、视差和模型误标；对参考图访问、传输、留存、清理做明确约束。

---

## 第三轮独立复核（历史结论：当时仍阻塞）

H4b 与 H7b 闭合；H3b 的可靠替代参考和原有错误 ROI 输出已修，H6b 的调用方等待和捕获释放已修。原分支外新增两个边界问题，分别违反“非 canonical 检测不返回 `VALID`”和“网络超时不留下不断累积的请求”。以下为本轮放行判断；后续章节是历史记录，其行号对应当时快照。

| 项目 | 本轮复现、建议与放行条件 |
|---|---|
| **H3c：额外参考也无法可靠判定时，检测模式仍可长期输出 `VALID`** | [未验证参考处理](tools/camera_watch/camera_watch.py#L1443-L1482)对 `inconclusive` 原样保留当前状态；watcher 初始化为 `VALID`。离线复现：640×360 `BASE` 作为 canonical，用 640×480、背景值 100、仅 `[170:310,210:370]` 内有合成纹理的额外参考；连续输入该额外参考三次均选中 index 1，输出 `VALID/hold`，`roi_valid=false`、ROI 为空。显式 canonical 不匹配、使用局部纹理图作为唯一参考亦复现。没有错误 ROI 暴露，但依然违背检测模式不应宣称有效这一验收条件。**放行：** 非 canonical 或不匹配分支即使 `inconclusive` 也不能维持初始/先前 `VALID`；可进入 `SUSPECT` 并维持“不确定”而不把低证据累计为移动。覆盖刚启动和前一帧确为 `VALID` 后的回退，断言空 ROI、无持久化。 |
| **H6c：调用方及时返回，但超时 worker 无并发上限，仍可累积未结束的网络操作** | [默认传输 watchdog](tools/camera_watch/api_client.py#L192-L248)在 opener 尚未返回时没有可关闭的响应；[worker](tools/camera_watch/api_client.py#L371-L402)超时后既不取消，也不跟踪/限流尚存的 worker，随后每次 `chat` 仍会新建线程。离线仅替换默认 `_HTTP_OPENER.open` 为 Event 阻塞 stub，以 40 ms 超时连续调用 5 次：调用方约 47–62 ms 均返回超时，但 5 个 worker 全部存活，直到探针最后统一释放；无真实请求。URLConnection 的 socket timeout 不是 DNS/响应头总截止，watchdog close 也应当视为尽力清理，而非强制终止。一次标定本身会顺序发送多帧，因此不必等 watcher 多次重标定即可出现重叠请求。**放行：** 为未退出的运输操作实施有界 in-flight 额度（默认 1 或明确的有限值），达到上限需快速、安全失败；若协议/平台可真正取消，则应显式关闭或取消，迟到结果不得进入标定。用反复卡在连接/头及阻塞正文的替身验证调用方及时返回、活跃操作有界、完成清理后后续调用可恢复。 |

### 四项修复复核

| 复核点 | 结果 |
|---|---|
| **H3b：可靠的非 canonical 小移动分支闭合，见 H3c** | 用 640×360 canonical 和可靠的 640×480 合成参考重跑，状态为 `SUSPECT → SUSPECT → INVALID`，三帧均 `roi_valid=false`、ROI 为 null。[额外参考回归](tests/test_vision_camera_watch.py#L645-L680)不再断言旧 BED。显式旧参考的空几何回归通过，canonical warp 仍为只读投影。 |
| **H4b：闭合** | [采样](tools/camera_watch/camera_watch.py#L1115-L1177)区分 unhealthy/duplicate/collected，含 seed 时效和姿态分段；[重试门禁](tools/camera_watch/camera_watch.py#L1319-L1353)只允许新合格帧触发。重跑：在首次 fake 失败、冷却到期、缓冲已就绪后依次输入黑、全白、均灰、强模糊和冻结帧，**调用/尝试均保持 1**，四个不健康原因分别归到 unhealthy，重复为 duplicate；[就绪/冻结等测试](tests/test_vision_camera_watch.py#L933-L1056)、[中断/成功冷却](tests/test_vision_camera_watch.py#L1057-L1153)通过。原四个 BASE 加三个冻结大移位的风暴重放仍为零调用。 |
| **H6b：调用方 deadline 与 RTSP release 测试通过；后台资源另见 H6c** | [拒绝重定向](tools/camera_watch/api_client.py#L150-L164)不变；[分段截止与 socket timeout](tools/camera_watch/api_client.py#L242-L299)和 worker 限时等待已接线。[慢速读取、阻塞连接/头、调用方提前结束](tests/test_vision_calibrate.py#L1147-L1262)均通过；[捕获释放及清缓冲](tools/camera_watch/camera_watch.py#L1781-L1904)覆盖初开失败、重连、正常/异常退出；[原生 fd 替身](tests/test_vision_camera_watch.py#L1646-L1730)通过。未接真实 Win32 FFmpeg 后端，不能证明所有第三方本机诊断渠道行为。 |
| **H7b：闭合** | [比较逻辑](tools/camera_watch/roi_store.py#L357-L408)在锁内重读快照，候选 history 与磁盘 history 追加原 current 后按 `max_history` 截断的结果逐项比较。原伪造版本 1 的 ROI 探针现在抛 `ConfigWriteError`，且原子写替身零调用。[历史回归](tests/test_vision_roi_store.py#L445-L514)覆盖改写、遗漏和不正确截断，原倒退/跳跃和原子失败回归仍通过。 |

**此前核心几何探针重跑。** 同一 640×360 合成帧：横移 120 px `0.163308/large`，横移 60 px `0.081753/suspect`，纵移 43 px `0.058651/small`；原局部前景被 `insufficient_spatial_support` 拒绝；重复 +2°→原姿态共六个往返，床框的面积在旋转时约 0.270535，每次返回 0.250000。H5 代表帧索引、restart、redirect、参考相对路径由独立重跑既有 mock 回归验证。[更新契约](docs/camera-watch-contract.md#L121-L154)已同步固定 canonical、检测态空 ROI、小位移不写和重标定缓冲，[传输要求](docs/camera-watch-contract.md#L181-L184)与[历史要求](docs/camera-watch-contract.md#L93-L97)也已更新。

**本轮独立测试结果：** 四个视觉模块 `194 passed, 1 skipped in 5.19s`（Windows 当前权限不能创建 symlink）；全量按要求排除指定私有 YAML 用例，`670 passed, 8 skipped, 1 deselected, 1 xfailed, 1 warning in 82.06s`，警告为既有 Starlette/AnyIO 弃用；两个模块 `--help` 均退出 0。探针无真实 API/摄像头、无真实凭据；`git status` 未显示非私有范围外改动，既有私有状态码不变，没有读取私有文件内容。只改本报告。

**残余风险与提交门槛。** 修复 H3c、H6c、增加对应替身回归并重跑两套测试后再提交。固定视角、单写者限制仍适用；真实 IR 切换、重复纹理、活动前景、PTZ/视差、设备/后端读超时和实际隐私边界没有现场验证。应在支持 symlink 的受控环境跑对应回归；外部视觉 API 和本地参考留存均需要明确授权和访问管理。

---

## 第二轮复核（历史结论：当时仍阻塞）

原 H1、H2、H5 的复现已闭合；H3、H4、H6、H7 的原核心复现大多已关闭，但旁路仍允许输出未验证 ROI、在黑屏中重新购买标定、超出宣称的 API 时限或修改历史版本。不能仅依据新增测试通过认定可提交。以下为当前代码的放行要求；下方第一轮章节是历史证据，原行号对应第一轮快照。

### 当前阻塞与放行条件

| 项目 | 独立证据 | Release criteria |
|---|---|---|
| **H3b 非 canonical 回退仍宣称 ROI `VALID`** | [参考选择](tools/camera_watch/camera_watch.py#L1066-L1095)允许在 canonical 几何不可用时选额外参考，这用于检测合理；但 [small 分支](tools/camera_watch/camera_watch.py#L1383-L1398)清空 streak、设置 `VALID`、`uncertain=False` 并保留初始化时的床/门坐标。现有 [640×360 canonical / 640×480 alternate 回归](tests/test_vision_camera_watch.py#L639-L659)甚至断言带回 canonical `BED`，虽未证明映射。等比例但换姿态的额外参考有相同问题。仅配置 SHA 不匹配的模式会清空 ROI，不能覆盖这个已加载匹配 canonical 的分支。 | 辅助参考可报告检测结论，但不要验证当前 ROI。未通过 canonical 几何或已明确配准时，输出 null 可用 ROI、保留不确定/未验证状态，或提供明确且保守的 `roi_valid=false` 约束；不能让未知姿态复位到 `VALID` 并给出可用坐标。测试纵横比不匹配与不同姿态、低纹理/昼夜情况下的回退。 |
| **H4b 质量门槛不约束重试触发：黑屏可用旧样本重新标定** | [采集](tools/camera_watch/camera_watch.py#L1102-L1128)拒绝不合格帧但保留缓冲；[自动逻辑](tools/camera_watch/camera_watch.py#L1271-L1294)忽略采集返回值，冷却到期只看旧缓冲数量。独立探针：三份合格的新姿态样本，一次 fake 返回 `PENDING`；时钟拨到 300 秒，下一个输入为全黑，仍 `calibration_attempted=true`，调用累计 **1→2**。第二次若返回 `accepted/saved` 将在未确认当前姿态时更新。现有 [黑屏测试](tests/test_vision_camera_watch.py#L772-L802)只在缓冲尚不足时插入黑帧。 | 只有最新采样健康且能确认与新鲜缓冲为同一姿态时才能触发，包括冷却后的重试；不合格帧不得触发调用、尝试计数或写入。明确缓冲有效期及黑屏/断流后的分段规则。补“已就绪且到期时黑屏/冻结/断流；恢复同姿态/不同姿态”的 fake 成功与失败回归。 |
| **H6b 端到端超时仅在调用前后检查；捕获关闭不在脱敏边界内** | [chat](tools/camera_watch/api_client.py#L326-L370)分配剩余时间给 transport，返回后才再查 deadline；[实际 transport](tools/camera_watch/api_client.py#L163-L225)用阻塞 urllib 的 I/O 超时，连接、头和多段读取不共享可中断的硬截止，`response.read` 循环内甚至没有 deadline 检查。慢响应可在超时后才释放 watcher，且错误回退只能发生在调用退出后。[现 budget 测试](tests/test_vision_calibrate.py#L1100-L1132)使用主动返回的 fake transport。[RTSP 关闭](tools/camera_watch/camera_watch.py#L1747-L1795)集中和重连路径都直接 `capture.release()`，不在 open/read 的 fd 2 保护内；现有[原生日志测试](tests/test_vision_camera_watch.py#L1381-L1410)仅覆盖 open/read，没有验证关闭阶段（静态缺口，不声称真实后端已泄露）。 | 继续禁重定向，用可执行整个请求硬 deadline 的 transport（包括头、分段正文和重试），或者明确收敛为 I/O 超时并证明慢响应不会卡死实时循环；fake 时钟/数据源应验证在超时处停止读取而不是事后抛错。将网络捕获的 open/read/release 统一置于可验证的 native 脱敏边界，涵盖重连、失败、Ctrl-C；不知道后端是否能被隔离时禁止含凭据的模式。用虚构标记和底层替身验证。 |
| **H7b 整文件更新可改写历史内容** | [write_config](tools/camera_watch/roi_store.py#L369-L400)的递增、旧缓存和损坏检查存在，但旧 current 只检查版本号是否在 history；没有检查条目内容，也允许删除仍应保留的其他历史。独立 probe 把磁盘读取和原子写入替换为内存 fake：原 v1 bed `[.25,.25,.75,.75]`，候选 v2 历史中的 v1 bed `[.10,.25,.60,.75]`，**被接受并准备写入**；rollback 将不再恢复真实 v1。 | 要求候选 history 与当前磁盘快照按上限追加旧 current 后完全一致（只允许规定的截断），或去掉已有文件的公开整文替换路径。补伪造相同版本条目、遗漏仍应保留历史、保留上限和失败后原字节回归。 |

### 原问题复核

| 原编号 | 结果与证据 |
|---|---|
| **H1 闭合** | [统一分析网格](tools/camera_watch/camera_watch.py#L219-L254)按参考分析分辨率对齐相同纵横比，超容差纵横比不做几何；[公式](tools/camera_watch/camera_watch.py#L565-L569)使用像素对角线。复跑第一轮 640×360 三个探针：120 px 横移 **0.163308/large**，60 px 横移 **0.081753/suspect**，43 px 纵移 **0.058651/small**，分别贴近 0.163420、0.081710、0.058559。相同比例缩放不等于裁剪识别：等比例数字裁切可表现为实际有效视角变化。 |
| **H2 闭合** | [背景掩码与唯一匹配](tools/camera_watch/camera_watch.py#L257-L282)、[公共内点](tools/camera_watch/camera_watch.py#L386-L511)、[跨度、3×3 覆盖、中心/角/ROI 一致性](tools/camera_watch/camera_watch.py#L588-L676)落实，[矩阵校验](tools/camera_watch/models.py#L190-L236)拒绝奇异、镜像、极点。原 260×180 移动纹理块实测 `reliable=False/insufficient_spatial_support`。新增[局部前景、周期纹理和强透视回归](tests/test_vision_camera_watch.py#L306-L429)。公共内点占所有匹配的比例确实参与门禁，`affine_inlier_ratio` 本身是相对 H 内点的诊断值；背景掩码配置 margin 实际仍用固定 0.01，属非阻塞参数接线问题。 |
| **H3 原漂移/重启闭合，见 H3b** | [投影](tools/camera_watch/camera_watch.py#L1318-L1345)每次从不变的 canonical 矩形出发，不落盘、不重锚。独立 +2°→原姿态六次：交替面积 **0.270535 / 0.250000**，第六次返回仍为 0.250000（原 0.6017）。[同哈希重启/旧参考](tests/test_vision_camera_watch.py#L604-L636)回归通过。 |
| **H4 原成功风暴闭合，见 H4b** | 四 `BASE` + 三相同大位移帧，实测三次 `INVALID/waiting_for_frames`，fake 调用为 **0**（原累计 15）。有[合格新姿态才调用、黑/冻、`--once`、重新回 canonical、成功后保留冷却测试](tests/test_vision_camera_watch.py#L730-L931)，[成功处理](tools/camera_watch/camera_watch.py#L1243-L1248)清缓冲但保留 `_last_attempt`。 |
| **H5 闭合** | [观察索引映射和物理帧](tools/camera_watch/calibrate.py#L780-L846)、[保存代表帧](tools/camera_watch/calibrate.py#L918-L924)、[内存参考](tools/camera_watch/camera_watch.py#L1214-L1235)使用统一的原索引。真实磁盘临时测试验证帧 0 失败，帧 1/2 成功的索引及图像/光照；[标定回归](tests/test_vision_calibrate.py#L717-L768)与[内存回归](tests/test_vision_camera_watch.py#L932-L967)均通过。 |
| **H6 原 redirect/参数回显闭合，见 H6b** | [拒绝重定向、非 2xx 不读正文、读失败归类](tools/camera_watch/api_client.py#L146-L225)，[无回显 CLI 与 fd 2](tools/camera_watch/camera_watch.py#L1530-L1568)，[底层 fake 运输测试](tests/test_vision_calibrate.py#L1018-L1099)和[原生日志替身](tests/test_vision_camera_watch.py#L1381-L1410)通过。 |
| **H7 原相对目录/损坏覆盖闭合，见 H7b** | [相对根 containment](tools/camera_watch/roi_store.py#L279-L310)和[保存前重查](tools/camera_watch/roi_store.py#L599-L614)防止常规相对逃逸；[写入口](tools/camera_watch/roi_store.py#L346-L388)重读磁盘并拒绝坏快照/倒退/间隙。原子失败、父目录逃逸与版本保护回归通过；Windows 不允许创建链接，真实 symlink 分支未执行。显式绝对路径仍是受信操作员输入；没有承诺抵御本地可并发更换目录组件的进程。 |

**M/L 与设计。** M1 不确定帧打断 streak；M2 拒绝非有限冷却/无 store 的持久标定并选最近帧；M3 模型输出拒绝重复 JSON key、限制解码，读阶段可重试（预算剩 H6b）；M4 移除小幅持久化、清理失败后能安全确认未引用的图像；M5 单写者限制保留；M6 格栅尺寸、输入读取和断流/本地视频路径已改进，底层硬件读超时仍由 OpenCV 后端决定；M7 样本近重复拒绝及 canonical 优先已改进，实际跨光照性能未验证；L1 时间、坐标、帮助和文档改进。接受 `--dry-run` `pending/2`，启用 auto 后仅凭可靠 canonical 小位移恢复，额外昼夜参考仅检测，小位移不持久化；保守固定 canonical 取代滚动参考，以避免漂移。应把已经达成的固定 canonical 行为同步到[原契约](docs/camera-watch-contract.md#L128-L136)，该处仍要求接受 warp 后更新参考；这属于文档同步，而非恢复旧滚动方案。

**最终测试数字。** 四个视觉用例 `181 passed, 1 skipped in 4.02s`；跳过说明为 Windows 当前权限不能创建 symlink。全量（按原命令排除指定私有 YAML 用例）`657 passed, 8 skipped, 1 deselected, 1 xfailed, 1 warning in 75.49s`；两个 `--help` 均退出 0。重跑探针仅用 RAM 的合成图、fake 时钟/标定/store；没有真实 API、摄像头或凭据。只编辑本报告，无代码、依赖或配置改动。

**残余风险。** 放行前修复 H3b/H4b/H6b/H7b、覆盖相应回归并重跑两套测试。即使通过，仍是单进程单 writer、固定视角原型；大面积前景、PTZ/景深、照明切换、重复纹理以及高置信一致但错误的模型输出仍不能靠合成测试排除。需现场验证，且启用发送人物参考图片前应取得授权、确定保留策略；本地符号链接真实分支应在允许创建链接的测试环境验证。不要直接用于 NAS 事件。

---

## 第一轮基线（保留原证据）

## 结论：阻塞，不建议按当前实现提交为可用原型

两组 pytest 和两个模块的 `--help` 均通过，但尚不能保证「只在可靠的背景位移上更新 ROI」「只用新姿态的可用帧自动覆盖标定」和「凭据不会出现在输出或被转发」。已离线复现错误 warp、可逆运动引发的面积漂移、错配代表帧，以及自动重标定连续成功却保存旧姿态并绕过冷却。以下 H 项应修复并回归后再提交；M/L 可明确记账后延期。审计以[本地契约](docs/camera-watch-contract.md#L103-L189)为准；未部署、未接真实摄像头和 API。

## H：阻塞项与 release criteria

| 项目 | 证据与离线复现 | 建议 / release criteria |
|---|---|---|
| **H1 平移实际不是像素中心位移 / 画面对角线** | [检测公式](tools/camera_watch/camera_watch.py#L305-L346)先分别除宽、高，再以 `√2` 归一化，只在正方形等特殊情况下等价于契约。用[既有合成纹理](tests/test_vision_camera_watch.py#L41-L63)（640×360）：横移 120 px 报 0.13250 / `suspect`，契约 0.16342 / `large`；横移 60 px 报 0.06632 / `small`，契约 0.08171 / `suspect`；纵移 43 px 则报 0.08459 / `suspect`，契约 0.05856 / `small`。[现有断言](tests/test_vision_camera_watch.py#L115-L121)还把错误公式固定下来。 | 在同一像素坐标系用 `hypot(dx,dy) / hypot(W,H)`；参考/当前分辨率不同时明确统一采样空间，不把同画面的分辨率变化当 zoom；不支持的裁切/纵横比变化应降为不可靠。回归应覆盖非正方形、横纵方向和小/大两个边界。 |
| **H2 可靠性门槛会把运动前景当相机，且验证的是另一套模型** | [特征匹配与两次拟合](tools/camera_watch/camera_watch.py#L205-L304)没有背景遮罩、唯一匹配/空间覆盖门槛；H 按自己的内点筛选，仿射按全部匹配独立拟合且仿射内点未使用，分类用仿射、warp 用 H。相机固定、640×360 恒定背景内只移动 260×180 纹理块 35 px：实测 789 内点、比率 0.995、`VALID/warp`，床框左边从 0.25 错移到 0.30471（超过写盘阈值）。[H 校验](tools/camera_watch/models.py#L172-L210)允许奇异矩阵、反射及齐次分母在 ROI 内变号；例如 `[[.5,0,0],[0,0,.5],[0,0,1]]` 通过矩阵验证，后续 bbox 只拒绝了其中一部分坏变换。 | 以分布足够广的一致背景特征拟合，排除床/门/运动区域或支持不足时拒绝自适应；使用共同内点并检查仿射与 H 在中心/角点/ROI 上一致，拒绝奇异、镜像、投影极点和不合理畸变。离线回归须覆盖局部运动前景、重复纹理、成对拟合不一致及退化 H，并断言不改 ROI、参考或版本；同时保留正常小位移能力。 |
| **H3 反复 warp 导致确定性漂移；外部参考可二次应用旧位移** | [每帧 bbox 变换和参考更新](tools/camera_watch/camera_watch.py#L818-L917)反复以扩大的轴对齐框作原始几何，且可靠 `small`（包含静止/估计噪声）即重新锚定参考，持久化阈值不限制内存累积。离线交替 `rotated(BASE,2°)` 与 `BASE`，初始床框 `[.25,.25,.75,.75]`，12 帧均 `VALID/small`，同姿态下床框面积 0.25 → 0.292（一次往返）→ 0.6017（六次）。[外部参考加载](tools/camera_watch/camera_watch.py#L1027-L1067)覆盖配置参考，未证明共用当前 ROI 坐标系；用初始参考重启，已持久化的床框 `[.30,.25,.80,.75]` 在未再移动的帧上被再 warp 到约 `[.35009,.24989,.85002,.75003]`。 | 从稳定原始四角/多边形投影，仅在对外输出时取 bbox；设置几何死区、质量门槛及累计变化重锚策略。配置的 canonical 参考与 ROI 同版本；额外亮度参考须配准到同姿态或仅作检测，不可直接驱动持久化。往返/静止抖动回归应证明有界误差；保存后重启（含显式旧参考、选择替代参考）不得重复变换。 |
| **H4 重标定使用旧姿态/黑帧，成功路径可绕过冷却** | [缓冲与状态分派](tools/camera_watch/camera_watch.py#L925-L952)先无条件入队，[尝试](tools/camera_watch/camera_watch.py#L617-L639)取全部缓冲，[成功路径](tools/camera_watch/camera_watch.py#L685-L701)清除尝试和时间，不清理旧姿态。固定 mock 时钟 0，先输入 4 个 `BASE`，再输入 3 次大移位（0.4w、0.3h），fake API 每帧返回同一高置信合法框；三次均 `VALID/recalibrated`、都保存旧 `BASE`，累计调用 5→10→15（同一时刻）；无需真实网络。黑帧同样会进缓冲：实测纹理参考对全黑为 `suspect`、SSIM≈0.00019；对黑参考则可长期 `VALID/hold`。 | 将失效与采集健康分开，黑屏/冻结/模糊不作为可重标定素材；按姿态划分缓冲，只使用失效后同一稳定姿态的足量合格帧；不足时等待，不调用/计费/记尝试；校验新参考确属当前姿态才提交。冷却应覆盖连续错误成功的循环；以 mock 验证移动、返回旧姿态、黑/冻、启动单帧、`--once`、成功后再触发都不会错误覆盖或形成调用风暴。 |
| **H5 一次部分 API/解析失败后会保存错代表帧** | [标定流程](tools/camera_watch/calibrate.py#L654-L695)对成功观察紧凑编号，[存储](tools/camera_watch/calibrate.py#L767-L773)和[监测内存更新](tools/camera_watch/camera_watch.py#L666-L683)却按原帧列表解释。离线 fake API：帧 0 黑屏、响应无效；帧 1、2 响应一致且置信度高；返回 `accepted`、`representative_index=0`，实际保存帧 0 的像素与标为 rejected 的照明，而 ROI 来自帧 1。SHA 仅证明保存的是该错误文件。 | 保持成功观察到原始帧索引的映射，保存与内存使用同一代表帧。回归用不同像素与 lighting，在前/中间帧分别模拟 API 超时和非法 JSON；断言 ROI、返回索引、磁盘图像 SHA / 解码结果、watcher 新参考都一致。 |
| **H6 API 重定向可能转发 Authorization；RTSP 日志脱敏不完整** | [默认 transport](tools/camera_watch/api_client.py#L144-L162)用 urllib 默认重定向处理，初始 [HTTPS 检查](tools/camera_watch/api_client.py#L208-L225)不覆盖重定向；[Authorization](tools/camera_watch/api_client.py#L262-L279)是会被默认 301/302/303 POST→GET 重定向保留的常规头，目标可换域或降为 HTTP。此为静态审查，未发请求。[watch CLI](tools/camera_watch/camera_watch.py#L970-L979)转发原始 argparse 错误字符串（未知参数可被原样回显）；[捕获](tools/camera_watch/camera_watch.py#L1122-L1136)把原始 URL 交给 OpenCV，应用仅在构造成功结果时脱敏 `source`，未隔离 native stderr。现有[测试](tests/test_vision_camera_watch.py#L654-L675)替换了整个捕获路径。 | 默认拒绝 API 重定向，或逐跳验证 HTTPS、同源且不得把凭据转发到其他源；mock 底层 transport，检查换域/降级被阻断。CLI 解析错误只输出固定安全文案；控制或安全隔离原生后端诊断，无法保证脱敏时禁止含凭据的输入模式。用虚构标记和 fake 后端捕获 stdout/stderr 回归打开、读取、参数错误路径；不得使用真实凭据。 |
| **H7 存储写入绕过路径边界与损坏保护** | [目录解析](tools/camera_watch/roi_store.py#L255-L272)对 JSON 中相对 `reference_dir` 只做拼接，与[相对参考文件读取](tools/camera_watch/roi_store.py#L446-L462)不同；[mkdir/写入](tools/camera_watch/roi_store.py#L509-L526)会跟随相对父目录或 symlink/junction，干净帧会被写到约定根外。另 [write_config](tools/camera_watch/roi_store.py#L303-L313)只校验候选文档，不读取已存在文件，可直接覆盖损坏 JSON 或倒退版本；[缓存](tools/camera_watch/roi_store.py#L232-L240)让已加载实例在配置外改/损坏后也可能覆盖。[相关现有测试](tests/test_vision_roi_store.py#L231-L235)仅向不存在的文件提交非法候选，未证明上述不变量。可用临时目录中的相对目录和损坏哨兵设计回归，无需访问任何真实配置。 | 统一读写对相对路径做解析后 containment 校验；显式绝对目录作为受信配置并明确边界，symlink/junction 不应默默绕过。保护所有写入口：验证磁盘快照，锁内拒绝损坏/过期/倒退，或收窄公开整文件替换接口到显式修复模式；测试此前各路径与 `os.replace` 失败均保留旧配置字节。 |

## M / L：非阻塞改进

| 项目 | 位置 / 复现或检查 | 建议 |
|---|---|---|
| **M1 `SUSPECT` 中间夹不确定帧仍会累计** | [状态逻辑](tools/camera_watch/camera_watch.py#L948-L966)：注入 `suspect, inconclusive, suspect, inconclusive, suspect` 可达 `INVALID`；可靠 `small` 会重置。 | 明确“连续”是指连续采样还是连续有结论的采样；建议不确定帧打断或对可疑计数加时限，加入间隔/恢复测试。 |
| **M2 冷却和输入组合可失效，监测有无效模式** | [校验](tools/camera_watch/camera_watch.py#L394-L413)、[冷却](tools/camera_watch/camera_watch.py#L729-L754)、[CLI](tools/camera_watch/camera_watch.py#L1076-L1118)：非有限 cooldown 可绕过比较；没 `--store` 的 `--auto-calibrate` 无法保存，长期退到 PENDING；`min_consensus` 可以大于 `max_frames` 或实际缓冲；当 `max_frames` 设得较小时标定优先取缓冲的旧帧（[截断](tools/camera_watch/calibrate.py#L643-L648)）。达到最大次数时首个结果还可能报告 `calibration_attempted=true` 但未调用。 | 启动校验 finite、限值、模式组合，拒绝无 store 的持久标定。明确 `--once` 的数据要求，优先取新姿态最新的合格帧；对尝试数和输出动作加边界回归。 |
| **M3 运输层实际超时/重试和解析还有缺口** | [HTTP 读取](tools/camera_watch/api_client.py#L144-L190)的 `response.read` 在超时/传输异常包装之外，错误体也被额外读 64 KiB；超时是 I/O 超时而非端到端预算。假响应 `.read()` 抛超时不会走 [chat 重试分支](tools/camera_watch/api_client.py#L273-L304)。[输出提取](tools/camera_watch/calibrate.py#L282-L374)反复从每个左花括号尝试解码，且重复 key、嵌套/巨大整数可造成歧义或非协议错误；普通坐标越界/NaN 已拒绝。 | 全请求共享截止时间，归类读阶段错误，非成功响应不读不需要的正文；限制扫描次数/嵌套/数值规模并拒重复 key。追加 fake `urlopen` / fake response 测试，不要只测 FakeTransport。既有默认 token 600、响应约 1 MiB、8 MiB 图片上限应保留。 |
| **M4 失败状态与本地残留** | [warp 保存失败](tools/camera_watch/camera_watch.py#L848-L905)标 `warp_not_saved` 并有 error，但 state 已 `VALID` 且新 ROI/参考已在内存，重启则仍用旧版本；[标定保存](tools/camera_watch/calibrate.py#L767-L801)先存干净帧，再写配置；失败会留孤儿，测试[明确允许](tests/test_vision_calibrate.py#L635-L650)。 | 明确区分内存有效与持久化失败，给调用方显著状态；仅安全清理本次新建的未引用图片或定期回收，保护权限、保留期与备份。history 上限不限制图片总量。 |
| **M5 同一路径多个 writer 不受保护** | [实例锁与缓存](tools/camera_watch/roi_store.py#L184-L195)是每实例 `RLock`；两个实例先读同一版本、再依次保存都能生成同一个后续版本，后写者覆盖历史。README [已声明单进程限制](tools/camera_watch/README.md#L208-L216)，但监测进程和人工 CLI 同时开启很自然。 | 明确要求停止 watcher 再操作同一 store；若开放并行，至少使用按路径进程间锁并在锁内重读/校验版本。原子替换不等于并发事务；对 POSIX 掉电耐久性有要求时补目录同步。 |
| **M6 异常输入与源读取健康** | [格栅画法](tools/camera_watch/calibrate.py#L145-L185)允许只有 2×2 像素的图像绘制 8×8 网格，标签会重叠；[文件加载](tools/camera_watch/calibrate.py#L226-L239)在 API 图片大小上限前整读、解码。监测[结束条件](tools/camera_watch/camera_watch.py#L1126-L1146)把持续模式首次/途中读取失败当正常结束 0；未区分 RTSP 断流与文件 EOF。 | 限制像素/输入字节与网格最小单元像素；持续流中暴露断流状态和退出码，并设有界读取/重连；补 fake 捕获空流/断流与短本地合成视频的端到端 smoke test。 |
| **M7 多参考与置信度不能替代数据质量** | [选择](tools/camera_watch/camera_watch.py#L568-L593)符合可靠几何优先、否则最高 SSIM 的排序，但错误姿态的参考可遮蔽异常，或因黑参考匹配度高而掩盖黑屏。[共识](tools/camera_watch/calibrate.py#L420-L466)正确检查所有配对的床/门 IoU 和最低/平均置信度，但重复相同帧也能投票，且模型置信度未校准。现有[光照测试](tests/test_vision_camera_watch.py#L176-L181)只证明增亮后 SSIM 仍高，不验证几何可靠且 SSIM 低；未验证真正的日夜/红外切换和重复纹理。 | 在 H2–H4 门槛外，把同一姿态且不同有效时刻作为共识采样前提；添加模拟红外、遮挡、亮度剧变、周期纹理/几乎全黑的覆盖；在真实部署前用授权样本验证误报率与模型阈值。 |
| **L1 文档、模型边界细节** | [dry-run docstring](tools/camera_watch/calibrate.py#L731-L754)称 API 可能被调用，实际不调用；dry-run [只构造配置不验证 API 参数或读取已有 store](tools/camera_watch/calibrate.py#L880-L906)，与 [README](tools/camera_watch/README.md#L162-L165)的“校验配置结构”不完全一致。[README](tools/camera_watch/README.md#L134-L134)的“不重试 4xx”与 408/429 例外冲突；[全量示例](tools/camera_watch/README.md#L193-L204)未排除私有用例。[时间/参考字节验证](tools/camera_watch/roi_store.py#L92-L100)未校验时间形态，[PNG bytes](tools/camera_watch/roi_store.py#L499-L504)仅检查非空；`NormalizedRoi` [直接构造](tools/camera_watch/models.py#L44-L77)跳过 `from_any` 范围校验。 | 对齐 README、docstring、`--help` 与实际校验范围；修正全量命令及 Windows 通配说明。对直接构造、时间和传入参考图字节补验证，补 SHA 不匹配与 rollback 后读图测试。 |

## 对实现者所列歧义的判定

| 歧义 | 判定 |
|---|---|
| `calibrate --dry-run` 返回 `pending`/2，不调 API、不写 | **不阻塞**，表示没有标定结果；只需消除上述文档/校验范围差异。 |
| 仅几何不可靠且 SSIM < 0.55 时，由 SSIM 升级可疑 | **不阻塞**，符合辅助定位；黑屏/冻结的独立状态与缓冲质量仍须处理（H4）。 |
| 禁用自动重标定时 `INVALID` 不自行恢复 | **不阻塞**，保守且文档化；应保留人工重标定/重启的明确操作契约，不静默继续用旧 ROI。 |
| 平移按中心位移/画面对角线归一化 | 定义本身**不阻塞**，实现偏离定义（H1）。 |
| 帧数不足仍进入 `PENDING` 并消耗首次尝试 | 进入 `PENDING` **不阻塞**；消费尝试/API 不合理。现有默认流程是先对每帧请求，后判断观察不足；在 `--once` 或只允许一次尝试时可费用已发生却不可能达成共识。纳入 H4 的 release criteria。 |
| 重标定后只保留新参考，不保留旧的昼夜参考 | **不阻塞**。清除旧姿态比保留未配准的参考更安全；限制是暂时失去昼夜覆盖，需提供显式补采/配准流程（H3、M7）。 |

## 测试、范围与隔离

- 按要求运行四个 [模型](tests/test_vision_models.py)、[存储](tests/test_vision_roi_store.py)、[标定](tests/test_vision_calibrate.py)、[监测](tests/test_vision_camera_watch.py)模块：`126 passed in 1.55s`，退出 0。
- 按指定 deselect 运行全量：`602 passed, 7 skipped, 1 deselected, 1 xfailed, 1 warning in 76.61s`，退出 0；警告为 Starlette TestClient 对 AnyIO 别名的弃用。两次使用 `-p no:cacheprovider`，禁用 `.pyc` 生成。
- `python -m tools.camera_watch.calibrate --help` 和 `python -m tools.camera_watch.camera_watch --help` 均退出 0；只验证入口、参数和帮助，无 API 请求。离线探针仅使用内存合成帧、固定时钟、fake API/store；视觉测试的 API、捕获替身见[标定测试](tests/test_vision_calibrate.py#L79-L107)、[监测测试](tests/test_vision_camera_watch.py#L568-L576)和[捕获替身](tests/test_vision_camera_watch.py#L629-L659)。
- [原型依赖](tools/camera_watch/requirements.txt#L1-L5)和[开发依赖](requirements-dev.txt#L10-L14)仅为本地/开发新增 numpy、opencv-python-headless。`git status --porcelain` 对根运行时依赖、NAS 代码、部署文件和既有测试未报非私有改动；除审计报告，非私有改动均是原型目录、包初始化文件、视觉测试、契约和开发依赖。私有路径只比较状态码，不读或展示内容：审计写报告前已存在一条 ` M` 和一条 `??`，审计不改变这些条目。

## 残余风险和提交门槛

H1–H7 的回归必须覆盖对应离线场景，并重跑上述两组 pytest、两个帮助入口和范围检查。修复后仍是单机、单写者、固定视角原型：同平面假设无法覆盖所有视差和深度变化，无纹理/重复纹理只能保守弃权；昼夜、运动模糊、被褥遮挡和真实相机调焦未有现场证据；模型可能对多个有效帧输出一致但语义错误的 ROI。参考图可能包含人像，本地保存和将叠加图发送给所配服务仍需要明确授权、留存策略和权限控制。未验证现场误报/漏报和隐私边界前，不应用此状态直接触发 NAS 事件。
