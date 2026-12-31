# U05 · 生产切换与回滚方案（待批准，**未执行**）

> 本文件只是方案。本轮**没有**停止、重启、替换任何生产进程，没有重启主机，没有改动 `Qwen4FinishMigration`（仍 Disabled）。
> **U05.1 状态更新（2026-12-31 00:42）**：旧 Coordinator / usage_api 已于 **00:22:40** 不可达，19000/19012/19090/19091 当前未监听；llama-swap PID 37332、Seppia PID 39348、Open WebUI PID 28788 仍在线。A0 + Seppia v0.7.0 + `--kv-host-budget auto` + 256K 未变。当前不能按“旧进程仍在线”直接执行本文件第 3 节；需先确认授权并选择应急恢复或完整切换。

## U05.1 补充：应急恢复路径与不可原样回滚

旧 Coordinator / GateV2 / usage_api 的源码缺失，**旧进程停止后无法原样回滚**。回滚底线是：

1. **应急网关（最小恢复）**：`recovery\emergency\emergency_gateway.py`，由 `recovery\scripts\emergency_recover.ps1` 拉起。它只恢复 19000/19012/19090 的推理入口，直通 llama-swap 19013，不启动/停止模型进程；支持 chat、Responses、models，并把 `local-coder` 重写到已加载/活动 tier。无 usage 记录、无 lifecycle、无 GPU yield/claim。
2. **重建版控制面**：按本文件第 3 节启动 Coordinator/GateV2 + usage_api，接管已加载的 19151（STANDBY/ADOPT 或 ACTIVE）。

应急路径隔离验证已通过：`emergency_gateway_isolated`、`emergency_recover_script_isolated`（首次 `llama_swap=noop / tier=load_via_llama_swap / gateway=started_emergency`；第二次全部 `noop`，PID 不变）。证据见 `evidence\u051_isolated_tests.json` 与 `docs\U05_1_REPORT.md`。

**当前禁止动作（授权前）**：不要在 19090/19000/19012 启动任何新生产进程，不要停止 19013/19151/3001，不要修改生产配置，不要重启主机，不要启用 `Qwen4FinishMigration`。获得明确授权后再二选一执行：

```powershell
# 选项 A：应急恢复（无状态，最小变更）
powershell -NoProfile -ExecutionPolicy Bypass -File "D:\project\本地模型管理\round_u05_control_plane_recovery\recovery\scripts\emergency_recover.ps1"

# 选项 B：完整控制面切换（先备份，再按第 3 节执行；当前旧进程已不在，跳过停止旧进程步骤）
```

> 注意：生产旧进程已停止，本文件第 1 节的备份仍可做（配置/yaml/脚本未变），但第 3.4 节“停旧 PID”将取不到 PID；应直接进入第 3.5 节冷启动恢复版。执行前必须确认 `19013`/`19151`/`3001` 仍在监听，且 19090/19000/19012 无占用。

## 0. 切换对象与风险面

| 组件 | 端口 | 当前 PID | 切换动作 | 是否触碰 |
|---|---|---|---|---|
| Coordinator + GateV2 | 19090 / 19012 / 19000 | 36744 | 停止旧进程 → 启动恢复版 | **是** |
| usage_api | 19091 | 33516 | 停止旧进程 → 启动恢复版 | **是** |
| llama-swap v275 | 19013 | 37332 | 无（已健康，启动器只报 `ALREADY_RUNNING`） | 否 |
| Seppia v0.7.0（A0，256K） | 19151 | 39348 | 无 | 否 |
| Open WebUI | 3001 | 28788 | 无（已健康，启动器只报 `ALREADY_RUNNING`） | 否 |
| `orchestrator_prod_p2.json` / `llama-swap-prod.yaml` | — | — | 不修改（原样使用） | 否 |
| `LocalAI-Qwen4-BaseServices-Watchdog` 任务 | — | Running | 窗口内用 `watchdog_maintenance.ps1 -PauseMinutes` 暂停自愈，结束后 `-Resume` | 仅暂停/恢复 |

