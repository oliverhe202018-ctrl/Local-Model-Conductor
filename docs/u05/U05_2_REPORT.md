# U05.2 · 正式恢复生产控制面 — 执行报告

日期：2026-12-31（01:02 – 01:37）　工作目录：`round_u05_control_plane_recovery\`
授权：方案 2（完整恢复生产控制面；接受旧 Coordinator 原件及其运行状态无法原样恢复的风险）。
结论：**完整控制面已切换上线并通过真实验收**；独立冷启动演练、watchdog 自动自愈演练、应急回退（emergency_gateway）演练全部通过。
模型与引擎全程未动：A0 + Seppia v0.7.0 + `kv-host-budget auto` + 256K，19013 / 19151 / 3001 PID 全程未变。

## 1. 事实基线（切换前）

- 旧 Coordinator / GateV2 / usage_api 进程早已退出（00:22:40 起 19000/19012/19090/19091 不可达），本轮未执行任何“停止旧进程”动作。
- 旧源码不可恢复 → 当前运行的是 `recovery\` 重建版（**重新实现，非原件**；接口字段兼容 ≠ 行为完全等同原件）。
- 生产配置未改：`orchestrator_prod_p2.json` sha256 `75619b99d0ab2eb1721744facbb9822a5d1c0c10aa1c039389060743e70afd14`；`llama-swap-prod.yaml` sha256 `b3f674d0be92686416ff5adaccedf3e5fcc4448c6f598b2f66164c61c31a17b1`。
- 切换前快照：`evidence\u052_pre_switch.json`（usage rows 30241；旧 ensure_base_services `4c67b775…`、service_watchdog `7dea5b12…`、watchdog_maintenance `2dab321b…`）。

## 2. 本轮代码改动（`recovery\`，20 文件，manifest 20 项 `bad=[]`）

| 文件 | 改动 |
|---|---|
| `control_plane\responses_compat.py` | 删除 `_clip`：local_shell_call/output、web_search_call、compaction、未知 item、agent_message 等 note **全文保留**，不再静默截断历史内容 |
| `control_plane\gate_v2.py` | 非流式 Responses `transform_json` 不再受 4MB `buf_cap` 截断（完整缓冲后转换） |
| `emergency\emergency_gateway.py` | `/health`、`/gate/health` 增加 CoordinatorV2 形状字段 `tier{tier}`、`llm{adapter,loaded,gateway_ready,inflight}`（保留 `emergency:true`、`mode:emergency_gateway`），使生产 watchdog `Test-Coordinator` 在应急兜底期间判定 19000 入口健康 |
| `scripts\ONE_CLICK_START.ps1` | 末尾新增应急兜底：完整启动失败（exit≠0）且 19090 仍 closed → 调用 `emergency_recover.ps1`；成功则输出 `EMERGENCY_FALLBACK_ACTIVE` 并 exit 0 |
| `scripts\ensure_base_services.ps1` | 识别 `EMERGENCY_FALLBACK_ACTIVE` 并如实记日志；末尾同样的最后防线兜底（仅 19090 closed 时） |
| `scripts\restore_full_control_plane.ps1` | **新增**：仅在 19090 属主为 `emergency_gateway.py` 时，短暂暂停 watchdog → 只停该应急进程 → `ONE_CLICK_START.ps1 -NoEnsureLlm` → 校验 `/health` 为完整 Coordinator 形状（无 `emergency`）→ 恢复 watchdog |

## 3. 部署（已执行）

1. 备份：`<Prod>\rollback\u05_2_pre_switch_20261231-010249\`（config×2、ensure_base_services、service_watchdog、watchdog_maintenance、watchdog_state）。
2. 恢复包复制到 `<Prod>\control_plane_recovery\`（20 文件，manifest 校验 `bad=[]`）。
3. 旧 `ensure_base_services.ps1` 备份为 `<Prod>\ensure_base_services.u03.bak.ps1`；写入 5 个薄 forwarder（`ONE_CLICK_START.ps1`、`ensure_base_services.ps1`、`ensure_openwebui_3001.ps1`、`llama_swap_start.ps1`、`production_candidate\usage_api_start.ps1`），均只转调 `control_plane_recovery\scripts\*`。
4. watchdog 暂停 30 分钟后执行 `ONE_CLICK_START.ps1 -NoEnsureLlm`：Coordinator STARTED（19090/19012/19000）、usage_api STARTED（19091）、llama-swap / Open WebUI `ALREADY_RUNNING`（PID 37332 / 28788 未变）。
5. `POST http://127.0.0.1:19090/v1/llm/idle` 写回 `{"enabled":false,"keep_resident":true,"idle_s":5400}`。
6. 切换后状态：`state=LLM_ACTIVE`、`tier=abliterated_vision256k`、`ctx=262144`、`loaded=true`、`gateway_ready=true`；19000 `/v1/models` 含 `local-coder`；19091 `ok=true`；3001 `status=true`。

