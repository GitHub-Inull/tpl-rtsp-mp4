# TrueNAS-RTSP 审计修复独立复核（T7）

**日期**：2026-12-18（Asia/Shanghai）｜**基线**：`fix/audit-p0-p1`，HEAD `4c2ddaa`，实现与 QA 尚未提交。行号对应本轮工作树（含 T8 首批五处修订），不是 HEAD 文件。复核依据：[原审计](<TrueNAS-RTSP-代码审计报告.txt#L42-L692>)、[协作契约](<docs/audit-fix-contract.md#L269-L276>)、本地交接第 5、9、10 节与 [README](<README.md#L34-L53>)。仅写此报告，未改实现、测试或配置。

## 结论

**不建议按本轮快照直接交付无人值守部署。** 离线及本地 RTSP 两轮均无非预期失败，但另行验证发现三个高风险业务问题：源录像保护存在时间窗口且遗漏导出范围，水位复测失败后继续删除，关闭事件转码可把短片标为完成。另有启动日志最小化和 Windows 进程查询失败处理两项需收尾。建议先修 R1–R3、R5，Windows 使用前修 R4，加入回归后再验收。已知 HEVC B 帧 copy 偏差不是本轮新发现；无 B 帧或改用转码并验收的场景不因该项单独阻塞。

**T8 修复后复验（lead）**：上一轮 R1–R5 已由 lead 修复并补回归测试；reviewer 的复跑子任务因 provider（packycode）连续失败未产出结果，以下复验由 lead 执行，上一轮独立复核的原始发现保留作历史记录。当前版本建议提交，目标环境验收项仍需完成。详见下节。

## T8 修复后复验（lead）

- 复验日期：2026-12-18。范围：R1–R5 修复、对应回归测试、全量测试与静态检查。reviewer 的两次复跑均在开始前因 provider 失败，未修改本报告；本节由 lead 完成。
- 无 RTSP：`264 passed, 7 skipped, 1 xfailed`（52.26s）。
- `RTSP_TEST_DIR=$env:TEMP\recorder-audit`：`271 passed, 1 xfailed`（142.05s）。
- `git diff --check`、`python -m compileall -q app`、`node --check static/app.js` 均通过。
- 唯一 xfail 为 HEVC B 帧 HLS copy 换色时序（FFmpeg 构建相关）；该用例已拆分，首帧断言独立通过，仅换色时序断言 xfail。

### R1 源分片保护（已修）

`app/retention.py` 的 `_delete_segment` 在 `BEGIN IMMEDIATE` 内重读分片行、校验 status 与 cutoff，并用同一连接重查 `db.pending_event_ranges(camera_id, conn=conn)` 与 `db.pending_export_ranges(conn=conn)`（validating/queued/running），再 `_is_protected` 后才 unlink/删行；`_protection` 合并导出范围；`_cleanup_segments` 与水位路径共用该删除入口。`app/web.py` 的 `POST /api/exports` 先校验→以 `status='validating'` 插入 job（worker 不可 claim）→再次校验→成功转 queued/失败删 job 并 409；`db.count_pending_exports()` 含 validating；`db.requeue_interrupted_exports()` 将遗留 validating 标 failed。

回归：`tests/test_retention.py::test_pending_event_created_after_snapshot_keeps_segment`、`test_export_source_is_protected[validating/queued/running]`、`test_watermark_keeps_queued_export_source`；`tests/test_api_playback.py::test_export_revalidates_after_job_reservation`、`test_validating_export_reserves_its_source`。

### R2 水位复测失败（已修）

`app/retention.py` 的 `_refresh_or_stop()` 在 `disk_usage` 复测返回 None 时记录 errors 并中止整个水位阶段。回归：`tests/test_retention.py::test_watermark_stops_when_disk_measurement_fails`。

### R3 事件完整性与编码方式（已修）

`app/worker.py` 事件预检 `resolve_range(tolerance_ms=0, exact=True)`；`run_clip` 新增 `require_gap_free`、`end_tolerance_ms`；事件使用 `require_gap_free=True` 与按 fps 计算的帧容差 `_frame_rounding_tolerance_ms(segments)`（20fps≈100ms，上限 250ms）；不可解析的实际起止不再回填，改为清理临时文件并标 processing_failed。回归：`tests/test_event_worker.py::test_event_never_ready_when_source_has_any_gap[tail/head/middle × transcode/stream-copy]`、`test_unparseable_clip_times_are_not_backfilled`、`test_short_output_beyond_frame_rounding_is_not_ready`。

### R4 Windows 进程查询失败（已修）

`app/recorder.py` 的 `_pid_is_alive` 对 tasklist 超时/OSError/非零 returncode 均返回 True（未知=保守存活），不再进入孤儿终止路径。回归：`tests/test_recorder_orphan.py::test_failed_previous_pid_query_is_not_proof_of_death[timeout/os-error/nonzero]`、`test_tasklist_nonzero_exit_presumes_pid_alive`。

### R5 启动日志 URL（已修）

`app/recorder.py` 启动摘要移除 URL，仅记录 `url_configured=%s`。回归：`tests/test_recorder_lifecycle.py::test_startup_summary_reports_only_url_configured`。

### T8 残余

`_delete_segment` 事务回滚不能恢复已 unlink 的文件（既有删除顺序）；Linux `/proc` argv 合并为空格串后匹配，不等同逐参数比较（失败方向为“不杀”，偏保守）；通用输出容差 250ms 保留给非事件路径，事件路径使用帧容差；Docker/Linux/TrueNAS/真实 4K HEVC/浏览器/24h 未验证。`HANDOFF.txt` 不随最终提交。

## 上一轮发现的问题（R1–R5，T8 已修复）

以下为上一轮独立复核的原始发现，保留作历史记录；当前状态以“T8 修复后复验（lead）”一节为准。以下额外验证用内存替身控制时序，未删除实际录像，未操作真实摄像头或凭据。代码推断与实测分列。

### R1 · 高 / 阻塞：清理可删除已被任务依赖的源分片

- [app/retention.py:190–204](<app/retention.py#L190-L204>) 在整轮开始只读一次 [保护集合:247–261](<app/retention.py#L247-L261>)；[app/db.py:1114–1123](<app/db.py#L1114-L1123>) 只查事件。按天和水位分支分别在 [365–368](<app/retention.py#L365-L368>)、[547–555](<app/retention.py#L547-L555>) 使用旧集合；[323–345](<app/retention.py#L323-L345>) 删除前没有重读。
- 复现 A：启用一天保留，给出一条过期且不在写的 `[8000,12000)` 分片。初始 pending 为空，在 `segments_older_than` 返回候选前让当前 pending 范围变为 `[9000,11000)`，模拟新事件或修订刚提交。应跳过；实测 `run_once` 只查一次范围，调用删除，`segments=1, errors=0`。
- 复现 B（静态路径）：同一分片仅关联 queued 或 running 导出，不关联任何 pending 事件、当前录像或近期分片。任务行及输出受保护，源却仍符合删除条件。现有 [test_protect_recording_recent_pending_and_unfinished_jobs](<tests/test_retention.py#L82-L108>) 的导出范围正好被 `live` 独立保护，不能证明源保护。
- 建议：两个清理入口共用短 `BEGIN IMMEDIATE` 事务，逐候选重读分片身份、状态、时间和必要的文件属性，复核当前录像及同摄像头 pending 事件、queued/running 导出范围；不能确认即跳过并告警。导出校验和入队之间也须协调，防止先校验、删除后才提交。分别补独立导出源、候选选出后修订、按天与水位用例。

### R2 · 高 / 阻塞：水位复测失败后沿用旧低值

- [app/retention.py:132–137](<app/retention.py#L132-L137>) 把磁盘读取异常转为 `None`；[536–579](<app/retention.py#L536-L579>) 的 `_refresh_free()` 此时复用 `free`，可能继续扫到导出、事件。
- 复现：关闭按天删除，设 1 GiB 水位，两个可删分片各 123 B；第一次读取仅差 1 B，此后均返回 `None`。应在首个删除后停止并报错；实测 `segments=2, watermark_freed_bytes=246, errors=0`。这不是实盘填满测试。
- 建议：任一次测量失败立即中止整个水位阶段并记录 `retention_last_error`，下轮重新测量；测试断言第二个源、导出、事件均未动。另需运维限制不可能达到的水位及快照导致空间不回升的情况。

### R3 · 高 / 阻塞：事件完整性与编码方式耦合

- [app/worker.py:454–491](<app/worker.py#L454-L491>) 预检未传 `exact=True`，生成时将 `exact` 绑定到 `EVENT_CLIP_TRANSCODE`，接受结果时再放宽 500 ms；[app/media.py:622–628](<app/media.py#L622-L628>) 对容忍尾缺返回实际可用终点，[977](<app/media.py#L977>) 和 [1076–1099](<app/media.py#L1076-L1099>) 校验的是计划终点，不是完整事件终点。
- 复现：关闭事件转码，源 `[8000,12000)`，事件 `[10000,12200)`，缩略图已就绪。真实范围规划器、模拟源列表及编码返回 `(10000,12000)`；实测 `_process_event` 返回 `worked` 并请求提交 `ready, clip_end_ms=12000`。应等待下一片。普通快速导出允许短尾有 [test_fast_export_does_not_claim_missing_tail](<tests/test_media_export.py#L23-L31>) 佐证；[test_event_rejects_even_a_short_tail_gap](<tests/test_media_events.py#L22-L27>) 仅测默认精确模式。
- 建议：源覆盖严格性独立于是否重编码，事件预检和实际生成均要求无缺口；发布端拒绝不可解析时间，不得回填请求值。将帧舍入与允许的源缺口分开，验证短头、短尾、中间缺口和上下两种编码模式。当前 [输出容差 250 ms](<app/media.py#L35-L38>) 在 20 fps 下为五帧，不能视为一帧；还应覆盖视频起点延后但终点正常的样本。

### R4 · 中 / Windows：非零退出码仍被当作进程已死

[app/recorder.py:768–781](<app/recorder.py#L768-L781>) 仅在超时或系统异常时保守返回。模拟 `tasklist` 返回 `CompletedProcess([], 1, stdout='', stderr='query failed')`，调用真实 `_pid_is_alive(12345)` 得 `False`。期望未知时不进入孤儿终止路径；此处仅验证判定，未真实终止进程。应检查 `returncode`，非零时保守跳过；在 [test_failed_previous_pid_query_is_not_proof_of_death](<tests/test_recorder_orphan.py#L84-L92>) 增加非零分支并断言不执行终止。

### R5 · 高 / 使用带鉴权参数的地址前阻塞：启动摘要仍记录 URL

静态核对：[app/recorder.py:1157–1164](<app/recorder.py#L1157-L1164>) 使用 [app/utils.py:138–139](<app/utils.py#L138-L139>) 的局部密码替换，而非 [错误路径的统一脱敏](<app/recorder.py#L414-L421>)。以带合成查询标记的假地址运行模拟启动并捕获 INFO，按当前格式会保留查询部分；期望启动日志不含地址或标记。建议直接移除 URL，只打印配置是否存在，补启动日志断言。现有 stderr/错误分类用例不覆盖启动摘要。未观察到仓库提交真实凭据，也未读取私人环境文件。

## 逐项矩阵

“已修复”针对原问题与列明平台的证据，不表示通过实机上线验收。测试名链接指向本轮 QA 源码。

| 项目 | 结论与实现证据 | 回归与限制 |
|---|---|---|
| P0-01 concat 定位 | 部分修复。[utils:206–212](<app/utils.py#L206-L212>) 写毫秒时长，[media:993–1024](<app/media.py#L993-L1024>)、[1454–1487](<app/media.py#L1454-L1487>) 统一清单和定位。 | [test_input_seek_across_four_files、test_cross_file_seek_in_every_output](<tests/test_media_timeline.py#L16-L47>) 实解码 5.5/9.5/13.5 秒；HEVC B 帧 copy 仍偏移。 |
| P0-02 G.711 | 已修复。[recorder:200–268](<app/recorder.py#L200-L268>) 探测、[322–330](<app/recorder.py#L322-L330>) 视频复制、[1494–1498](<app/recorder.py#L1494-L1498>) 封装拒绝后降级。 | [test_rtsp_auto_finalizes_segments](<tests/test_recorder_audio.py#L134-L155>) 本地 A-law、μ-law、AAC、无音频实录；强制 copy 不保证兼容。 |
| P0-03 中断损失 | 已修复原一小时默认风险。[config:172–181](<app/config.py#L172-L181>) 300 秒、fMP4 关；[recorder:332–350](<app/recorder.py#L332-L350>) 分片，[1363–1388](<app/recorder.py#L1363-L1388>) watchdog/收尾。 | [test_hard_kill_preserves_completed_mp4、test_segment_defaults_and_clocktime_opt_in](<tests/test_recorder_lifecycle.py#L20-L61>)。仅证前一片可读、非空末片不删；普通 MP4 当前片仍可丢，关键帧间隔影响实际长度。 |
| P0-04 缺口和重叠 | 已修复原精确导出越界。[media:439–497](<app/media.py#L439-L497>) 去重、裁剪、严格拒绝；[db:397–417](<app/db.py#L397-L417>) 默认 ±100 ms 吸附。 | [test_reject_gaps_before_encoding、test_tolerated_gap_compresses_play_time_only、test_trim_earlier_tail_and_drop_nested_recording](<tests/test_media_gaps.py#L9-L71>)、[test_real_discontinuity_not_normalized](<tests/test_snap_boundaries.py#L29-L40>)。HLS/快速导出容忍 ≤500 ms，事件另见 R3。 |
| P0-05 不完整 ready | 已修复（含 R3 复验）。[probe:101–111](<app/probe.py#L101-L111>) 读流时间，[media:703–719](<app/media.py#L703-L719>) 优先视频，输出不足删除并报错；[worker 事件预检](<app/worker.py#L474-L575>) 严格 gap-free 且与编码模式解耦。 | [test_event_waits_until_next_segment_arrives、test_audio_must_not_mask_missing_event_video](<tests/test_media_events.py#L9-L51>)、[test_bad_output_never_becomes_ready](<tests/test_event_worker.py#L204-L228>)、T8 新增 gap/unparseable/帧容差用例；R3 已闭合。 |
| P0-06 50 条饥饿 | 已修复原复现。[db:1083–1094](<app/db.py#L1083-L1094>) 新任务优先、到期过滤，[worker:266–353](<app/worker.py#L266-L353>) 退避、历史确认及前沿超限。 | [test_fifty_missing_events_cannot_starve_new_event、test_frontier_backoff_cap_due_time_and_completion、test_frontier_wait_is_bounded](<tests/test_event_worker.py#L52-L126>)。持续超负荷新任务可能延后旧重试，不保证双向公平。 |
| P1-01 角色探针、监督 | 已修复代码；容器未验证。[Dockerfile:25–38](<Dockerfile#L25-L38>)、[healthcheck:348–377](<scripts/healthcheck.py#L348-L377>)、[entrypoint:98–151](<app/entrypoint.py#L98-L151>)。 | [test_recorder_role、test_web_role、test_all_requires_both](<tests/test_healthcheck_script.py#L76-L113>)、[test_all_crash_loop_closes_real_web_and_exits_one](<tests/test_entrypoint.py#L111-L127>)。 |
| P1-02 索引失效 | 已修复常规删除、恢复和 sidecar。[indexer:299–367](<app/indexer.py#L299-L367>) 多次确认与挂载保护，[384–437](<app/indexer.py#L384-L437>) 恢复和损坏处理。 | [test_missing_requires_consecutive_scans_and_recovery_restores_range、test_outage_guard_all_files_or_over_ratio、test_sidecar_only_refresh_updates_range_without_reprobing](<tests/test_indexer.py#L54-L118>)。全空或 ≥10 条且缺失超 90% 有意延迟失效；[test_deleted_source_is_not_coverage](<tests/test_media_gaps.py#L89-L94>)。 |
| P1-03 revision | 已修复约定单 Worker 路径。[db:716–740](<app/db.py#L716-L740>) 改时间重置，[worker:499–542](<app/worker.py#L499-L542>) 临时替换及 [DB CAS:890–895](<app/db.py#L890-L895>)。 | [test_correction_during_generation_discards_stale_result、test_old_encoder_cannot_overwrite_already_published_new_revision](<tests/test_event_worker.py#L129-L201>)。检查、替换、数据库提交不是跨资源原子事务；勿多实例共写。 |
| P1-04 幂等/局部更新 | 已修复。[web:635–687](<app/web.py#L635-L687>) 按显式字段，[db:674–714](<app/db.py#L674-L714>) 写锁内查写；[post_event:72–89](<scripts/post_event.py#L72-L89>) 选择发送。 | [test_detector_then_independent_vlm_updates、test_concurrent_same_external_id](<tests/test_api_events.py#L16-L53>) 八并发验证单行及字段保留；[test_upgrade_preserves_rows_defaults_and_subsequent_writes](<tests/test_db_migration.py#L42-L76>) 验旧库。 |
| P1-05 健康 | 已修复。[recorder_status:78–123](<app/recorder_status.py#L78-L123>) 原子写，[web:304–407](<app/web.py#L304-L407>) 区分当前与历史，`ok` 不含录像器；[前端:693–739](<static/app.js#L693-L739>) 轮询。 | [test_recorder_failure_then_recovery、test_real_web_http_smoke](<tests/test_api_health.py#L63-L131>)。独立心跳只能证明线程仍活，不能保证工作有进展。 |
| P1-06 保留和水位 | 已修复（含 R1/R2 复验）。[retention:263–291](<app/retention.py#L263-L291>) 跳过当前、近期与已知 pending；[retention:323–445](<app/retention.py#L323-L445>) 事务内重读分片并复核 pending 事件+导出范围；水位复测失败即停。 | [test_independent_age_limits_and_disabled_defaults](<tests/test_retention.py#L57-L79>)、[test_unlink_failure_keeps_row_and_next_pass_retries、test_watermark_rechecks_space_and_stops_at_larger_threshold](<tests/test_retention.py#L116-L161>)、T8 新增快照后 pending、导出源保护、水位复测失败用例；R1、R2 已闭合。 |
| P2 时间精度、分页、转码 | 已修复接口和静态接线。[app.js:170–225](<static/app.js#L170-L225>)、[1106–1131](<static/app.js#L1106-L1131>)、[web:594–604](<app/web.py#L594-L604>)、[702–708](<app/web.py#L702-L708>)、[media:1420](<app/media.py#L1420>)。 | [test_play_event_window](<tests/test_api_playback.py#L22-L49>)、[test_pages_and_bounds](<tests/test_api_pagination.py#L7-L34>)、[test_event_jump_and_requests_preserve_subseconds、test_explicit_unchecked_transcode、test_pager_and_query](<tests/test_static_frontend.py#L49-L83>)。未实跑浏览器。 |
| P2 配置超时、GOP、缩略图 | 已修复。[media:1490–1507](<app/media.py#L1490-L1507>) 强制关键帧，[1552–1591](<app/media.py#L1552-L1591>) 首片超时，[web:499–500](<app/web.py#L499-L500>) 504；[media:1203–1297](<app/media.py#L1203-L1297>) 图像回退。 | [test_playback_override_and_transcode_keyframe_grid、test_hls_timeout_terminates_and_releases_slot](<tests/test_media_hls.py#L12-L55>) 检查 EXTINF ≤2.05 s（目标 2 s）；[test_clip_total_timeout_includes_planning](<tests/test_media_export.py#L50-L73>)、[test_thumbnail_mjpeg_range_fallback](<tests/test_media_events.py#L54-L76>)。首片超时不是全会话总超时。 |
| P2 交替调度、实际起止、增量与自动化 | 已修复主要行为。[worker:136–166](<app/worker.py#L136-L166>)、[207–217](<app/worker.py#L207-L217>)、[app.js:887–895](<static/app.js#L887-L895>)、[indexer:180–206](<app/indexer.py#L180-L206>)。 | [test_scheduler_alternates_and_persists_actual_export_times](<tests/test_event_worker.py#L231-L259>)、[test_export_start_end_and_duration](<tests/test_media_export.py#L12-L20>)、[test_incremental_skips_old_directories_even_with_recent_mtime](<tests/test_indexer.py#L136-L154>)。目录裁剪不等于 DB 增量：[每轮仍读全部摘要](<app/indexer.py#L299-L317>)，需大库压测。 |

## T6/T8 五项专项复核

以下用例均无 xfail，且本机两轮均执行。

1. **视频终点：该变体已修。** [test_audio_must_not_mask_missing_event_video](<tests/test_media_events.py#L45-L51>) 真实探测视频 2 s、音频 4 s，要求抛 `IncompleteSourceError` 并清理输出；视频时长缺失时仍回退容器/音频，不能证明每帧完整。R3 是独立通路。
2. **保护查询失败：已修。** [查询:255–261](<app/retention.py#L255-L261>) 抛出至 [run_once:189–209](<app/retention.py#L189-L209>) 中断；[test_pending_range_query_failure_must_not_delete_event_source](<tests/test_retention.py#L208-L218>) 注入 SQLite 错误，同时检查文件、行、错误。成功但过时的快照另见 R1。
3. **事件行 CAS：已修。** [事务:392–435](<app/retention.py#L392-L435>) 内重读版本、双 pending、按天截止并按版本删除；水位无年龄限制。[test_retention_must_not_delete_corrected_pending_revision](<tests/test_retention.py#L177-L196>) 在查询后更新，确认 revision 2 仍 pending。建议再分测同版本状态变化与水位；事务回滚不能恢复已 unlink 的文件。
4. **孤儿归属：已修（R4 已闭合）。** [recorder:864–913](<app/recorder.py#L864-L913>) 限定 basename 与模式边界；[test_unproven_candidate_only_logs](<tests/test_recorder_orphan.py#L58-L70>) 覆盖 helper 与 `.bak`，[test_kill_restart_reaps_orphan_and_writes_new_segments](<tests/test_recorder_orphan.py#L98-L128>) 实测 Windows 重启；T8 已补 tasklist 非零退出/超时保守处理。Linux [把 argv 合并为空格串](<app/recorder.py#L849-L856>) 再匹配，不等同逐参数比较，残余风险偏保守（不杀）。
5. **重复日志：抑制后不再刷屏。** [recorder:684–702](<app/recorder.py#L684-L702>) 对循环与 finally 同时设限；[test_repeated_groups_do_not_bypass_stderr_suppression](<tests/test_recorder_lifecycle.py#L145-L150>) 用交替重复组约束总量，但只断言 ≤2N+1，汇总本身不递增 `logged`。若要求所有日志合计 ≤N，需改计数并断言抑制通知为最后一条。

## 独立测试与质量

Windows；FFmpeg `2026-10-25-git-46f23be8b1-essentials_build`。进程内设 `PYTHONDONTWRITEBYTECODE=1`，未改依赖。上一轮快照两次完整命令均退出 0（T8 复验后数字见前节）：

```powershell
$env:RTSP_TEST_DIR=$null
.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider
# 243 passed, 7 skipped, 1 xfailed, 1 warning in 49.63s
$env:RTSP_TEST_DIR="$env:TEMP\recorder-audit"
.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider
# 250 passed, 1 xfailed, 1 warning in 144.28s
```

- 上一轮各收集 251 项；T8 复验后为 272 项（264 passed/7 skipped/1 xfailed 与 271 passed/1 xfailed）。告警为 Starlette TestClient 对 AnyIO `BlockingPortal` 旧别名的弃用提示。[开发依赖](<requirements-dev.txt#L1-L8>) 单列 pytest/httpx/PyYAML。`git diff --check` 无输出，`node --check static/app.js` 通过。
- [回环 RTSP fixture](<tests/recorder_helpers.py#L140-L182>) 在临时目录配 MediaMTX，FFmpeg 发布本地 MKV，不用真实摄像头、真实凭据或公网；离线跳过的是 4 种自动音频、1 强制 copy、1 强杀、1 孤儿重启。并非 Docker 跳过。完整复跑消除了全部七个 skip；其他机器缺 libx265 会跳过 HEVC，Windows 专项有平台限制。回环网络和外部二进制仍是依赖。README 已写清可选资产、环境变量及跳过含义。
- 唯一 xfail 已拆分为 [test_hevc_bframes_hls_copy_color_transition](<tests/test_media_hls.py#L65-L75>)（`raises=AssertionError, strict=False`）；首帧断言 [test_hevc_bframes_hls_copy_starts_on_keyframe](<tests/test_media_hls.py#L58-L62>) 独立通过。已知换色偏差 250 ms 与 [README:635](<README.md#L635>) 一致；同源转码通过。
- [合成媒体](<tests/media_helpers.py#L31-L73>) 真解码验证颜色，胜过只核对 API 时间；HLS 有尾垫，`tail=True` 不限制总时长，实际停止由 [播放器边界](<static/app.js#L1126-L1131>) 控制。媒体 Worker 多处替代编码器，前端主要正则，分页只造 5 条，磁盘使用模拟，真实 HTTP 烟测不等于浏览器端到端。R1–R5 已补回归；真实浏览器 700 ms 截止、超过 200/50 条翻页与转码切换仍建议在目标环境验收。

## 部署前验收与残余风险

- [ ] 在 linux/amd64 构建并启动两套 Compose，逐角色验证启动宽限、断流 unhealthy→healthy、Web 单独重启不中断录像、all 崩溃预算退出 1；Docker unhealthy 不自动重启。验证 Linux `/proc`、僵尸/PID 重用、SIGTERM 收尾和强杀重启。
- [ ] Debian Bookworm FFmpeg 5.1 复跑定位、首尾帧、时长、GOP、缩略图及 G.711；真实 4K HEVC 含有/无 B 帧分别验证原码流、转码、浏览器、精确导出、事件跨片和 J3455 负载。此前交接中短时真机结果不计本轮实测。
- [ ] 独立 TrueNAS Dataset 验读写权限、WAL、配额、快照、挂载暂失、磁盘告警与水位停止。代码五个保留/水位值为 0；[双容器:78–84](<docker-compose.yml#L78-L84>) 与 [单容器:85–92](<docker-compose.all.yml#L85-L92>) 默认 60/90/7 天、100 GB/10%，旧环境缺键升级会自动删除。首次验收建议五项显式 0，确认备份、可达水位和删除策略后再启用。清理不能代替未索引孤儿文件盘点。
- [ ] 至少 24 h 跨日连续录像，模拟断网、积压、重启及隔离断电，核查实际可读分片、缺口、重试延迟、扫描成本和磁盘曲线。普通 MP4 末片非零不等于可读；旧环境显式 3600 不会自动缩短。`RECORD_FMP4=false` 保持默认，另行验证截断片索引、seek、HLS、导出与事件。
- [ ] 仅可信网络或有统一访问控制的反向代理；事件 Token 不保护播放和下载。核查启动、失败和恢复日志均不含敏感配置。对 `recording`、最新录像推进、挂载与清理错误单独告警，不只看 `ok`。

## 最终提交建议

复核起点 `git status -buall` 显示 19 个修改文件（交接写 18，以 Git 为准），未跟踪三份实现 [recorder_status.py](<app/recorder_status.py>)、[retention.py](<app/retention.py>)、[healthcheck.py](<scripts/healthcheck.py>)，另有 [tests](<tests/>)、[requirements-dev.txt](<requirements-dev.txt>) 和 [HANDOFF.txt](<HANDOFF.txt>)。`git ls-files` 指定排除对象未见 `.venv`、`data`、真实 `.env`、日志、MP4/MKV；状态清单无新增测试媒体或生成物。[公开部署示例断言](<tests/test_deploy_static.py#L90-L103>) 通过，不能等同检查所有运行日志。R1–R5 已修复并补回归，T8 复验两轮测试通过（264/271 passed，1 个已知 xfail）；建议 lead 显式选取实现、配置、文档、测试与本报告，核对暂存差异及新增文件后提交。**不要提交本地交接文件**：含机器路径、会话路由和过时任务状态；长期有效内容并入项目文档。未执行任何提交或工作树恢复操作。