**前提（全部满足才可执行）**：① 人工批准；② 无活动任务：`19090 /health` 的 `llm.inflight == 0`、`/gate/status` 的 `inflight == 0`，且确认没有 Codex / Open WebUI 会话正在生成；③ 已备份下列文件；④ 维护窗口内不接受新请求。

## 1. 切换前备份（只读拷贝）

```powershell
$Prod = Join-Path $env:USERPROFILE "Documents\ChatGPT\qwen4\local_ai_final_production"
$Bak  = Join-Path $Prod "rollback\u05_pre_switch_$(Get-Date -Format yyyyMMdd-HHmmss)"
New-Item -ItemType Directory -Force -Path $Bak | Out-Null
Copy-Item -LiteralPath "$Prod\config\orchestrator_prod_p2.json" -Destination $Bak
Copy-Item -LiteralPath "$Prod\config\llama-swap-prod.yaml"       -Destination $Bak
Copy-Item -LiteralPath "$Prod\ensure_base_services.ps1"          -Destination $Bak
Copy-Item -LiteralPath "$Prod\service_watchdog.ps1"              -Destination $Bak
Copy-Item -LiteralPath "$Prod\watchdog_maintenance.ps1"          -Destination $Bak
Copy-Item -LiteralPath "$Prod\logs\watchdog_state.json"          -Destination $Bak
Get-FileHash "$Prod\config\orchestrator_prod_p2.json","$Prod\config\llama-swap-prod.yaml" -Algorithm SHA256
# 期望：orchestrator 75619b99d0ab2eb1721744facbb9822a5d1c0c10aa1c039389060743e70afd14
#       yaml         b3f674d0be92686416ff5adaccedf3e5fcc4448c6f598b2f66164c61c31a17b1
```

## 2. 部署恢复包（不触碰进程）

把 `round_u05_control_plane_recovery\recovery\` 整个复制到 `<Prod>\control_plane_recovery\`（含 `control_plane\`、`run_coordinator_v2.py`、`usage_api.py`、`scripts\`、`config\`、`requirements.lock`、`manifest.sha256`；不要复制 `__pycache__`）。然后写入 5 个 forwarder（薄壳，仅转调恢复包脚本并传 `-RecoveryDir`）：

`<Prod>\ONE_CLICK_START.ps1`
```powershell
$Rec = Join-Path $PSScriptRoot "control_plane_recovery"
& powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $Rec "scripts\ONE_CLICK_START.ps1") -ProdRoot $PSScriptRoot -RecoveryDir $Rec @args
exit $LASTEXITCODE
```

`<Prod>\ensure_base_services.ps1`（先 `Copy-Item` 备份为 `ensure_base_services.u03.bak.ps1`）
```powershell
$Rec = Join-Path $PSScriptRoot "control_plane_recovery"
& powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $Rec "scripts\ensure_base_services.ps1") -ProdRoot $PSScriptRoot -RecoveryDir $Rec @args
exit $LASTEXITCODE
```

`<Prod>\ensure_openwebui_3001.ps1`、`<Prod>\llama_swap_start.ps1`：同上，分别转调 `scripts\ensure_openwebui_3001.ps1`、`scripts\llama_swap_start.ps1`。

`<Prod>\production_candidate\usage_api_start.ps1`
```powershell
$Rec = Join-Path (Split-Path -Parent $PSScriptRoot) "control_plane_recovery"
& powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $Rec "scripts\usage_api_start.ps1") -ProdRoot (Split-Path -Parent $PSScriptRoot) -RecoveryDir $Rec @args
exit $LASTEXITCODE
```

> 与 `service_watchdog.ps1` 的兼容性：watchdog 以 `-SkipLlamaSwap -SkipUsageApi -SkipOpenWebUi` 等开关调用 `<Prod>\ensure_base_services.ps1`，并要求输出不含 `another ensure_base_services instance is already running`、退出码 0、且 `Test-ServiceHealthy` 为真；恢复版 `ensure_base_services.ps1` 的开关名与单实例提示串一致（`SKIP: another ensure_base_services instance is already running for port 19090`），且始终以 `-CoordinatorOnly -NoEnsureLlm` 启动 Coordinator（STANDBY / 自动 adopt 已加载 tier，不触发 GPU 加载）。

部署后做语法检查（不启动）：
```powershell
Get-ChildItem "$Prod\*.ps1","$Prod\production_candidate\usage_api_start.ps1","$Prod\control_plane_recovery\scripts\*.ps1" |
  ForEach-Object { $e=$null; [void][System.Management.Automation.Language.Parser]::ParseFile($_.FullName,[ref]$null,[ref]$e); "{0} errors={1}" -f $_.Name,$e.Count }
