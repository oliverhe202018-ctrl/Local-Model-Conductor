# U05 · 生产控制面恢复与可复现冷启动 — 最终报告

日期：2026-12-30　工作目录：`D:\project\本地模型管理\round_u05_control_plane_recovery\`

> **U05.1 更新（2026-12-31）**：本报告记录的是 U05 阶段成果。U05.1 已补齐 Responses API 兼容、CUDA/准入互斥、usage 写入失败与关闭落盘、真实 llama-swap/Seppia 兼容、独立应急恢复路径；**生产切换仍未执行**。另经只读核查，旧 Coordinator/usage_api 已于 2026-12-31 00:22:40 不可达，当前 19000/19012/19090/19091 未监听（早于 U05.1 首条测试命令，非本轮停止）。最新状态与证据以 `docs\U05_1_REPORT.md`、`evidence\production_outage_snapshot.json`、`evidence\real_backend_compat.json` 为准。

状态：**隔离重建 + 隔离验收完成（16/16 隔离契约测试 + 1 项真实生产配置只读兼容测试全通过）**；
**生产未切换**（未停止/重启任何生产进程，未重启主机，`Qwen4FinishMigration` 仍 Disabled）。切换与回滚方案见 `U05_SWITCH_AND_ROLLBACK.md`，待批准。

---

## 1. 结论摘要

| 项 | 结果 |
|---|---|
| 原件恢复 | 不可行。GitHub `Local-Model-Conductor` 全部分支/全部历史从未包含控制面源码；全盘文件名搜索仅命中配置/日志/DB/本轮重建物；U04 已核实 `E:\migrated\...\.git` 被掏空、`__pycache__` 为空、无压缩备份、`vssadmin` 非管理员不可用。 |
| 处置 | 依据 `round_u04_seppia_regression\docs\U04_RECOVERY_STATUS.md` §3 的在线 API 契约，在 `recovery\` 隔离目录**重新实现**（全部文件头标注 `REIMPLEMENTED_FROM_API_CONTRACT`，与“原件恢复”严格区分）。 |
| 重建范围 | Coordinator 19090 + GateV2 19012/19000（`control_plane\coordinator.py`、`gate_v2.py`、`usage_recorder.py`、`common.py`、`run_coordinator_v2.py`）；usage_api 19091（`usage_api.py`）；6 个 PowerShell 启动器（`recovery\scripts\`）；配置模板 + 依赖锁定 + 测试套件。 |
| 验证 | `tests\run_isolated_tests.py` **16/16 PASS**（动态端口 + mock 后端）；`tests\test_prod_config_compat.py` **PASS**（真实生产 `orchestrator_prod_p2.json` 脱敏副本只读解析）；生产端口 19000/19012/19090/19013/19091/19151/3001 的 PID 前后一致。 |
| 关键缺陷修复 | 同步 SQLite `commit()` 在负载下 **0.3–1.9 s/次**（锁等待峰值 3.5 s），阻塞响应线程并拖慢并发 Agent → 改为**单后台写线程 + 队列 + 批量提交 + WAL + `synchronous=NORMAL`**，请求线程零 SQLite 等待。 |
| 生产状态 | 保持 A0 + Seppia v0.7.0 + seal2 + `kv-host-budget auto` + 256K；Coordinator PID 36744、usage_api 33516、llama-swap 37332、Seppia 39348、Open WebUI 28788 全部在线未动。 |
| 风险要点 | 重建版尚未在真实 llama-swap/Seppia 上做过“生产端口加载/卸载”演练（本轮只做 mock 后端 + 真实配置只读解析）；生产 `service_watchdog.ps1` 仍在等待缺失的 `ONE_CLICK_START.ps1`，切换前生产控制面仍是单点故障。 |

---

## 2. 原件恢复最后核查（U05 补充）

| 途径 | 结果 |
|---|---|
| GitHub `oliverhe202018-ctrl/Local-Model-Conductor` 全部分支 + 全部历史 | `git log --all --name-only` 中从未出现 `run_coordinator_v2.py` / `api_v2.py` / `gate_v2.py` / `usage_api.py` / `ONE_CLICK_START.ps1` / `ensure_base_services.ps1` / `service_watchdog.ps1` / `orchestrator_prod*`；仅 1 个工作树（`main` @ `ddb5175`），无 stash、无 tag。仓库内容为 LMC 自身（C# Guard/Console/ControlCli）与测试。 |
| 其他工作树 / 备份 / 历史交付 | `git worktree list` 仅主工作树；`round_u02_dynamic_v35\rollback\u02_pre_baseline_20261230\` 只有 yaml + orchestrator json 快照；`round_u03/u04` 目录下无控制面源码。 |
| 全盘文件名搜索（`D:\project`、用户目录 `Documents|Desktop|Downloads`、`E:\migrated`） | 命中仅：生产根 `ensure_base_services.ps1` / `service_watchdog.ps1` / `watchdog_maintenance.ps1`（U03 重建物）、配置、日志、DB、以及本轮 `round_u05_control_plane_recovery\recovery\` 重建物。 |
| U04 已核查（沿用） | `E:\migrated\ChatGPT\qwen4\.git` 被掏空；各 `__pycache__` 为空；无 zip/7z/tar 备份；`vssadmin list shadows` 被拒（非管理员）。 |

**结论**：原件不可恢复；按契约重新实现，不冒充原件。

---

## 3. 复用评估：LMC Guard / WinSW / Task Scheduler / llama-swap

| 候选 | 实际检查 | 结论 |
|---|---|---|
| **LMC Guard**（`vendor\Local-Model-Conductor\src\Guard\...`，.NET 10，Named Pipe 控制面） | 具备 drain、FIFO 排队、失败回滚、预检安全门、外部进程保护等成熟能力；但其控制面是 Named Pipe + Guard 自有 HTTP/SSE 契约，**没有** 19090 的 `/v1/llm/idle`、`/v1/llm/idle/load|unload`、`/v1/llm/tier`、`/v1/gpu/yield|claim|force-release`、`/gate/health|status`、`lifecycle.counters/last_unload.steps` 等字段；直接替换会破坏 Codex、Open WebUI 及现有客户端（用户要求接口不变）。 | **不直接替换**。复用其设计原则：单实例、健康门控、请求排空、失败回滚、状态持久化。 |
| **WinSW** | 本机 PATH 无 `winsw`，LMC 仓库也未内置；引入需管理员安装 .NET 服务宿主 + 改部署拓扑，且健康检查/排空/回滚仍要自己实现。 | 不引入。 |
| **Windows Task Scheduler** | 现有任务：`LocalAI-Qwen4-BaseServices-Watchdog`（**Running**，每 7 s 跑 `service_watchdog.ps1 -IntervalSeconds 7 -FailuresBeforeAction 3`）、`LocalAI-Qwen4-BaseServices-Logon`（Ready，登录跑生产根 `ensure_base_services.ps1`）、`LlamaServer-8082-OpenWebUI-3001-UserLogon`（Ready）、`Qwen4FinishMigration`（**Disabled**，未动）、`R02 Usage API 19091 Watchdog`（Disabled）。 | 不新建计划任务、不动现有任务；`service_watchdog.ps1` 继续作为故障自愈入口，仅把其调用的 `ensure_base_services.ps1` 换成可用的恢复版（切换阶段做）。 |
| **llama-swap v275** | 保留 `/unload`、`/api/models/unload/{id}`、`/api/models/pause`、`/api/profiles/active` 管理面，由 Coordinator 调用；不重写其进程/模型管理。 | 直接复用。 |
| **现有 `ensure_base_services.ps1` 的 WMI detached spawn + 命名 Mutex 模式**（U03 重建） | 已验证可用（U04 记录）。 | 复用该模式重建 6 个脚本（`Start-DetachedCmd` = WMI `Win32_Process.Create`，`Local\LocalLLMManager.EnsureBaseServices.<apiPort>` / `OneClickStart.<apiPort>` 命名互斥）。 |

---

## 4. 重建清单（`recovery\`）

| 文件 | 行数 | 说明 |
|---|---:|---|
| `control_plane\__init__.py` | 6 | 包标记（`REIMPLEMENTED_FROM_API_CONTRACT`） |
| `control_plane\common.py` | 154 | 原子 JSON 写、jsonl 追加、`port_open`、`http_json`、GPU 查询、心跳线程、`pid_alive` |
| `control_plane\usage_recorder.py` | 256 | 生产 `usage_log` 23 列 schema；后台单写线程 + 队列 + 批量提交；`extract_usage_from_body`（JSON / SSE 尾包） |
| `control_plane\gate_v2.py` | 648 | 19012 内部 Gate + 19000 公共 Gate：1:1 实时转发、SSE 分块、客户端断开后后台 drain（`drain_cap_s`）、生产 key 注入、`/gate/health|status`、统计计数 |
| `control_plane\coordinator.py` | 1361 | 19090 API：`/health`、`/v1/llm/idle`、`/v1/llm/idle/load|unload`、`/v1/llm/tier`、`/v1/gpu/yield|claim|force-release`、`/v1/models`、idle 状态机、broker 租约、状态持久化 `coordinator_state.json`、tier 回滚 |
| `run_coordinator_v2.py` | 15 | Coordinator 入口（`--config --wait-budget --no-ensure-llm --no-manage-swap --mock-gpu --host --port`） |
| `usage_api.py` | 280 | 19091 只读查询：`/usage/health`、`/usage/summary`（range/group_by/coverage/notes；`/usage/stats` 404） |
| `scripts\launcher_common.ps1` | 143 | 共享函数：WMI detached spawn、命名 Mutex、端口占用/健康探针、`Get-DefaultProdRoot`、`Resolve-PythonExe` |
| `scripts\ONE_CLICK_START.ps1` | 165 | 冷启动入口：Coordinator+Gate → llama-swap → usage_api → Open WebUI（不重启健康服务；`-NoEnsureLlm` / `-CoordinatorOnly` / `-Skip*`） |
| `scripts\ensure_base_services.ps1` | 148 | 参数化重建：4 个常驻服务独立幂等拉起（watchdog 调用入口） |
| `scripts\usage_api_start.ps1` | 72 | usage_api 幂等启动（`-Port` / `-DbPath`） |
| `scripts\llama_swap_start.ps1` | 82 | llama-swap v275 幂等 detached 启动（不加载模型，ttl=0 语义） |
| `scripts\ensure_openwebui_3001.ps1` | 70 | 复用 `E:\openwebui_prod\launch_open_webui.ps1`，回退 `bootstrap_serve.py` |
| `config\orchestrator_prod_p2.template.json` | 142 | 生产配置模板（`{{PROD_ROOT}}` / `{{SWAP_API_KEY}}` / `{{OPERATOR_TOKEN}}` 等占位） |
| `config\llama-swap-prod.template.yaml` | 117 | llama-swap 生产模板（4 档，256K ctx，`--kv-host-budget auto`） |
| `requirements.lock` | 9 | CPython 3.12；**零第三方 Python 依赖**；PowerShell 5.1+；外部二进制复用不 vendoring |

测试资产：`tests\run_isolated_tests.py`（16 项）、`tests\mock_llama_swap.py`（mock llama-swap + Seppia 双 tier 后端）、`tests\test_prod_config_compat.py`（真实配置只读兼容）。

---

## 5. 关键实现决策

1. **单实例、端口独占**：Windows 下 `ThreadingHTTPServer.allow_reuse_address = False`；重复启动直接 bind 失败退出，不干扰在跑实例（测试 14）。
2. **线程模型**：`ThreadingHTTPServer` 每请求一线程；SSE 1:1 实时写出；客户端断开后继续 drain 上游至 `drain_cap_s`（默认 300 s），计入 `client_aborts` / `drained_after_abort`（测试 7）。
3. **状态持久化**：`coordinator_state.json` 原子写（`tmp` + `os.replace`）；重启时按端口探测采用已加载 tier、重建 broker token、旧 broker 标 stale（测试 11）。
4. **健康门控与回滚**：上游 503 / 后端不可达 → 不置 `LLM_ACTIVE`，写 `last_error`，恢复后成功（测试 12）；tier 切换失败自动回滚（测试 13）；manual unload 受 `idle_lifecycle_blocked` 409 约束（测试 2）。
5. **usage 记录（本轮修复的根因）**：同步 `INSERT + commit` 在忙盘上 0.3–1.9 s/次、锁等待峰值 3.5 s（见 `logs\isolated_20261230-233612\main\coordinator.out.log` 的 `[usage] slow record ...`），导致响应线程被 SQLite 阻塞、并发 Agent 相互拖慢、usage 行可见延迟 1.3–7 s。改为：**单后台 `usage-writer` 线程**从 `queue.Queue(maxsize=20000)` 取行，一次 `executemany` ≤500 行后 `commit`；连接 `PRAGMA journal_mode=WAL` + `synchronous=NORMAL` + `busy_timeout=5000`。请求线程 `record()` 只做 `put_nowait`。进程崩溃不丢已提交数据；仅 OS 崩溃/断电可能丢最后一批（正常 <1 s）。
6. **`usage_db` 推导**：生产 `orchestrator_prod_p2.json` 没有 `service.usage_db`（U04 已核实）→ 由 `<ProdRoot>\config\<file>` 推导 `<ProdRoot>\usage\usage.db`；`service.usage_db` 显式存在时以其为准（测试 harness 用显式值）。
7. **默认 tier**：生产配置无 `active_tier` → 按现网已加载档默认 `abliterated_vision256k`（`qwen4-abliterated-vision-256k`，ctx 262144，supports_vision）。
8. **密钥不落盘**：模板仅 `{{SWAP_API_KEY}}` / `{{OPERATOR_TOKEN}}` 占位；生产 `swap_api_key` 与 `reservation.operator_token` 不进模板、不进文档、不进 Git；`usage_api.py` 以 `?mode=ro` 只读打开 `usage.db`。
9. **路径脱敏**：启动器默认 `$ProdRoot` 由 `$env:USERPROFILE\Documents\ChatGPT\qwen4\local_ai_final_production` 推导（`Get-DefaultProdRoot`），不内嵌用户名；测试脚本用 `Path.home()`。
10. **不健康端口不杀**：`ensure_*` 遇到被非健康进程占用的端口只报错（`ERROR port occupied by unhealthy pid=... (not killed)`），不杀进程。

---

## 6. 验收测试证据

### 6.1 隔离契约测试（`evidence\isolated_test_results.json`，2026-12-30 23:41:53 → 23:43:20，16/16 PASS）

| # | 测试 | 结果 | 耗时 s | 覆盖点 |
|---:|---|---|---:|---|
| 1 | contract_health_gate_and_models | PASS | 0.453 | `/health` 19 键、`/gate/health` 26 个 stats 键、`/gate/status`、`/v1/models` → `local-coder` |
| 2 | manual_unload_blocked_then_open_idle | PASS | 0.469 | 409 `idle_lifecycle_blocked`；`POST /v1/llm/idle` 生效 |
| 3 | idle_load_and_loaded_tier_adoption | PASS | 0.625 | `/v1/llm/idle/load` → `LLM_ACTIVE`、`loaded_tier=tier256`、broker token、19151 等端口 |
| 4 | chat_nonstream_usage_and_key_injection | PASS | 2.156 | 非流式 chat、生产 key 注入上游、`usage_log` 行（10/2 tokens、client、stream=0） |
| 5 | sse_streaming_realtime_and_usage | PASS | 0.641 | SSE 分块实时性、`[DONE]`、尾包 usage 入库（stream=1、10/2） |
| 6 | concurrency_1_2_3_4_agents | PASS | 2.281 | 1/2/3/4 路并发，mock 观测到 4 路同时活跃 |
| 7 | client_abort_sse_drain | PASS | 0.812 | 客户端断开 → `client_aborts`/`drained_after_abort` +1，inflight 归零，上游 SSE 完成 |
| 8 | idle_lifecycle_auto_unload | PASS | 3.063 | idle 到期自动卸载：`park → unload → verify → broker_release` |
| 9 | gpu_yield_claim_force_release | PASS | 3.094 | 503 `GPU_RESERVED`、claim 校验、`force-release`（operator_token） |
| 10 | usage_api_contract_and_summary | PASS | 0.297 | `/usage/health`、`/usage/summary`（range/group_by/coverage/notes）、`/usage/stats` 404 |
| 11 | restart_state_and_loaded_tier_recovery | PASS | 2.343 | 重启后采用已加载 tier、新 broker pid/token、generation 递增、状态恢复 |
| 12 | load_failure_no_false_active_and_recovery | PASS | 3.344 | 上游 503 / 后端宕机 → 不误报 ACTIVE；恢复后成功 |
| 13 | tier_switch_and_rollback_on_load_failure | PASS | 5.172 | tier 切换、失败自动回滚 |
| 14 | duplicate_coordinator_rejected_without_disruption | PASS | 0.687 | 重复启动被拒、不干扰在跑实例 |
| 15 | launcher_cold_start_and_idempotent | PASS | 29.484 | WMI detached 冷启动；第二次 `ALREADY_RUNNING`、PID 不变 |
| 16 | launcher_fault_recovery | PASS | 22.688 | 杀 Coordinator / usage_api 后 `ensure_base_services.ps1` 拉起新 PID |

### 6.2 真实生产配置只读兼容（`evidence\prod_config_compat.json`）

- 读取生产 `orchestrator_prod_p2.json`（sha256 `75619b99d0ab2eb1721744facbb9822a5d1c0c10aa1c039389060743e70afd14`，7009 B）→ 脱敏副本写入 `<work>\ProdRoot\config\orchestrator_prod_p2.json`（动态端口、假密钥、全部外发路径重定向、去掉 hermes/comfy/media 段）。
- 以 `--no-ensure-llm --no-manage-swap --mock-gpu` 启动：`state=LLM_STANDBY`；`tier=abliterated_vision256k`；`ctx=262144`；四档 ctx `{256k:262144, 512k:524288, vision256k:262144, abliterated_vision256k:262144}`；`recorder active db=<ProdRoot>\usage\usage.db enabled=True`；`usage.db` 在该路径被创建。
- 生产端口监听 PID 前后完全一致：`19000/19012/19090 → 36744`，`19013 → 37332`，`19091 → 33516`，`19151 → 39348`，`3001 → 28788` → `production_ports_untouched=true`。

### 6.3 生产状态快照（`evidence\production_status_snapshot.json`，23:40:45 只读采集）

- 19090 `/health`：`state=LLM_ACTIVE`，`generation=878`，`llm={adapter:llama_swap, loaded:true, gateway_ready:true, inflight:0}`，`loaded_tier=abliterated_vision256k`（`qwen4-abliterated-vision-256k`，19151，vision），`tier.ctx=262144`；`lifecycle.enabled=false, keep_resident=true, idle_s=5400, phase=IDLE`。
- 19091 `/usage/health`：`{ok:true, rows:30241, enabled:true}`；19012/19000 `/health` → `OK`；19013 `/health` → `OK`；3001 `/health` → `{"status":true}`。
- 生产文件哈希：`llama-swap-prod.yaml` sha256 `b3f674d0be92686416ff5adaccedf3e5fcc4448c6f598b2f66164c61c31a17b1`；`usage\usage.db` sha256 `5c7b94f80f254c36274a02310a9564562b400cf5bf4e53bda3eb64049c8aa9a2`。
- `Qwen4FinishMigration`：`Status: Disabled`（未改）。

---

## 7. 限制与风险

1. **重新实现 ≠ 原件**：字段名/状态码/行为按 U04 记录的在线探针 + 本轮隔离测试对齐，但未在真实 llama-swap/Seppia 上做端到端加载/卸载演练（本轮按要求只用隔离端口 + mock 后端，避免抢占生产 GPU 与端口）。
2. **真实 GPU broker 未演练**：`/v1/gpu/yield|claim|force-release` 与 `min_free_for_llm_mb=12800` 的 GPU 释放路径仅在 mock GPU 下验证了协议面；生产切换后需在维护窗口内用真实 GPU 验证 `load → unload` 的 `last_unload.steps`（park/unload/verify/broker_release）。
3. **切换会中断在途请求**：Coordinator 进程重启会丢失内存中的 generation / inflight 计数，正在进行的请求会被断开；必须在**无活动任务**（inflight=0 且确认无 Codex 会话）的窗口内切换。
4. **运行时 idle 状态与配置文件不一致**：生产配置文件中 `llm.idle.enabled=true, idle_s=1800`，而现网内存中为 `enabled=false, keep_resident=true, idle_s=5400`（U04 运行时通过 `POST /v1/llm/idle` 改过）。切换后需按现网值重新 `POST /v1/llm/idle {"enabled":false,"keep_resident":true,"idle_s":5400}`，否则重建 Coordinator 会按文件值启用 idle 自动卸载。
5. **usage 异步写**：进程被强杀时最多丢失队列中未提交的行（正常 <1 s，≤500 行/批）；OS 崩溃/断电可能丢最后一批。usage 是统计用途，可接受。
6. **生产 watchdog 仍在等待缺失脚本**：`service_watchdog.ps1` 每 7 s 检查一次，3 次失败后调用生产根 `ensure_base_services.ps1`，后者需要 `ONE_CLICK_START.ps1`（缺失）、`production_candidate\usage_api_start.ps1`（缺失）、`ensure_openwebui_3001.ps1`（缺失）——即当前生产控制面仍是单点故障；切换阶段需部署恢复包并让 watchdog 使用恢复版 `ensure_base_services.ps1`。
7. **未验证项**：WinSW/Task Scheduler 新服务化未实施（按评估结论不引入）；`usage_api` 的 `/usage/summary` 聚合口径按 U04 记录的字段形状实现，未对 3 万行生产库做逐字段数值对拍（只读打开，不修改生产 DB）。

---

## 8. 交付物

| 路径 | 内容 |
|---|---|
| `recovery\` | 重建源码（Python + PowerShell）、模板、依赖锁定、`manifest.sha256` |
| `tests\` | 16 项隔离契约测试、mock 后端、真实配置只读兼容测试 |
| `evidence\isolated_test_results.json` | 16/16 测试明细（时间、耗时、关键回显） |
| `evidence\prod_config_compat.json` | 真实生产配置只读兼容结果 + 生产端口 PID 前后对照 |
| `evidence\production_status_snapshot.json` | 生产只读状态快照（端口 PID、health、文件哈希、任务状态） |
| `docs\U05_REPORT.md` | 本报告 |
| `docs\U05_RECOVERY_PACKAGE.md` | 恢复包清单、安装/冷启动手册、文件摘要 |
| `docs\U05_SWITCH_AND_ROLLBACK.md` | 生产切换与回滚方案（待批准，未执行） |
| `docs\U05_LOCAL_RECORD_SYNC.md` | 本地研发记录同步 |
| `docs\issue16_u05_comment.md` | GitHub Issue #16 评论正文 |
| GitHub 分支 `u05/control-plane-recovery` | 脱敏后的 `recovery/u05/` 源码 + `docs/u05/` 文档 |