## 4. 真实验收（`tests\u052_prod_verify.py`，经 19000 → 19013 → 19151 真实 Seppia v0.7.0 + A0）

证据：`evidence\u052_prod_verify.json`（`ok=true`，7/7 项 PASS；中间失败版保留为 `u052_prod_verify_run3.json`、`run4.json`）。

| 用例 | 结果 |
|---|---|
| Codex 原生多 Agent 流（`agent_message` + `apply_patch` 自定义工具） | 200，17 events，attempts=1，`custom_tool_call` 带完整 patch 文本，`response.custom_tool_call_input.delta/done` 正常，ttfb 0.203 s / total 0.547 s |
| Codex 历史会话恢复（35 items，单条 175,000 字符） | 200，completed，input_tokens 50,875 / cached 50,871，0.97 s，无截断 |
| Hermes 流式 + 工具 + include_usage | 200，8 chunks，含 usage，`[DONE]`，ttfb 0.187 s |
| Open WebUI 非流式 | 200，`HELLO`，model `qwen4-abliterated-vision-256k` |
| 工具调用 | 200，`finish_reason=tool_calls`，`get_weather {"city":"Paris"}` |
| 跨会话 KV 复用（~25K，随机码） | A1 9.985 s（答对）→ A2 10.157 s → 静置 30 s 后 **checkpoint reused 25178/25183** 1.156 s → B1 9.969 s（答对）→ B2 9.859 s → 静置 30 s **checkpoint** 0.234 s → A3 **parked reused 25178** 0.266 s |
| 128K 长上下文 | 129,440 prompt tokens；turn1 prefill 50.788 s / 51.125 s 答对；turn2 51.751 s；静置 35 s 后 **checkpoint reused 129425/129430，prefill 0.044 s**，0.25 s |

- usage rows 30313 → 30328；gate stats：`requests=204, upstream_error=0, cuda_faults=0, responses_compat_adapted=27, responses_compat_rejected=0, model_alias_rewritten=87`。
- usage recorder：`written=87, pending=0, write_errors=0, thread_alive=true`。
- 备注：`max_tokens=16` 的 chat 可能全被 reasoning 吃掉（`content=""`、`reasoning_tokens=16`），不是网关故障。

## 5. Watchdog 恢复与故障自愈演练

- `watchdog_maintenance.ps1 -Resume`；重启计划任务 `LocalAI-Qwen4-BaseServices-Watchdog`（PID 20604 → 38112；`consecutive_recovery_failures=0`，4 服务 healthy）。
- 演练：`taskkill /F /PID 14024`（Coordinator）→ 01:29:20 unhealthy → 01:29:50 `recovery_start` → 01:30:01 `recovery_ok`（11 s）→ 01:30:12 healthy；**47.6 s 后恢复**，新 Coordinator PID 2292；19013/19151/3001/19091 PID 未变；恢复后 `state=LLM_ACTIVE, loaded=true`，lifecycle 持久化生效（`enabled=False keep_resident=True idle_s=5400`）。证据：`evidence\u052_fault_recovery_drill.json`（`ok=true`）。

## 6. 独立冷启动演练（`tests\u052_cold_start_drill.py` → `evidence\u052_cold_start_drill.json`，`ok=true`）

| 步骤 | 结果 |
|---|---|
| 暂停 watchdog 15 min | 已暂停 |
| 停止重建版 Coordinator（PID 2292）与 usage_api（PID 2864） | 19000/19012/19090/19091 全部 closed；19013=37332、19151=39348、3001=28788 仍在（PID 未变） |
| `<Prod>\ONE_CLICK_START.ps1 -NoEnsureLlm` | rc=0，15.83 s：`coordinator STARTED pid=5872`、`llama_swap ALREADY_RUNNING pid=37332`、`usage_api STARTED pid=23440`、`openwebui ALREADY_RUNNING pid=28788` |
| 健康检查 | `state=LLM_ACTIVE`、`tier=abliterated_vision256k`、`loaded=true`、`gateway_ready=true`、无 `emergency`；`/gate/health` ok；`/v1/models` 含 `local-coder`；19091 `ok=true`；3001 `status=true` |
| 最小 chat（19000） | 200，`PONG`，0.922 s |
| 恢复 watchdog | 12 s 后 4 服务 healthy（coordinator pid=5872、usage_api pid=23440），`consecutive_recovery_failures=0` |

## 7. 应急回退机制（要求 7）与演练