```

## 3. 切换步骤（窗口内，按序）

```powershell
$Prod = Join-Path $env:USERPROFILE "Documents\ChatGPT\qwen4\local_ai_final_production"

# 3.1 暂停 watchdog 自愈 20 分钟（仍探活，不重启任何服务）
powershell -NoProfile -ExecutionPolicy Bypass -File "$Prod\watchdog_maintenance.ps1" -PauseMinutes 20

# 3.2 确认无活动任务
$h = Invoke-RestMethod "http://127.0.0.1:19090/health" -TimeoutSec 5
"state=$($h.state) inflight=$($h.llm.inflight) loaded=$($h.llm.loaded) tier=$($h.loaded_tier.tier) ctx=$($h.tier.ctx)"
$g = Invoke-RestMethod "http://127.0.0.1:19000/gate/status" -TimeoutSec 5
"gate inflight=$($g.inflight)"
# 必须：inflight 均为 0 且无人正在使用 19000；否则中止。

# 3.3 记录并核验旧 PID（按端口取，不硬编码）
$oldCoord = (Get-NetTCPConnection -State Listen -LocalPort 19090 | Select-Object -First 1).OwningProcess
$oldUsage = (Get-NetTCPConnection -State Listen -LocalPort 19091 | Select-Object -First 1).OwningProcess
Get-CimInstance Win32_Process -Filter "ProcessId=$oldCoord OR ProcessId=$oldUsage" | Select-Object ProcessId, Name, CommandLine | Format-List

# 3.4 停旧 Coordinator（19090/19012/19000）与旧 usage_api（19091）
Stop-Process -Id $oldCoord -Force
Stop-Process -Id $oldUsage -Force
Start-Sleep -Seconds 2
"19090 open=" + [bool](Get-NetTCPConnection -State Listen -LocalPort 19090 -ErrorAction SilentlyContinue)

# 3.5 冷启动恢复版（llama-swap / Open WebUI 已健康 → 只报 ALREADY_RUNNING，不重启）
powershell -NoProfile -ExecutionPolicy Bypass -File "$Prod\ONE_CLICK_START.ps1" -NoEnsureLlm

# 3.6 把现网运行时 idle 状态写回（配置文件是 enabled=true/idle_s=1800，现网内存是下面这组）
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:19090/v1/llm/idle" -ContentType "application/json" `
  -Body '{"enabled":false,"keep_resident":true,"idle_s":5400}' | ConvertTo-Json -Depth 4
```

## 4. 切换后验证清单（全部通过才算切换成功）

```powershell
$h = Invoke-RestMethod "http://127.0.0.1:19090/health" -TimeoutSec 5
$h.state; $h.loaded_tier; $h.tier.ctx; $h.llm; $h.lifecycle.enabled; $h.lifecycle.keep_resident; $h.lifecycle.idle_s
# 期望：LLM_ACTIVE（adopt 已加载的 abliterated_vision256k）；ctx=262144；gateway_ready=true；enabled=False；keep_resident=True；idle_s=5400

(Invoke-WebRequest "http://127.0.0.1:19012/health" -UseBasicParsing).Content      # OK
(Invoke-WebRequest "http://127.0.0.1:19000/health" -UseBasicParsing).Content      # OK
(Invoke-RestMethod "http://127.0.0.1:19000/v1/models").data.id                    # local-coder
(Invoke-RestMethod "http://127.0.0.1:19091/usage/health") | ConvertTo-Json       # ok=true, rows >= 30241
(Invoke-WebRequest "http://127.0.0.1:3001/health" -UseBasicParsing).Content       # {"status":true}
(Test-NetConnection 127.0.0.1 -Port 19151 -InformationLevel Quiet)                # True（Seppia 未动）
Get-NetTCPConnection -State Listen -LocalPort 19000,19012,19090,19013,19091,19151,3001 |
  Select-Object LocalPort, OwningProcess | Sort-Object LocalPort | Format-Table

