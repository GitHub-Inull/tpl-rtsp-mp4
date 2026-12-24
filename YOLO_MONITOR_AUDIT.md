# YOLO 监控、标定、事件与 NAS Web 集成：独立审计

## 最终稳定快照：可提交为本地原型

最终工作树把租约身份改为端到端的不透明字符串。**代码复核、独立探针和完整回归均已通过，未发现本地原型提交阻塞。** 原型限定为单 NAS Web 进程、单 YOLO 服务写入实例；不是现场部署验收。以下历史章节保留旧实现的实证，不能视为现版结论。只更新本报告；未读、打印或修改指定私有文件，未执行 Git 写操作，未使用真实摄像头、API、Key 或外部网络。原有全量测试使用的合成本机回环不外联。

### 关键复核

- **H2 / H2-R — 关闭。** [随机实例世代与格式](<tools/yolo_monitor/service.py#L75-L87>)、[租约创建](<tools/yolo_monitor/service.py#L566-L578>)、[保存查找](<tools/yolo_monitor/service.py#L1542-L1591>) 将旧实例 ID 排除在消费逻辑之前。租约 `lease:<24位十六进制 epoch>:<seq>`，普通帧 `lease:<epoch>:frame:<n>`；[`/status` 字段](<tools/yolo_monitor/service.py#L1745-L1757>) `lease_epoch` / `service_instance_id` 一致。最终独立探针使用两个真实 NAS 登录会话、两次实际 YOLO ASGI 实例化、同一标定目录和不同的合成 JPEG：同一源帧两个租约不同，缺失/整数/普通 frame ID 在 NAS **422 且不转发**；过期且仍可识别为 **410**，过龄再租与断流后旧租约/再租 **409**；来新帧恢复。重启后 Bob 先持有新租约，Alice 的旧租约 **409** 且 current 未动，Bob 的租约未被消费；Bob 随后 **200**、持久化 JPEG 与所抓原图逐字节相同，重复保存 **409**。有界状态淘汰后过期项允许作为未知返回 409，UI 对两者走重新抓取。专项同时重跑了[真实 NAS→YOLO 回归](<tests/test_yolo_web_integration.py#L95-L313>) 与断流恢复；前几轮原图精确绑定、pending 审批 ID CAS、参考帧完整性和自动世代校验均未回归。
- **Web/UI — 通过离线状态验收。** [NAS header 和格式验证](<app/web.py#L3032-L3080>) 区分两种 `X-Yolo-Frame-Id`，lease/stale/TTL 有单独约束，POST manual [只转发字符串](<app/web.py#L3218-L3246>)；[前端保存](<static/app.js#L3019-L3035>) 不对 frame ID 做 `Number`/`parseInt`，`Number` 仅见于 TTL、计时/token 或采集世代等计数用途。重跑实际 JS 的 Node 假 DOM 测试；静态对照 [epoch 检查](<static/app.js#L2288-L2310>)、[`img.load` 身份检查](<static/app.js#L2738-L2772>) 与 [pending 确认](<static/app.js#L3054-L3081>)：图片加载前只处于 loading，旧/错误 load、过期、409/410 或新实例状态不会自动使用新帧，pending 要加载对应参考图才可确认。合成 DOM 测试不代替真实浏览器操作验收。认证、CSRF、私有缓存、Token 不出浏览器、公开 Compose 环境注入与 NAS 无模型依赖仍通过回归。
- **M1 / M1-R — 关闭。** [单进程锁表](<app/web.py#L2493-L2559>) 在等待 acquire 前计入引用，只在最后一个 holder/waiter 退出后释放注册项。独立压力实证见前一轮：**261 个同时使用的键**下真实同键双 ASGI 请求均 200，只产生一行、一张缩略图、一次实际文件写入和一条业务审计，释放后锁表为空；稳定快照复跑该范围的注册表/双 ASGI 测试。真正不同内容仍可更新，旧发送端兼容，设备重放不覆盖人工 caption，`event_types` 枚举、入库、raw JSON 和读取都通过。
- **H1 / H3 / H4 / M2 — 无回归。** 实际 YOLO 序列化→实际 NAS ASGI/SQLite 的短事件（含单帧）入库、不带缺失/失败/空 caption、峰值 JPEG 上限；正常 caption/NAS/自动 Vision 与采集隔离、有界队列及断流结算；虚构原生后端 fd 2 隔离、无超时回退关闭、CLI Token 检查；重转述 revision/描述 CAS、失败保留描述等既有用例本轮都重跑。历史独立的合成 MP4 / OpenCV 选段探针见下文；不将其当作现场 HEVC 兼容性保证。

### 最终数字与部署门槛

- YOLO 专项 **171 passed**（24.74 s），无跳过。
- 全量排除既有私有 YAML 用例：**896 passed / 8 skipped / 1 deselected / 1 xfailed**（141.96 s，与交接数字一致）。7 项为未设置 `RTSP_TEST_DIR`，1 项为 Windows symlink 权限；xfail 为既有 HEVC B 帧 HLS copy 转场偏移。两次运行均只有 1 条既有 Starlette/AnyIO 弃用警告。
- `node --check static/app.js`、`compileall`（临时字节码，`app`、`tools/yolo_monitor`、`tools/camera_watch`、`tests`）及两个 `--help`（`python -m tools.yolo_monitor`、`python -m tools.yolo_monitor.app`）均实跑通过，未启动服务。
- **M3-R–M6-R 仍是部署风险而非此原型提交阻塞**：有界尽力停机与内存队列丢失、原生 stderr 在异常重叠生命周期的边界；自动世代与参考图恢复/留存、单写者与数据权限；TLS、输出清理白名单、媒体大小/时限和临时落盘；实际 Debian/GTX 1050、YOLO 权重、真实 `/stream2`、主子码流时钟、真实短 clip、浏览器和 ≥24 小时负载未验证。人工核准、默认关闭自动重标、外部影像用途授权及留存策略、私有 TrueNAS 环境变量由部署者办理。试用时不应运行多个共享锁语义的 NAS Web 进程。

---

## 历史快照：整数租约的重启边界曾阻塞

第三轮两个反例已修复：断流/过龄缓存不可重新租用，256+ 同时活跃事件键下不会分裂同键锁；慢解码后才启用手动画框。**剩余一个已实证的本地原型阻塞：YOLO 进程重启后租约 ID 从头计数，新租约可以与仍打开页面中的旧租约同 ID；旧页面的保存因此可应用新帧，而不是拒绝。** 这是人工确认绑定问题，不等同于可接受的“进程重启丢失内存队列”。在该问题关闭之前不建议按契约提交。只更新报告；未读/打印指定私有文件，不改代码/测试/配置/依赖，不执行 Git 写操作，无真实摄像头、API、Key 或外部网络。

### H2-R · 断流、帧龄和同源多租约通过；重启边界失败

- **已通过，独立 ASGI 探针**：请求真实 NAS 登录/CSRF 与 NAS→YOLO 代理、真实 YOLO Bearer 与标定存储。对同一源图像请求两次得到不同 ID；推进 **10 张**不同帧，两张旧租约可独立保存，持久化参考 JPEG 字节完全等于原画框帧按生产参数编码的结果。缺 ID **422**、消费后 **409**、默认帧龄阈值超过 5 s 后租用 **409**、断流清理后旧保存及再租用 **409**、收到新帧恢复租用、超期旧租约返回 **410**。[清理与状态](<tools/yolo_monitor/service.py#L884-L898>)、[新租约准入](<tools/yolo_monitor/service.py#L1844-L1905>) 与 [两端 ASGI 回归](<tests/test_yolo_web_integration.py#L266-L373>) 相符；普通/pending 预览仍不建立租约。长期未查询或被有界 tombstone 清理的过期 ID 可以作为未知被拒绝（409），不保证无限保留过期状态。
- **新反例（实际 ASGI 与持久化字节实证）**：NAS 客户端会话保持有效，A 从 YOLO 实例一抓取合成帧 A，获得其首个租约并停留在编辑；停止实例一，启动实例二并保持同一标定目录，抓取视觉不同的合成帧 B 得到实例二的首个租约。两个 ID 实测相等。将 A 留存的旧 ID 通过 NAS 保存，得到 **200**，current 保存 JPEG 恰等于 **B**，而不是 A。本次用同一真实 NAS 会话在两个时点模拟两个租用动作；当前传输/服务不含租约持有者字段，因此这里不依赖账号权限问题，也可由另一已授权编辑界面触发。探针用两个实际 `create_app()` 服务实例切换进程内 transport，不是假写 DB。浏览器错过短重启的 UI status 间隔时可进入该场景。
- **根因和验收**：[实例初始化](<tools/yolo_monitor/service.py#L446-L451>) 把 `_lease_sequence` 和采集世代初始化为 0，[创建租约](<tools/yolo_monitor/service.py#L542-L567>) 只用进程内序号，[保存查找](<tools/yolo_monitor/service.py#L1532-L1567>) 只比较本实例中查到的同号租约与本实例世代；旧浏览器请求未携带不可跨实例复用的身份。让租约 ID 包含随机进程身份或直接使用不可复用的 opaque ID，并端到端保持字符串无精度丢失（或采用有充分随机空间且前端精确的数值协议）。以真实 ASGI 跨实例回归：旧租约必须 409/410 且不能消费 B 的有效租约，B 用原 ID/身份仍可保存 B。可把实例身份用于 UI 断流提示，但**不能只靠 UI 轮询**修复。

- **随后修复的独立探针已通过，完整回归待稳定快照**：更新后，随机实例世代进入 opaque `frame_id`，NAS 保留字符串而不是数值转换。以两个真正独立的 NAS 登录会话、两个实际 YOLO ASGI 实例及同一标定目录重跑：A 的旧 ID 与 B 的新 ID 不同，A 被拒且 current 未变，B 的新租约没有被消费；B 成功保存的 JPEG 与其新帧逐字节相同，再提交返回 409。所测为工作树正在收敛的实现，待两端测试同时稳定后更新最终放行结论。

### M1-R · 关闭（原型单 Web 进程）

[锁表](<app/web.py#L2488-L2554>) 在 registry guard 内为已取锁的 holder/waiter 增加引用，退出最后一个引用才清理。独立探针把第一个同键真实 ASGI 请求暂停在实际缩略图写入前，同时持有 **260** 个其他合法锁键，再启动第二个同键真实 ASGI 请求；观察 **261 项实际活跃键、同一对象 `in_use=2`**，放行后两请求 200、`created=true/false` 各一次，**一行、一次实际缩略图写入、一次业务审计，释放后 registry 为空**。真正不同内容更新和人工 caption 不可被旧上传覆盖仍有 [回归](<tests/test_yolo_web_events_retry.py#L110-L159>)。上限 256 是回收阈值，不是同时运行请求的硬拒绝线；多进程边界不在本地单进程保证内。

### UI 与其余契约

新版 [实际 JS 的 Node 假 DOM 测试](<tests/test_yolo_web_frontend_runtime.py#L69-L129>) 跑过慢解码、匹配 load、旧 token、帧 ID 不符、失败、过期与迟到 load；实际 [onload 条件](<static/app.js#L2695-L2739>) 与静态检查一致。`409/410` 和失联/世代变化转入失效提示；确认按钮仍要求当前 pending ID 与已加载参考图对应（[确认](<static/app.js#L3007-L3031>)）。这是可执行 UI 状态测试，不是浏览器样机；另见上面的服务重启错配。短事件序列化到真实 NAS ASGI/SQLite、`event_types`、caption 缺失失败与编辑保护、CAS、正常采集不受外部 I/O 阻塞、native fd 2 隔离、认证/CSRF/私有缓存、公开 compose 与 NAS 依赖隔离仍通过回归。M3-R–M6-R 仍是部署门槛：有界尽力停机及 native stderr 重叠、自动世代和参考图恢复/留存、TLS/代理及媒体预算、真实 `/stream2`／GPU／模型／持续运行与隐私验收；不宣称已完成真实部署。

### 最终轮数字

- 本轮收到的整数租约实现：专项 **167 passed**（24.66 s）。随后全量运行过程中，工作树的 Web `frame_id` 类型已切换为字符串，而已收集的部分测试仍发送整数；该次混合快照为 **885 passed / 7 failed / 8 skipped / 1 deselected / 1 xfailed**（149.76 s），**不是稳定修复版的最终数字**。等待修复落稳后重跑，不把交接的 892 当成本轮独立实测。
- `node --check static/app.js`、`compileall`（产物输出系统临时目录）与两个 CLI 帮助命令 `python -m tools.yolo_monitor --help`、`python -m tools.yolo_monitor.app --help` 均已实跑并通过，不启动服务。

---

## 第三轮历史结论：当时仍阻塞本地原型验收

两项上轮反例的**正常路径已修复**：持续采集时旧租约可保存原帧；普通并发重放只写一次缩略图、一次审计。但独立复核发现 **H2-R 尚可在断流后重租并应用过时帧；M1-R 在锁表回收时仍可能让同一个事件并发持有不同锁**。这两点不是 M3-R–M6-R 的部署债务，而是原提交条件在边界上的失败。建议修复并验收后提交；真实部署不在本轮授权范围内。

### H2-R · 正常冻结/保存通过，断流后的新租约不可靠（阻塞）

- **已通过**：我以独立的进程内输运保留原始 Bearer 与请求体，调用实际 NAS 登录/CSRF、实际 NAS Web 代理、实际 YOLO ASGI。先抓合成帧，再按 **0.2 s** 推进 **10 张**不同的合成帧，提交原租约返回 **200**；读取标定存储的参考 JPEG，字节完全等于原抓取帧按生产参考参数编码的结果，不是回退到最新帧。缺 ID **422**；已消费、未知、断流前持有的 ID 均 **409**；仍在租约表中的超时项 **410**。普通 current GET 与 pending（即使内部请求附 `lease_seconds`）均不建租约。内建 [NAS→YOLO 联测](<tests/test_yolo_web_integration.py#L95-L263>) 与 [服务级帧保留/数量 TTL 测试](<tests/test_yolo_service.py#L499-L640>) 也通过；退出清租约和 stopped 时拒新租约有覆盖。
- **新实证**：保留最后一张合成帧，将假时钟推进 **31 s**，标记 camera disconnected → 执行缺帧处理；旧租约先如期拒绝。相同 NAS session 再请求 `POST /api/yolo/preview/lease`，却返回 **200**、还是断流前的同一 frame ID；再提交返回 **200** 并将这张 31 s 旧帧写入 current 参考。原因：[gap 清理](<tools/yolo_monitor/service.py#L843-L877>) 递增世代并清 lease，不清最近帧；[重取租约](<tools/yolo_monitor/service.py#L1789-L1809>) 只检查缓存非空和 stop，没有核对 `camera_connected`、最近帧龄、采集时世代，却把旧缓存标为当前世代。无帧更新的卡流同样缺乏帧龄限制。已被定期 purge 的过期项表现为 409，仍在表中为 410；两者拒绝行为是安全的，但与一律 410 的说法不同。[配置的手动帧新鲜度](<tools/yolo_monitor/config.py#L42-L50>) 不应只留在配置中。
- **UI 审阅**：[轮询](<static/app.js#L2701-L2744>) 活跃租约时不替换源图，[保存](<static/app.js#L2866-L2889>) 只发租约 ID，不发 `latest_frame_id`；[pending 确认](<static/app.js#L2913-L2932>) 与 [图片 load](<static/app.js#L2650-L2672>) 核对已加载的提案 ID。单就连续画框时替换最新帧和 pending 的上轮缺口而言有实质改善。另有静态边界：[抓取代码](<static/app.js#L2411-L2424>) 设 `img.src` 后、实际 `load` 之前已调用 grant，[grant](<static/app.js#L2346-L2375>) 将 `yoloPreviewAvailable` 置真；`busy` 清除后 [pointerdown](<static/app.js#L2570-L2594>) 可在慢解码/上一张画面仍显示的窗口开始画新租约。没有真实浏览器实测，不把该窗口宣称为已现场复现。服务表直接以 capture `frame_id` 为键，同一采集帧重复抓取会换期/重发相同身份，也不能严格承诺不同用户的租约相互隔离。
- **关闭条件**：获取租约时仅接收当前采集世代且已连接、仍新鲜的帧，断流后的缓存只可标示为旧预览，不得新发编辑租约；新采集帧到来后恢复。对同一源帧的多次租用要有唯一编辑身份，或明确且可靠地禁止重复/替换活跃身份。UI 只在相应图片成功解码并显示后允许画框/保存，重新抓取、超期、断流或加载失败后应明确需要重新编辑。新增两端 ASGI 回归覆盖断流→重新抓取必须失败、收到第一张新帧后才能恢复，再加浏览器延迟加载/重新抓取测试。

### M1-R · 常态双 ASGI 并发通过，压力下同键互斥仍可分裂（阻塞）

- **已通过**：独立以两个 NAS ASGI 请求同步投递同一个合法事件，均成功、`created=true/false` 各一次，临时 SQLite 一行、实际 `_save_thumbnail_bytes` 调用一次、审计增加一次。随后同 ID 不同 metadata 照常更新，并未覆盖人工 caption；这也与 [双 ASGI 回归](<tests/test_yolo_web_events_retry.py#L190-L237>) / [人工 caption 重试测试](<tests/test_yolo_web_events_retry.py#L110-L159>) 一致。[ingest](<app/web.py#L2530-L2632>) 将文件、upsert、审计纳入单进程同键临界区。
- **新实证及位置**：[注册表](<app/web.py#L2488-L2520>) 取出锁对象后，先释放 registry guard 再 `with lock`。达到 256 个 key 后以 `not stale.locked()` 判定无人使用；未计已取到锁、等待进入临界区的使用者/等待者。独立使用仅控制调度的锁夹具，在 A 取锁对象、尚未 acquire 时填满 256 键，并令不同 ID 触发回收，再由 B 进入同一 ID；恢复 A 后实测 **A、B 同时持有该 ID 的两把不同锁**。这是锁组件实证，未宣称压力探针同时验证了两次 ASGI 文件写入；结合上轮相同临界区重叠导致两次写/审计的实证，不能保证正常多事件运行后的重试幂等。另，前 32 项若均被占用，配置上限不是严格上限。
- **关闭条件**：在 registry guard 内增加使用引用（含等待者），持有/等待时不回收，最后一个退出后安全删除；或采用固定有界的分片锁。通过饱和容量、已取锁未 acquire、等待者交接的确定性测试，确保相同事件只进一个临界区；保留普通双 ASGI、真更新与人工 caption 的通过行为。多 Web 进程的同键副作用仍是可明确说明的部署限制，当前原型验收按单进程。

### 既有主项及部署残余

- 复跑 [短事件入库和重放](<tests/test_yolo_integration.py>)，覆盖单帧、同秒、无/失败/空 caption、同 ID 一行；NAS `camera1` 与源 `camera2` 明确区分。峰值帧大小、事件类型枚举/旧发送端、pending ID/摘要/自动基线 CAS、重转述的版本 CAS 和保留新描述均未见回归。正常 caption、NAS/自动 Vision 与采集隔离，断流/停止结算及原生日志隔离持续通过专项；仍只证明 mock 原生后端、合成帧及临时 DB，不等于真实摄像头或网络验证。
- NAS 会话、CSRF、审计、私有缓存与严格预览状态码仍有测试；新增 lease POST 使用相同 session/CSRF 边界，不向浏览器发服务 Token。公开 Compose 仍只注入环境变量，NAS 运行时不引入 torch/ultralytics；指定私有文件未读取、打印、修改或内容对比。部署前仍保留下文第二轮 **M3-R–M6-R**：有界尽力停机/活动线程和 native stderr 重叠、单写者/自动世代和参考清理、传输/媒体资源/输出白名单、真实模型/GPU/摄像头与 UI/隐私验收。新批准的真实试用应采用受控内网传输与明确影像外发许可。

### 第三轮复核数字

| 检查 | 独立结果 |
|---|---|
| `.venv` `tests/test_yolo_*.py` | **155 passed**（13.64 s），1 个既有 Starlette/AnyIO 弃用警告。 |
| `.venv` 全量，排除指定私有 YAML 用例 | **880 passed / 8 skipped / 1 deselected / 1 xfailed**（100.13 s），1 个既有 Starlette/AnyIO 弃用警告。7 项未设置 `RTSP_TEST_DIR`，1 项 Windows 无 symlink 权限；xfail 仍是已有 HEVC B 帧 HLS copy 转场偏移。 |
| `node --check static/app.js`；`compileall` | **通过**。编译目录为 `app`、`tools/yolo_monitor`、`tools/camera_watch`、`tests`；产物仅在已自动清理的系统临时目录。 |
| 两个 `--help` | `python -m tools.yolo_monitor --help` 与 `python -m tools.yolo_monitor.app --help` **均通过**，未启动服务。 |

**发布门槛**：先关闭本轮 H2-R 和 M1-R、复跑 ASGI/SQLite 探针和既有回归，再由 lead 审核公开变更。内网试用门槛另见下文，不以假模型或合成媒体的绿测宣称已完成。只更新本报告；本轮未使用真实摄像头、API、Key 或外部网络，完整回归中的本机回环只服务合成夹具。

---

## 第二轮历史快照（以下行号据当时版本，结论以第三轮为准）

### 当时结论：仍阻塞，不建议按契约提交为本地原型

上轮的短事件 422、API 提案错配、外部 I/O 阻塞采集、普通 OpenCV 操作缺少日志隔离、事件类型丢失、重转述覆盖新描述，均已有实质修复。**剩下两个提交门槛：手动标定没有绑定用户画框所用的帧；并发重放同一事件仍会写第二张缩略图和第二条业务审计。** 两者均通过离线 ASGI/SQLite 探针复现。停机只能有界等待、不能保证所有 worker 已退出，是另一个已复现的运行限制，不与“外部 I/O 已不阻塞采集”混淆。

范围：按 [协作契约](<docs/yolo-monitor-contract.md>) 复核本轮实现与公开工作树，只改本报告。未读取、打印或修改指定私有文件，未构建镜像、部署、安装依赖或执行 Git 写操作。无真实摄像头、API、Key 或外部联网。附加探针仅用合成帧、合成 MP4、虚构 Bearer、进程内 ASGI 传输和临时 SQLite。既有全量回归包含本机合成回环 HTTP，不连接外部。

## 上轮各项独立复核

| 项目 | 复核结论与证据 |
|---|---|
| **H1 · 短事件、camera ID、JPEG：通过入库验收** | [事件结算及序列化](<tools/yolo_monitor/service.py#L1069-L1148>) 用毫秒 UTC、最小正时长、回拨兜底；新增 [真实 ASGI 回归](<tests/test_yolo_integration.py#L34-L159>)。独立探针从实际 `MonitorService` 事件状态机，经实际 `NasEventClient` JSON/Bearer，接入实际 NAS ASGI + SQLite：单帧 **1 ms**、同秒 **600 ms**、短事件 **400 ms** 都返回 **200**，起点保留 `.100Z`，无/超时/空 caption 均未发送 `caption` 和 `caption_json`，峰值 JPEG 非空且 ≤2 MiB；顺序重放 `created=false`，无新增事件/业务审计。大尺寸压缩和无法达限时省略两条 [回归](<tests/test_yolo_service.py#L717-L762>) 通过。`event_camera_id=camera1` 匹配 NAS 默认 `CAMERA_ID`，`stream_id=camera2` 独立作为源标签，外部 ID 仍以 `yolo-camera2-` 开头；[状态](<app/web.py#L2916-L2941>) 提供比较，失配 [实际测试](<tests/test_yolo_web_events_retry.py#L186-L198>) 为 400，不做映射或改目录。原契约 §4 的事件字段曾写 `camera2`，最新 [README](<README.md#L520-L525>) 记录现有部署语义；提交时同步此接口口径。这里验收的是**入库**，并未证明 1 ms 单帧事件可生成用户有意义的录像 clip。 |
| **H2 · pending 通过；手动标定仍阻塞** | [store](<tools/yolo_monitor/calibration_store.py#L647-L723>) 持久序号加 UUID 生成独立 ID，事务内核对 pending、base version、auto generation、启用状态；[confirm/reject](<tools/yolo_monitor/calibration_store.py#L781-L830>) 核对该 ID 并验证参考摘要。两会话通过 NAS ASGI→YOLO ASGI 复核：已有 P 时 B 再提案 409；B 拒 P 后生成不同 ID 的 Q；A 确认/拒绝 P 都 409，Q 仍 pending，current 不变。独立代码检查和 [阻塞 fake Vision 回归](<tests/test_yolo_service.py#L784-L818>) 支持关闭开关或换 current 后不形成迟到提案；[pending 预览](<tools/yolo_monitor/service.py#L1667-L1702>) 读取、验证并解码真实提案参考帧，不使用更新的检测帧。手动画框仍见 **H2-R**。 |
| **H3 · 采集隔离通过；停机生命周期只部分通过** | [有界 worker/队列](<tools/yolo_monitor/service.py#L427-L573>) 把事件 caption/NAS 和自动 Vision 移出采集线程；[断流](<tools/yolo_monitor/service.py#L679-L706>) 调用 gap 结算/清除前帧跟踪，正常 stop 也会尝试结算活动事件。无 NAS 在 [入队前丢弃](<tools/yolo_monitor/service.py#L1110-L1124>)，不会为这些**事件**调用 Vision；主动/自动标定与 recaption 是独立用途。队列、丢弃、尝试及有限重试计数在 [状态](<tools/yolo_monitor/service.py#L1632-L1652>) 及 [NAS 客户端](<tools/yolo_monitor/nas.py#L150-L181>)；[README](<tools/yolo_monitor/README.md#L109-L119>) 披露内存队列、退避耗尽及重启丢失。新增 [阻塞 caption/满队列/gap/stop](<tests/test_yolo_service.py#L821-L948>) 回归通过；独立让 fake NAS 阻塞，继续送帧后 `latest_frame_id` 增长并可读 JPEG；但 `stop()` 在 flush 截止后返回，此时状态为 `running=false` 且 `workers_running=true`（**M3-R**）。 |
| **H4 · 常规日志路径通过；重叠调用留待强化** | [OpenCV](<tools/yolo_monitor/camera.py#L44-L115>) open/read/release 均走原生 stderr 保护，重连使用相同方法，网络源无显式双超时参数时不打开，不做无超时回退。[虚构 backend](<tests/test_yolo_camera.py#L15-L101>) 真向 fd 2 写字节，常规打开、读取、释放、重开和失败路径，无凭据外露；无 timeout fake 不会被调用。[CLI](<tools/yolo_monitor/app.py#L340-L363>) 先查 Token 再建真实依赖，Uvicorn 禁用 access log；[CLI 测试](<tests/test_yolo_camera.py#L114-L145>) 验证参数不用起服务。真实 FFmpeg 后端未用；进程全局 fd 2 非互斥、超时关闭路径可能重叠，见 **M3-R**。 |
| **M1 · 事件类型/顺序重试通过；并发副作用仍未修复** | [EventIn](<app/web.py#L212-L229>) 限定两个枚举，NAS 持久化到字段与 raw JSON 并回列表/详情；[旧 sender / 类型验证](<tests/test_yolo_web_events_retry.py#L61-L107>) 通过。人工编辑的 `caption_source=manual` 与 `caption_version` 阻止设备覆盖；[相同请求顺序重放回归](<tests/test_yolo_web_events_retry.py#L110-L159>) 验证不换缩略图、不增加审计。两个并发相同请求仍见 **M1-R**。 |
| **M2 · 重转述 CAS：通过** | [代理](<app/web.py#L2784-L2814>) 读取 ready DB 记录的 revision、caption_version、clip path/区间、文件大小/mtime；[提交](<app/web.py#L2858-L2892>) 复查文件，SQLite [CAS](<app/db.py#L1090-L1138>) 匹配上述 DB 身份，人工编辑 [独立推进 caption_version](<app/db.py#L1052-L1088>)。两条 [真实 NAS/DB、fake 上游](<tests/test_yolo_web_events.py#L448-L563>) 的交错回归：上游请求期间更改事件区间/另一会话编辑，均返回 409 保留新状态或新描述。独立正向探针穿过真实 NAS ASGI→真实 YOLO multipart→真实 OpenCV 解码：临时 2 秒双色 MP4 选 1200–1900 ms，2 个抽帧均落在红段，fake Vision 返回新描述且写 DB；改选 1900–2700 ms 返回 422，旧描述不变。不能把大小/mtime 比较解释为对所有并发文件替换的强文件身份保证。 |

## 仍需修复的提交门槛

### H2-R · 手动画框绑定的是“恰巧最新的捕获帧”，不是操作员画框的帧

- **实证**：通过真实 NAS session/CSRF、真实 NAS 代理逻辑与真实 YOLO ASGI，A 获取带 `X-Yolo-Frame-Id` 的 current JPEG，然后采集按默认量级推进 **0.2 秒 / 一帧**。A 用所见的 frame ID + 合法 ROI 保存，返回 **409**，current 未变。仅省略同一请求的 `frame_id` 即返回 **200**，成为 current。不是图片解析或权限问题。
- **根因**：[YOLO `_resolve_manual_frame`](<tools/yolo_monitor/service.py#L1438-L1453>) 只认最新采集帧，不保留仍在新鲜期限内的已显示帧；两端把 frame ID 设为可选（[NAS 模型](<app/web.py#L259-L275>)、[转发](<app/web.py#L3036-L3048>)）。[UI](<static/app.js#L2385-L2437>) 不记录 drawing 开始时所见 ID，约每 5 秒依然刷新预览；[保存](<static/app.js#L2655-L2678>) 读取点击时最新已加载图片的 ID。常见结果是操作者几乎无机会提交仍等于采集最新的图；反过来，刷新恰发生在画框之后，可把旧 ROI 绑定到刚显示但未画框的新画面。API 提案的 ID CAS 不能解决这个问题。当前测试覆盖“拒旧 ID”和“ID 传递”，没有证明连续采集时可用的端到端人工保存。
- **通过条件**：明确冻结或抓取本次标定源帧，整个草稿使用同一身份；服务用有界帧保留/编辑租约验证具体帧与过期状态，Web 不允许缺 ID，不能静默换帧。用持续假采集 + 模拟多次绘制验证，一帧之后保存仍应用原本那张未过期参考图，或明确提醒重绘；耗尽/断流时不误用新帧。对 pending 确认再保证按钮对应**已渲染的提案身份**，不是单凭最新轮询到的对象；当前 [状态渲染](<static/app.js#L2179-L2225>) 与 [确认按钮读取](<static/app.js#L2691-L2707>) 未要求新参考图已经加载。

### M1-R · 无法对并发重复投递保证单次缩略图写入及业务审计

- **实证**：独立用两个真实 NAS ASGI 请求并发发送同一真实 YOLO 序列化 payload；屏障只把合法请求同步到「都读完、尚无人写入」这一调度时点，文件写入、SQLite 和审计均为真实实现。两请求均 200（`created=true/false` 各一次），**只有一条事件，但写了 2 次缩略图、留下 2 条 `event.ingest` 审计**；顺序重试通过，不能代表并发。
- **根因**：[NAS 路由](<app/web.py#L2490-L2517>) 在 SQLite 写事务之外先查既有事件/缩略图并生成随机路径；两请求取到相同旧状态，都写了文件，第二个不同路径在 [DB 更新](<app/db.py#L910-L961>) 中是 `changed=true`，进而 [再次唤醒并审计](<app/web.py#L2558-L2579>)。网络慢时服务重试与尚未完成的原请求重叠，是正常业务路径，不需要两个 YOLO 实例。DB 行数和人工 caption 保护没有回退。
- **通过条件**：在进程与 DB 边界协调同一个事件的内容去重与缩略图更新（如在事务里认领稳定请求身份，或事务判定同内容，确保文件发布/清理与审计产生条件一致）。保留真更新的旧 sender 语义。用双请求屏障回归同一行、首次缩略图身份、仅一次内容写入与一次业务审计；另测已有事件/并发人工编辑及真正不同内容。

## 残余风险与部署门槛

- **M3-R · 停机和原生输出是有界尽力，不是已完全隔离。** [stop](<tools/yolo_monitor/service.py#L606-L649>) 对 worker `join(timeout)` 后不确认退出；对未退出的 capture 仍从调用线程执行 `source.close()` 并清除线程引用。长推理/原生超时未兑现时可能与 capture 自己的 [最终 close](<tools/yolo_monitor/service.py#L707-L715>) 重叠，重复 `start/stop` 生命周期没有并发回归。[fd 2 守卫](<tools/yolo_monitor/native.py#L17-L42>) 修改的是整个进程的描述符，两个进入/退出重叠时不能保证彼此恢复顺序；无证据表明目标 Debian 已泄露。应保持采集单线程独占释放、隔离日志或同步 guard（不能无限等）、标记 flush 超时/剩余事件、让 restart 等前代退出，并测试阻塞 NAS、慢自动 Vision、source 阻塞及并发停机。无 NAS 不向 Vision 发**待丢弃事件**的图片；启用自动标定仍会按自身配置调用 Vision。无有效业务需求不要开启外部发送。
- **M4-R · 自动任务节拍 / 标定存储。** [自动 worker](<tools/yolo_monitor/service.py#L1205-L1295>) 前置检查与真实 `chat()` 之间仍有很窄调度窗口；关闭或更改标定后事务 CAS 防止迟到落 pending，但不能撤回已起调用。相机断流世代的最后检查先于写参考及 store 写入，未纳入事务。参考异常会安全拒绝确认；[拒绝路径](<tools/yolo_monitor/calibration_store.py#L815-L830>) 也验证参考，因而丢失参考时可能不能从 Web 清除 pending，需人工恢复/手动应用。单写者限制不变；需记录受控恢复方法、history/孤儿参考留存及磁盘权限。旧 camera_watch 的 bed/door 配置不会迁入 YOLO，不应同时运行两个工具争用流或扩大影像外发。
- **M5-R · 代理防御、传输和媒体资源。** [NAS 预览](<app/web.py#L2944-L2997>) 现在只接受 `200` + `image/jpeg` + JPEG SOI，回 `nosniff` 与 `private, no-store`；不等同于完整 JPEG 解码验证。不跟随重定向；[代理清理](<app/web.py#L340-L405>) 仍为 key denylist/字面秘密替换，[上游 detail](<app/web.py#L497-L530>) 可影响浏览器/审计，recaption 自由 caption/JSON 不是严格输出白名单。标准库超时仍是 I/O timeout 而非整程 deadline；媒体仍整段缓冲/转发到 YOLO，NAS 128 MiB 对比 YOLO 默认 32 MiB，OpenCV 用 [私有临时文件](<tools/yolo_monitor/clip.py#L95-L139>) 并 best-effort 清理。事件转述路径已限制 `EVENT_DIR`，但受信目录与 TOCTOU 仍需部署权限（既有 GET clip [仍直接用 DB 路径](<app/web.py#L2622-L2637>)）；真实 VFR/HEVC/损坏内容及实际采样 PTS、限额和超时未现场验证。严禁公开暴露 YOLO；用受保护的内网传输与独立部署秘密。
- **M6-R · 监控与前端。** 两模型 lazy，CUDA 不可用时探测降级通过 fake，GPU 索引/真实推理错误并无完备降级，CPU/GPU 性能、真实 camera2 `/stream2`、主子码流时钟、持续 ≥24 小时、断流/重连和真实昼夜环境均未验证。帧龄与队列有指标，仍需定义坏画面与失标的报告策略。周期轮询有可见/页签门控，不保证页面切换后取消在途请求；前端主要是 [静态守卫](<tests/test_yolo_web_frontend.py>)，不是浏览器实测；要验收真实交互和稳定性。NAS 现有任何已登录用户权限相同；外部 provider、画面用途/同意/保留期限、物理相机关联等必须在分权限、TLS 与部署验收时明确。
- **L · 文档与部署。** YOLO README 已改为显式 `--deselect`。公开 Compose [web](<docker-compose.yml#L76-L81>) / [all](<docker-compose.all.yml#L81-L86>) 只经环境注入；公开 [.env 示例](<.env.example>) 无真实秘密，实际部署必须替换占位值，且从不把 `YOLO_SERVICE_TOKEN` 发浏览器。NAS 原有设备 `/api/events` 无 `API_TOKEN` 会匿名接受，试用必须配置真实 ingest Token。旧 ID 不自动迁移；TrueNAS Custom App 私有 YAML 请部署者手动添加 env。未以读取或比较私有内容验证它此前是否被其他人更改。

## 测试与回归

| 核验 | 独立结果 |
|---|---|
| 第一轮历史基线 | 112 YOLO passed；837 passed / 8 skipped / 1 deselected / 1 xfailed。旧短事件 422 与确认错配均已重跑。 |
| 第二轮 `.venv` `tests/test_yolo_*.py` | **141 passed，0 skipped**（11.07 s）。 |
| 第二轮 `.venv` 全量，仅 deselect `test_truenas_custom_app_yamls_are_self_contained` | **866 passed / 8 skipped / 1 deselected / 1 xfailed**（94.90 s）。与交接数字一致。7 项为未设置 `RTSP_TEST_DIR`，1 项为 Windows symlink 权限，xfail 是旧 HEVC B 帧 HLS copy 转场偏移；两套均仅 1 条 Starlette/AnyIO 弃用警告。仅允许合成本机回环，禁用 pytest 自动插件与 cache。 |
| `node --check static/app.js`、`compileall` | **均通过**；Python 覆盖 `app`、`tools/yolo_monitor`、`tools/camera_watch`、`tests`，编译产物在自动清理的系统临时目录。 |
| 两个 `--help` | `python -m tools.yolo_monitor --help` 和 `python -m tools.yolo_monitor.app --help` **均退出 0**，不启动服务。 |
| 公开差异与原有边界 | 已核对公开配置、NAS 非 YOLO 运行时 [依赖](<requirements.txt>) 与 [镜像](<Dockerfile#L11-L25>)，未引入 ultralytics/torch 到 NAS；现有 auth/cache/audit/API event/worker 核心回归文件无 diff；全量通过。NAS 会话、POST CSRF、审计、状态/预览不公开及 `private, no-store` 无回归证据。新增测试确实包括部分 ASGI + SQLite，而非全 mock；仍欠持续采集的浏览器保存、并发重放副作用等用例。 |

## Release criteria

1. **本地原型提交：** 关闭 H2-R 和 M1-R；把两条已复现行为变成成功的离线回归，保留 H1 的跨组件短事件、approval ID 冲突、M2 的 revision/另一会话冲突、现有 auth/CSRF/audit/cache 与语法检查。以公开文档明确声明有界尽力停机、内存队列重启丢失和 camera ID 配置；如要降低原约束，须获用户明确接受，不算无缺口通过。
2. **内网试用前：** 解决或书面接受 M3-R 至 M6-R，并在授权环境验证真实模型/驱动与 CPU fallback、camera2 子码流和 NAS 同一物理源、实际 clip（含极短事件）、真正浏览器、断流及 ≥24 小时长跑、并发和隐私/留存。保持自动重标默认关闭；必须手工审核提案，未经授权不启用外部 Vision。此轮不做部署验证。