- 自动兜底：`ONE_CLICK_START.ps1` / `ensure_base_services.ps1` 在完整启动失败且 19090 仍 closed 时自动调用 `emergency_recover.ps1`（只启动 llama-swap/模型仅当端口 closed；不杀任何健康进程）。隔离验证：`tests\test_emergency_fallback_isolated.py` → `evidence\u052_emergency_fallback_isolated.json`（`ok=true`；临时恢复包删去 `run_coordinator_v2.py` 强制失败，两条路径均输出 `EMERGENCY_FALLBACK_ACTIVE`，应急网关 `/health` 具 watchdog 形状）。
- 生产演练（`evidence\u052_cold_start_drill.json` → `drills.emergency_floor`）：暂停 watchdog → 仅停 Coordinator（PID 5872）→ `emergency_recover.ps1` rc=0，3.36 s → 应急网关 PID 32852 接管 19090/19000/19012，`/health` = `mode=emergency_gateway, emergency=true, state=LLM_ACTIVE, tier=abliterated_vision256k, llm.loaded=true`（watchdog 形状成立），`/gate/health` ok，`/v1/models` 含 `local-coder`，chat 200 `PONG`（0.719 s）；19013/19151/3001 PID 未变。
- 恢复完整控制面：`restore_full_control_plane.ps1` rc=0，14.24 s → `RESTORED_FULL_CONTROL_PLANE pid=27860`，`state=LLM_ACTIVE`、无 `emergency`，19091/3001/19000 全部正常，chat 200；watchdog 恢复后 4 服务 healthy。

**应急路径限制（必须知悉）**：emergency_gateway 无状态——不提供 usage 落库（19091 仍由独立 usage_api 提供，但无新写入）、无 lifecycle/idle/GPU yield/claim 控制（`/v1/llm/*` 控制端点返回 503 `emergency_gateway_control_disabled`）、不切换 tier。它只是 19000 推理入口的“回滚地板”；完整控制面通过 `restore_full_control_plane.ps1` 恢复。

## 8. 当前生产状态（2026-12-31 01:37）

| 端口 | 组件 | PID | 说明 |
|---|---|---|---|
| 19090 / 19012 / 19000 | 重建版 Coordinator + GateV2 | 27860 | `state=LLM_ACTIVE`，`tier=abliterated_vision256k`，ctx 262144，`loaded=true`，`gateway_ready=true` |
| 19091 | 重建版 usage_api | 23440 | `/usage/health` `ok=true`，rows 30330 |
| 19013 | llama-swap | 37332 | 本轮全程未动 |
| 19151 | Seppia v0.7.0 + A0（256K，`kv-host-budget auto`） | 39348 | 本轮全程未动 |
| 3001 | Open WebUI | 28788 | 本轮全程未动 |

- watchdog 计划任务 Running，4 服务 healthy，`consecutive_recovery_failures=0`，`recovery_count_today=1`，无 maintenance 暂停。
- `Qwen4FinishMigration` 仍 Disabled；主机未重启；模型/引擎/yaml 未改。

## 9. 测试汇总（全部通过）

| 套件 | 结果 | 证据 |
|---|---|---|
| `tests\run_u051_tests.py`（含新增 `responses_history_no_truncation`） | 12/12 PASS | `evidence\u051_isolated_tests.json` |
| `tests\run_isolated_tests.py` | 16/16 PASS | `evidence\isolated_test_results.json` |
| `tests\test_responses_compat_unit.py`（含 `no_truncation`） | 7/7 PASS | `evidence\responses_compat_unit_tests.json` |
| `tests\test_emergency_fallback_isolated.py` | PASS | `evidence\u052_emergency_fallback_isolated.json` |
| `tests\u052_prod_verify.py`（真实生产） | ok=true 7/7 | `evidence\u052_prod_verify.json` |
| `tests\u052_cold_start_drill.py`（真实生产冷启动 + 应急演练） | ok=true | `evidence\u052_cold_start_drill.json` |
| watchdog 故障自愈演练 | ok=true | `evidence\u052_fault_recovery_drill.json` |

## 10. 限制与风险

- Coordinator / GateV2 / usage_api / 启动器为**重新实现**；已验证接口契约与关键行为（Responses 兼容、CUDA sticky 自愈、admission 互斥、usage 落盘、SSE 排空、应急兜底），但不等同于原件全部行为。
- 旧原件及其内存状态无法原样恢复（已获方案 2 授权）。
- 应急网关为无状态兜底：期间无 usage 写入、无 lifecycle/GPU 调度控制；watchdog 会把应急网关判为 healthy（`emergency:true` 可区分），需人工执行 `restore_full_control_plane.ps1` 回到完整控制面。
- 回滚落点：`<Prod>\rollback\u05_2_pre_switch_20261231-010249\`（配置 + 旧脚本 + watchdog 状态）；详见 `U05_SWITCH_AND_ROLLBACK.md` §7。