# 冒烟：非流式 + 流式各 1 次，经 19000 统一入口；usage rows 应 +2
$body = '{"model":"local-coder","messages":[{"role":"user","content":"ping"}],"max_tokens":4,"stream":false}'
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:19000/v1/chat/completions" -ContentType "application/json" -Body $body | ConvertTo-Json -Depth 5
(Invoke-RestMethod "http://127.0.0.1:19091/usage/health").rows

# 日志确认：usage 记录器指向生产 usage.db
Select-String -LiteralPath "$Prod\logs\coordinator.out.log" -Pattern "recorder active db=" | Select-Object -Last 1
# 期望包含 ...\local_ai_final_production\usage\usage.db enabled=True
```

观察 60 s：`watchdog_events.log` 无新的 `recovery_*` 事件；`coordinator.err.log` 无异常；`19090 /health` 的 `generation` 递增、`inflight` 归零。然后恢复 watchdog：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "$Prod\watchdog_maintenance.ps1" -Resume
```

### 4.1 故障自愈演练（窗口内，建议做）

```powershell
$newCoord = (Get-NetTCPConnection -State Listen -LocalPort 19090 | Select-Object -First 1).OwningProcess
Stop-Process -Id $newCoord -Force
# 等待 ≤ 3×7 s 探测 + ensure 启动（约 30–45 s）
1..30 | ForEach-Object { Start-Sleep 2; try { (Invoke-RestMethod "http://127.0.0.1:19090/health" -TimeoutSec 2).state } catch { "down" } } |
  Select-Object -Last 3
Get-Content "$Prod\logs\watchdog_events.log" -Tail 6      # 期望 recovery_ok
(Get-NetTCPConnection -State Listen -LocalPort 19090 | Select-Object -First 1).OwningProcess  # 新 PID
```

## 5. 回滚方案

**触发条件**：§4 任一验证失败；或切换后 5 分钟内出现 5xx / SSE 中断 / 端口异常 / watchdog 连续 `recovery_failed`。

**重要事实**：旧 Coordinator / usage_api 的源码缺失，旧进程**一旦停止无法原样复活**。因此回滚的落点是“**恢复版在 STANDBY/ADOPT 状态继续提供 19000/19012/19090/19091**”，模型与引擎（llama-swap 19013、Seppia 19151）全程未动；若恢复版本身不可用，则保持 19013/19151 在线并上报。

```powershell
$Prod = Join-Path $env:USERPROFILE "Documents\ChatGPT\qwen4\local_ai_final_production"

# R1 暂停 watchdog，避免与人工回滚互相打架
powershell -NoProfile -ExecutionPolicy Bypass -File "$Prod\watchdog_maintenance.ps1" -PauseMinutes 30

# R2 停掉恢复版 Coordinator / usage_api（按端口取 PID）
foreach ($p in 19090, 19091) {
  $owner = (Get-NetTCPConnection -State Listen -LocalPort $p -ErrorAction SilentlyContinue | Select-Object -First 1).OwningProcess
  if ($owner) { Stop-Process -Id $owner -Force }
}

# R3 还原脚本（配置与 yaml 全程未改，无需还原）
$Bak = Get-ChildItem "$Prod\rollback" -Directory -Filter "u05_pre_switch_*" | Sort-Object Name | Select-Object -Last 1
Copy-Item -LiteralPath (Join-Path $Bak.FullName "ensure_base_services.ps1") -Destination "$Prod\ensure_base_services.ps1" -Force
Copy-Item -LiteralPath (Join-Path $Bak.FullName "service_watchdog.ps1")     -Destination "$Prod\service_watchdog.ps1" -Force
Copy-Item -LiteralPath (Join-Path $Bak.FullName "watchdog_maintenance.ps1") -Destination "$Prod\watchdog_maintenance.ps1" -Force

# R4 以“不加载模型”的方式重新拉起控制面（STANDBY；若 19151 仍监听则自动 adopt 为 LLM_ACTIVE）
powershell -NoProfile -ExecutionPolicy Bypass -File "$Prod\ONE_CLICK_START.ps1" -NoEnsureLlm
Invoke-RestMethod "http://127.0.0.1:19090/health" -TimeoutSec 5 | Select-Object state, loaded_tier, tier

# R5 若 R4 仍失败：确认 19013 llama-swap 与 19151 Seppia 仍在监听（GPU 模型未动），
#    保持现状并上报；客户端可临时用 19013 直连（需 swap key）。不要停止 llama-swap / Seppia。

# R6 回滚结束后恢复 watchdog
powershell -NoProfile -ExecutionPolicy Bypass -File "$Prod\watchdog_maintenance.ps1" -Resume
```

