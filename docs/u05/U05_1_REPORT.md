# U05.1 · 生产控制面兼容补齐与切换验收报告

日期：2026-12-31　工作目录：`D:\project\本地模型管理\round_u05_control_plane_recovery\`

## 1. 结论摘要

| 项 | 结果 |
|---|---|
| U05.1 隔离验收 | **通过**：`run_u051_tests.py` 11/11 PASS；原 U05 隔离契约 16/16 PASS；Responses 兼容单元测试 6/6 PASS。 |
| 真实后端兼容 | **通过**：隔离 Coordinator 接管已加载的真实 `llama-swap` 19013 / Seppia 19151；`loads=0, unloads=0`；Open WebUI、Hermes、Codex Responses 全部 200；生产 19013/19151/3001 PID 未变。 |
| 生产切换 | **未执行**。按 U05.1 要求，正式切换前必须获得对“旧控制面不可恢复”风险的明确授权。 |
| 生产当前状态 | **旧控制面已不可用（阻塞）**：19000/19012/19090/19091 自 2026-12-31 00:22:40 起不可达；旧 Coordinator/usage_api 进程已不存在；llama-swap 19013、Seppia 19151、Open WebUI 3001 仍在线。该状态早于本轮首条测试命令（00:34），本轮未停止/重启任何生产进程。 |
| 硬约束 | A0 + Seppia v0.7.0 + `kv-host-budget auto`；上下文 262144；Vision/工具调用/多轮/KV 保留；19000 与 `local-coder` 不变；`Qwen4FinishMigration` 仍 Disabled。 |
| 原件 vs 重实现 | 旧 Coordinator/GateV2/usage_api/启动器以及旧 V13.3 `responses_compat.py` 原件均缺失。本轮 `responses_compat.py` 为 **U05.1 重新实现**；Coordinator/GateV2 的 CUDA/准入/usage 增强也是重实现。接口字段兼容不等同于原件行为兼容，结论仅基于实测。 |

## 2. 阻塞发现：生产控制面在 U05.1 开始前已停止

`evidence\production_outage_snapshot.json`（2026-12-31 00:42:49 只读采集）：

| 端口 | 组件 | 当前状态 |
|---|---|---|
| 19000 | 公共 GateV2 | **未监听**（connection refused） |
| 19012 | 内部 GateV2 | **未监听** |
| 19090 | Coordinator API | **未监听**（connection refused） |
| 19091 | usage_api | **未监听**（connection refused） |
| 19013 | llama-swap v275 | 监听，PID 37332 |
| 19151 | Seppia v0.7.0 + A0 | 监听，PID 39348 |
| 3001 | Open WebUI | 监听，PID 28788，`/health` 200 |

生产 `watchdog_state.json` 记录：

- `coordinator` 与 `usage_api` 的 `last_change = 2026-12-31T00:22:40`，随后连续失败至 76 次；
- `watchdog_events.log` 于 `00:38:33` 记录 `recovery_giving_up`（backoff ceiling reached; operator attention required）；
- `service_watchdog.ps1` 仍运行，但自动恢复无法恢复旧控制面。

**影响**：Codex / Open WebUI 通过 19000 的请求当前会失败；模型引擎本身仍在线，未发生模型/GPU 变更。  
**边界**：本轮没有停止旧 Coordinator，也没有启动新的生产控制面；生产恢复/切换需要按第 8 节获得明确授权后执行。

## 3. 恢复原件与重实现边界

| 资产 | 来源 | 说明 |
|---|---|---|
| `recovery\control_plane\responses_compat.py` | **U05.1 重实现** | 依据 Codex 会话 trace、Seppia v0.7.0 实测探针（`evidence\probe_seppia_responses.json`、`probe_seppia_stream.json`）重建；不是旧 V13.3 源码。 |
| `recovery\control_plane\gate_v2.py`、`coordinator.py`、`usage_recorder.py` | U05 重实现 + U05.1 扩展 | 增加 Responses 适配、CUDA sticky 自愈、准入互斥、usage 写入失败/积压处理；不是旧生产源码。 |
| `recovery\emergency\emergency_gateway.py`、`scripts\emergency_recover.ps1` | **U05.1 新实现** | 独立于旧 Coordinator 与新 Coordinator/GateV2 的应急恢复路径；无状态、直通 llama-swap。 |
| `recovery\manifest.sha256` | 本轮更新 | 覆盖新增/修改后的恢复包文件；不包含测试与 `__pycache__`。 |

所有“通过”结论均来自隔离测试或真实后端实测，不把字段兼容宣称为原件行为兼容。

## 4. 逐项验收

### 4.1 Responses API 兼容（Codex 原生多 Agent / agent_message / 历史恢复 / 工具 / SSE）

实现要点（`responses_compat.py`）：

- 请求侧：`custom` 工具 → 单参数 `function`（`{"input": string}`，附 grammar）；`namespace` → 扁平化裸名 function；`web_search`/`local_shell`/`tool_search` 等不可调用工具丢弃并记录；`custom_tool_call` ↔ `function_call`、`custom_tool_call_output` ↔ `function_call_output`；`agent_message` → user message（保留文本、剥离 `encrypted_content`）；`reasoning` 保留 summary、剥离 `encrypted_content`；其他 Responses item 转为 note。
- 状态限制：`previous_response_id` 与 `background=true` 在到达 Seppia 前返回 400 `responses_compat_rejected`，不把不支持状态伪装成成功。
- 响应侧：非流式将 custom 工具的 `function_call` 改写为 `custom_tool_call` 并解包 `input`；流式将 `response.output_item.added/done`、`response.function_call_arguments.delta/done`、`response.completed/incomplete/failed` 改写为 `response.custom_tool_call_input.delta/done` 与 custom item，普通 function 工具事件原样透传。
- 别名保护：客户端发 `local-coder` 时，GateV2 重写为当前 tier model（生产为 `qwen4-abliterated-vision-256k`），避免 llama-swap 把 `local-coder` 指向未加载的 `qwen4-35b-256k`。

实测证据：

| 测试 | 结果 | 关键回显 |
|---|---|---|
| `test_responses_compat_unit.py` | 6/6 PASS | 请求改写、拒绝、普通请求不动、SSE 改写、非流式改写、input 文本提取 |
| `responses_codex_native_multiagent_stream` | PASS | 12 个 SSE 事件；出现 `response.custom_tool_call_input.delta/done`；上游工具名 `exec_command, apply_patch, list_threads`；`agent_message` 不再以原类型到达 Seppia；usage 行写入 `/v1/responses` |
| `responses_history_resume_and_nonstream` | PASS | 86 个 input item 的历史会话恢复，非流式返回 `function_call` / `exec_command` |
| `responses_stateful_rejected_before_upstream` | PASS | `previous_response_id` 与 `background` 均 400，`responses_compat_rejected` 计数 +2，上游未触达 |
| 真实后端 `codex_responses_stream` | 200 | 19 个事件，最终 `response.completed`，无 error |
| 真实后端 `codex_responses_nonstream` | 200 | `object=response`，`status=completed`，output 类型 `reasoning, message` |
| 真实后端 `stateful_rejected` | 400 | `responses_compat_rejected` |

限制：这是从 Codex trace 与 Seppia 探针重建的行为兼容层，不等同于旧 V13.3 实现；极端/未知 Responses item 采用保守 note 转换并记录，不静默丢弃正文。

### 4.2 CUDA sticky error、故障自愈、GPU yield/claim、卸载与准入互斥

实现要点：

- `detect_cuda_fault()` 仅在 HTTP ≥400 或错误 envelope / `response.failed` 中匹配 CUDA 错误，避免模型正文误触发。
- `begin_cuda_fault()` 立即关闭新请求准入并进入 PARKING；`run_cuda_recovery()` 强制 unload，成功后再 reload；只有 reload 成功且 tier 端口重新打开才恢复 ACTIVE，失败不误报。
- `unload_llm()` 取得 `op_lock` 后立即置 `_unloading=True`，关闭“inflight 检查 → PARKING”窗口；`gate_ensure_for_request()` 在卸载/让出/CUDA 恢复期间返回 503 `GPU_LLM_UNLOADING` 或 `GPU_RESERVED`，不把请求转发给正在拆除的引擎。
- GPU yield 先关闭准入、排空、unload，再生成 reservation；claim/force-release 后重新开放。

实测证据（`evidence\u051_isolated_tests.json`）：

| 测试 | 结果 | 关键回显 |
|---|---|---|
| `cuda_sticky_fault_unload_reload_selfheal` | PASS | 2 次 sticky CUDA 故障 → 2 次 recovery；`unload_calls=[0,1]`；恢复后 chat 200 |
| `unload_yield_admission_mutual_exclusion` | PASS | yield/unload 期间新请求 503 `GPU_LLM_UNLOADING`；reservation 期间 503 `GPU_RESERVED`；上游 chat 请求数不变；claim / unload 后恢复 |
| `upstream_down_selfheal` | PASS | 上游断开后自动恢复 `LLM_ACTIVE` |
| U05 原测试 `gpu_yield_claim_force_release` | PASS | yield/claim/force-release 全链路 |
| U05 原测试 `load_failure_no_false_active_and_recovery` | PASS | 加载失败不误报 ACTIVE，后端恢复后成功 |

### 4.3 usage recorder 写入失败、积压监控、关闭落盘

实现要点（`usage_recorder.py`）：

- `_write_batch()` 失败时 rollback、保留待写行、指数退避重试；fatal SQLite 连接错误自动重连并重建 schema；超过 `pending_max` 的尾部计入 `dead_letters/dropped`。
- 新增指标：`write_errors`、`write_retries`、`reconnects`、`dead_letters`、`max_queue_seen`、`backlog_events`、`last_write_ok_at`；`/gate/health.recorder` 暴露快照。
- `close()` 排空队列、join 写线程、必要时同步最终落盘，并返回 `close_report`（`written/pending/dropped/write_errors/queue_remaining/thread_alive`）。

实测证据：

| 测试 | 结果 | 关键回显 |
|---|---|---|
| `gate_health_exposes_usage_recorder` | PASS | `/gate/health.recorder` 含 queue/max_queue/backlog/written/pending/write_errors/closed 等字段 |
| `usage_recorder_close_flush` | PASS | 40 条入队，`close()` 后数据库 40 行；`ok=true, pending=0, queue_remaining=0, thread_alive=false` |
| `usage_recorder_write_failure_retry_backlog` | PASS | 持锁期间 `write_errors=4, write_retries=2, pending=150`；解锁后 150 行全部落盘；DROP TABLE 后 `reconnects=1`、schema 重建、再写入成功；`close()` 报告 `pending=0` |
| 真实后端 `recorder` | PASS | 4 条请求落盘，`write_errors=0, pending=0, dropped=0` |

### 4.4 真实 llama-swap / Seppia 协议兼容与接管已有后端

测试脚本：`tests\test_real_backend_compat.py`，证据：`evidence\real_backend_compat.json`。

隔离 Coordinator 使用动态 API/Gate 端口，读取生产配置副本但把 `swap_api_key` 清空，通过子进程环境变量 `U05_SWAP_API_KEY` 注入生产 key（不写入隔离配置、日志或 Git）；测试后扫描 `logs\` 与 `evidence\`，生产 swap key/operator token 命中数为 0。

结果：

- 接管：`state=LLM_ACTIVE`，`loaded_tier=abliterated_vision256k`（19151，`supports_vision=true`），`loads=0, unloads=0, cuda_faults=0`，reason `startup:adopted_loaded_tier`。
- `/v1/models`：200，包含 `local-coder` 与 `qwen4-abliterated-vision-256k`。
- Open WebUI 非流式 chat：200，返回 `model=qwen4-abliterated-vision-256k`，内容 `"4"`，usage 46/16。
- Hermes 流式 + tools + include_usage：200，10 个 chunk，usage 161/30，`tool_call_deltas=2`，包含 `[DONE]`。
- Codex Responses：流式 200 / 19 events / `completed`；非流式 200 / `object=response` / `completed`；stateful 请求 400。
- Gate 统计：`requests=7, responses_compat_adapted=2, responses_compat_rejected=1, model_alias_rewritten=4, upstream_error=0, cuda_faults=0`。
- 生产 PID 前后一致：19013→37332、19151→39348、3001→28788；19000/19012/19090/19091 在测试前后均已是未监听（见第 2 节）。

### 4.5 独立应急恢复路径

资产：

- `recovery\emergency\emergency_gateway.py`：纯 stdlib、无状态，监听 19090/19000/19012（可参数化），直通 llama-swap 并注入 swap key；支持 `/health`、`/v1/models`、`/v1/chat/completions`、`/v1/responses`；控制类 `/v1/llm/*`、`/v1/gpu/*` 返回 503 `emergency_gateway_control_disabled`；不启动/停止任何模型进程。应急路径同时把 `local-coder` 重写到已加载/活动 tier model，并复用纯叶子模块 `responses_compat.py` 适配 Codex custom 工具/agent_message/SSE。
- `recovery\scripts\emergency_recover.ps1`：19013 未开才调用 `llama_swap_start.ps1`；活动 tier 未开才经 llama-swap 触发加载；19090 未开才启动 emergency gateway；不杀健康进程；写入 `emergency_recover.jsonl`。

实测证据（`u051_isolated_tests.json`）：

| 测试 | 结果 | 关键回显 |
|---|---|---|
| `emergency_gateway_isolated` | PASS | 健康/模型/chat/SSE/Responses 200；`local-coder` 正确重写到 `qwen4-test-256k`（未落到 mock 的错误别名目标）；Codex custom tool + namespace + agent_message SSE 经应急路径改写为 custom_tool_call；控制端点 503；上游断开 502 + `upstream_ok=false` |
| `emergency_recover_script_isolated` | PASS | 首次：`llama_swap=noop`, `tier=load_via_llama_swap`, `gateway=started_emergency`；第二次：三项均 `noop`，网关 PID 不变（无重复进程） |

## 5. 复跑命令

```powershell
cd D:\project\本地模型管理\round_u05_control_plane_recovery
$py = 'G:\tools\python\cpython-3.12-windows-x86_64-none\python.exe'

& $py -B tests\run_u051_tests.py          # 期望 RESULT passed=11 failed=0
& $py -B tests\run_isolated_tests.py      # 期望 RESULT passed=16 failed=0
& $py -B tests\test_responses_compat_unit.py
& $py -B tests\test_prod_config_compat.py
& $py -B tests\test_real_backend_compat.py
```

## 6. 限制与风险

1. **旧控制面不可原样回滚**：旧 Coordinator/usage_api 源码缺失，进程已停止；无法恢复“原进程原实现”。回滚底线只能是应急网关（`emergency_gateway.py`）或重建版 Coordinator 的 STANDBY/ADOPT 模式；llama-swap 19013 与 Seppia 19151 未动。
2. **真实 GPU 生命周期未在维护窗口演练**：CUDA/yield/claim/load/unload 在 mock 后端验证；真实 GPU 的 `min_free_for_llm_mb`、broker 租约与 unload 步骤需在获授权后的维护窗口验证。
3. **应急路径能力边界**：无状态、无 usage 记录、无 GPU yield/claim/lifecycle；只用于恢复 19000/19012/19090 的推理入口，不是完整生产控制面。
4. **生产当前处于不可用状态**：19000/19012/19090/19091 未监听；在获得授权前不启动任何生产控制面。
5. **不泄露密钥**：`real_backend_compat.json` 与隔离日志中生产 swap key / operator token 扫描 0 命中；后续文档与 Git 不写入任何生产密钥。

## 7. 交付物

| 路径 | 内容 |
|---|---|
| `recovery\control_plane\responses_compat.py` | Responses API 兼容层（U05.1 重实现） |
| `recovery\control_plane\gate_v2.py`、`coordinator.py`、`usage_recorder.py` | U05.1 扩展后的重建控制面 |
| `recovery\emergency\emergency_gateway.py`、`scripts\emergency_recover.ps1` | 独立应急恢复路径 |
| `recovery\manifest.sha256` | 恢复包文件摘要（已更新） |
| `tests\run_u051_tests.py`、`tests\test_real_backend_compat.py`、`tests\test_responses_compat_unit.py` | U05.1 测试资产 |
| `evidence\u051_isolated_tests.json` | 11/11 隔离测试明细 |
| `evidence\isolated_test_results.json` | 16/16 U05 回归测试明细 |
| `evidence\real_backend_compat.json` | 真实 llama-swap/Seppia 兼容与接管证据 |
| `evidence\production_outage_snapshot.json` | 生产控制面停机只读快照 |
| `docs\U05_1_REPORT.md`、`docs\issue16_u05_1_comment.md`、`docs\pr_u05_1_body.md` | 本轮报告与 GitHub 文本 |

## 8. 生产切换裁决

**裁决：隔离验收通过，生产切换暂缓，待明确授权。**

原因不是技术验证失败，而是 U05.1 第 6 条要求的授权门尚未满足，且旧控制面已先行停止，使“原样回滚”不可用。当前建议二选一，均需先获得对“旧控制面不可恢复风险”的明确确认：

1. **应急恢复优先（恢复入口、最小变更）**：在维护窗口运行 `emergency_recover.ps1`，仅拉起无状态应急网关（19090/19000/19012），保持 19013/19151 不动；随后再安排完整控制面切换。代价：无 usage/lifecycle/GPU yield。
2. **完整控制面切换**：按 `U05_SWITCH_AND_ROLLBACK.md` 的备份与验证流程，启动重建版 Coordinator/GateV2 + usage_api；保持 `A0 + Seppia v0.7.0 + kv-host-budget auto`、ctx 262144、19000/`local-coder` 不变，`Qwen4FinishMigration` 保持 Disabled；切换失败时退回应急网关。

**授权前不执行**：不启动生产 19090/19091/19000/19012，不修改生产配置，不重启主机，不启用 `Qwen4FinishMigration`。