**回滚成功判定**：`19090 /health` 200 且 `state ∈ {LLM_ACTIVE, LLM_STANDBY}`；`19000 /v1/models` 200 且含 `local-coder`；`19091 /usage/health` ok；`19151` 仍监听；`19013` 仍监听；`3001` 仍 200。

## 6. 可选：切换前“影子验证”（需额外批准）

用隔离端口（如 29090/29012/29000）+ 配置副本（`gateway_port=19013`、`tiers.abliterated_vision256k.upstream_port=19151`、`idle.enabled=false`、`manage_swap=false`、`--no-ensure-llm --no-manage-swap`）启动恢复版，验证对**真实** llama-swap 的 `/v1/models` 透传与一次极小 chat（不加载、不卸载模型）。该步骤会向生产 GPU 发 1 次极小推理，且会读取 19151 的端口状态，**未获批准不执行**。

## 7. U05.2 已执行结果（2026-12-31 01:02 – 01:37）

> 方案 2 已获授权并执行；本节为实际落地记录，详见 `U05_2_REPORT.md`。

- 备份落点：`<Prod>\rollback\u05_2_pre_switch_20261231-010249\`（`orchestrator_prod_p2.json`、`llama-swap-prod.yaml`、`ensure_base_services.ps1`、`service_watchdog.ps1`、`watchdog_maintenance.ps1`、`watchdog_state.json`）。
- 部署：`<Prod>\control_plane_recovery\`（20 文件，manifest `bad=[]`）+ 5 个薄 forwarder；旧 `ensure_base_services.ps1` 备份为 `<Prod>\ensure_base_services.u03.bak.ps1`。
- 切换前后 PID：Coordinator 14024（故障演练中被杀）→ 2292 → 5872（冷启动演练）→ 27860（应急演练后 `restore_full_control_plane.ps1` 恢复）；usage_api 2864 → 23440；llama-swap 37332、Seppia 39348、Open WebUI 28788 **全程未变**。
- 已通过：真实生产验收 7/7（`u052_prod_verify.json`）、watchdog 自动自愈 47.6 s（`u052_fault_recovery_drill.json`）、独立冷启动 15.83 s（`u052_cold_start_drill.json` → `cold_start`）、应急兜底 + 恢复完整控制面 3.36 s / 14.24 s（同文件 `emergency_floor`；隔离版 `u052_emergency_fallback_isolated.json`）。
- 应急入口：完整启动失败且 19090 closed 时 `ONE_CLICK_START.ps1` / `ensure_base_services.ps1` 自动调用 `emergency_recover.ps1`；回到完整控制面执行 `powershell -File <Prod>\control_plane_recovery\scripts\restore_full_control_plane.ps1`。
- 回滚说明：§5 的 R3 备份目录 `u05_pre_switch_*` 现对应 `u05_2_pre_switch_20261231-010249`；回滚后仍以恢复版提供 19000/19012/19090/19091（旧原件不可复活），模型与引擎不变。
- 最终状态（01:37）：19090/19012/19000 = PID 27860（`LLM_ACTIVE`、`abliterated_vision256k`、256K、`loaded=true`）；19091 = 23440；19013 = 37332；19151 = 39348；3001 = 28788；watchdog 4 服务 healthy、`consecutive_recovery_failures=0`。