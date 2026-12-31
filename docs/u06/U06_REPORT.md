# U06 · Seppia v0.8.1 与 UD v3.5 最终生产选型 — 报告

日期：2026-12-31（02:40–03:30）　工作目录：`D:\project\本地模型管理\round_u06_seppia_v081_selection\`
执行器：云端（独立于被测模型）　生产：`<Prod>`

约束（全部满足）：`--ctx 262144`（256K 容量）、`--quant kv=seal2`、`--quant vision=int8`、`--vision mmproj`、`--drafter dflash2`、`--kv-host-budget auto`、`--kv-disk-budget 4gb`、`--prefill-chunk 2048`、`--embed-host on`、`--kv-grow on`、`--vram-budget auto`。未降低上下文、未截断/压缩历史、未关闭 Vision/工具调用/KV Cache/NVMe 缓存。测试实例隔离端口 19161；生产 19013 llama-swap / 19151 Seppia / 3001 Open WebUI 全程未重启（测试期间通过 Coordinator 正常 `unload → load` 让出/收回 GPU）。

## 0. 最终裁决（四个问题）

1. **Seppia v0.8.1 相比 v0.7.0 是否值得升级？—— 否（单独升级）。**
   同权重 A→B（IQ4_XS）：coding40 39/40（=A），tools 10/11（=A），但 1–4 路并发吞吐 **−14%～−32%**
   （B 512M：2969/2735/3246/2920；B 256M：2583/2929/2901/3489；A：3657/4008/4091/4041 succ/h），
   加载 40–66 s vs A 39 s。引擎本身在 256K 下没有带来净收益。
2. **UD-IQ3_S v3.5 相比 UD-IQ4_XS 是否具备实际能力或效率优势？—— 能力没有，效率有条件。**
   coding40 同为 39/40（唯一失败题同为 `HumanEval/32`）；tools 9/11 vs 10/11（C 新增失败 `tool_schedule_backup`，
   `smoke_tool` 在 C-512M 下失败）；长上下文 24/33 vs 23/33（±1 题，单次样本，不构成显著差异）。
   但在 v0.8.1 下（B vs C，同为 256M reserve）IQ3_S 明显更快（C 3738/3548/3969/3968 vs B 2583/2929/2901/3489），
   说明 16GB 卡上更小的权重让 v0.8.1 的专家缓存/换页压力更小。**换权重只有在换引擎（v0.8.1）时才有意义，而该引擎本身不稳。**
3. **三种组合中哪个最适合 RTX 4060 Ti 16GB + 64GB RAM？—— A：`v0.7.0 + SC117 Abliterated UD-IQ4_XS`（当前生产）。**
   C（v0.8.1 + IQ3_S v3.5 + `--vram-reserve 256M`）是唯一接近 A 的候选：并发两轮平均 3738/3548/3969/3968
   （A：3657/4008/4091/4041 → **+2% / −11% / −3% / −2%**），250K prefill 更快（100.9 s vs 138.5 s），
   但 tools 回退 1 项、加载时间方差大（28.8 s / 112.9 s）、无可靠净收益。**不切换，生产保持 A。**
4. **哪种配置最有利于长上下文、多 Agent 并行编程？—— 仍是 A。**
   A 的工具调用 10/11、并发与 TTFT 最好（c1 TTFT 0.233 s，p95 1.507 s）、128K prefill 最快（67.6 s）；
   C 在 250K prefill 上最好（100.9–103.5 s vs A 138.5 s），128K 更慢（76–78 s vs 67.6 s）。
   128K 会话静置后两者都能 checkpoint 复用（C 45 s 命中 reused 127,120/127,128 → 0.029 s；A 60 s 命中 reused 127,123/127,128 → 0.045 s），
   复用能力等价；差异只在 250K 的首次 prefill。

**推荐生产配置（不变）**：A0（SC117 Abliterated UD-IQ4_XS）+ Seppia v0.7.0 + `seal2` + `kv-host-budget auto` + 256K + Vision(mmproj/int8) + DFlash2 + 19000 / `local-coder`。
**备选配置（未采用，记录备查）**：C = SC117 Abliterated UD-IQ3_S v3.5 + Seppia v0.8.1 + `--vram-reserve 256M` + 其余同上。

## 1. 对照设计与口径

| 组 | 引擎 | 权重 | 说明 |
|---|---|---|---|
| **A** | Seppia v0.7.0（生产二进制，`qwen4_final_production_release\bin\v070_cu128\seppia.exe`） | A0 = SC117 Abliterated UD-IQ4_XS（生产） | 生产基准 |
| **B** | Seppia v0.8.1（cu134，`round_u04_seppia_regression\vendor\seppia_v081_cu134\extracted\bin\seppia.exe`） | A0 = UD-IQ4_XS | 分离引擎收益（A→B） |
| **C** | Seppia v0.8.1 | B′ = SC117 Abliterated UD-IQ3_S Dynamic v3.5 | 分离权重收益（B→C）；整体 A→C |

- 统一参数：256K、seal2、kv-host-budget auto、dflash2、vision mmproj/int8、prefill-chunk 2048、kv-disk 4gb。v0.8.1 默认加 `--vram-reserve 512M`（U04 口径），调优后 256M。
- 套件：`smoke`（2 项）、`coding40`（HumanEvalPlus 40 题，thinking off）、`tools`（11 项：JSON/工具调用/指令/多轮修复）、`concurrency`（12 题 × 1/2/3/4 路，`success_tasks_per_hour = passed / wall × 3600`）。
- 长上下文：`longctx_quality_test.py`，每深度 1 个 128K/192K/250K 文档 + 11 个质量单元（vault×3、planted_codes、planted_sum、ordered_seq、cross_segment、code_dep_stage、code_dep_helper、state_track、code_edit），`max_tokens=256`，`enable_thinking=false`。
- 复用 U04 脚本：`run_u04_bench.py`、`longctx_quality_test.py`；新增 U06 脚本：`scripts\probe_reuse_u06.py`、`scripts\vision_smoke_u06.py`、`scripts\analyze_u06.py`。
- 原始数据：`evidence\bench\result_*.json`、`evidence\longctx\longctx_quality*.json`、`evidence\longctx\reuse_*.json`、`evidence\vision\vision_smoke.json`、`evidence\summary_u06.{json,md}`。

## 2. 三组受控横评（统一参数，256K）

| 组 | load_s | VRAM peak MiB | Seppia WS peak MiB | sys peak MiB | 专家槽位 (moe-cache) | coding40 | tools | smoke | c1 succ/h | c2 | c3 | c4 |
|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|
| **A** v0.7.0+IQ4_XS | 39.3 | 15768 | 21632 | 62488 | 171/256 | 39/40 | 10/11 | 2/2 | 3657 | 4008 | 4091 | 4041 |
| **B** v0.8.1+IQ4_XS (512M) | 66.4 | 15509 | 21785 | 61711 | 159/256 | 39/40 | 10/11 | 2/2 | 2969 | 2735 | 3246 | 2920 |
| **C** v0.8.1+IQ3_S (512M) | 27.7 | 15357 | 21977 | 58751 | 171/256 | 39/40 | 9/11 | 1/2 | 3420 | 2933 | 3103 | 3158 |

失败项：coding40 三组唯一失败均为 `HumanEval/32`；tools 中 A/B 仅 `if_delim_1` 失败，C 为 `tool_schedule_backup` + `if_delim_1`；smoke 中 C 的 `smoke_tool` 失败。

### 2.1 并发明细（TTFT / P50 / P95 / 聚合 decode / 单请求 tok/s / 平均 accept）

| 组 | c | succ/h | TTFT s | P50 s | P95 s | 聚合 decode tok/s | 单请求 tok/s | accept |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| A | 1 | 3657 | 0.233 | 0.902 | 1.507 | 173.8 | 273.3 | 12.95 |
| A | 2 | 4008 | 0.239 | 1.584 | 2.114 | 190.5 | 279.8 | 12.95 |
| A | 3 | 4091 | 0.232 | 2.536 | 3.173 | 194.4 | 283.8 | 12.95 |
| A | 4 | 4041 | 0.237 | 3.219 | 3.744 | 192.0 | 281.2 | 12.95 |
| B 512M | 1 | 2969 | 0.355 | 1.135 | 1.481 | 142.3 | 234.8 | 13.55 |
| B 512M | 2 | 2735 | 0.484 | 2.297 | 3.825 | 131.8 | 90.1 | 3.54 |
| B 512M | 3 | 3246 | 0.364 | 2.230 | 4.833 | 156.4 | 99.7 | 3.13 |
| B 512M | 4 | 2920 | 0.384 | 3.853 | 6.637 | 150.8 | 95.3 | 3.14 |
| C 512M | 1 | 3420 | 0.283 | 0.878 | 1.330 | 166.2 | 271.2 | 13.24 |
| C 512M | 2 | 2933 | 0.398 | 1.830 | 3.773 | 143.0 | 97.6 | 3.56 |
| C 512M | 3 | 3103 | 0.357 | 2.794 | 5.082 | 151.8 | 94.6 | 3.07 |
| C 512M | 4 | 3158 | 0.358 | 3.460 | 5.390 | 154.1 | 98.1 | 3.11 |
| C 256M r1 | 1 | 3539 | 0.317 | 0.890 | 1.523 | 172.2 | 305.0 | 13.17 |
| C 256M r1 | 2 | 3620 | 0.296 | 1.659 | 2.998 | 175.7 | 115.8 | 3.60 |
| C 256M r1 | 3 | 3822 | 0.303 | 2.168 | 4.104 | 184.5 | 117.3 | 3.09 |
| C 256M r1 | 4 | 3882 | 0.287 | 2.779 | 4.296 | 189.5 | 116.1 | 3.10 |
| C 256M r2 | 1 | 3936 | 0.241 | 0.733 | 1.147 | 190.8 | 322.6 | 13.03 |
| C 256M r2 | 2 | 3477 | 0.381 | 1.795 | 2.797 | 168.9 | 118.8 | 3.41 |
| C 256M r2 | 3 | 4116 | 0.279 | 1.665 | 3.924 | 199.3 | 127.1 | 3.08 |
| C 256M r2 | 4 | 4053 | 0.281 | 3.038 | 4.210 | 198.8 | 124.7 | 3.14 |

> 解读：v0.8.1 在 2–4 路并发时 `accept` 从 ~13 掉到 ~3.1–3.6（multi-slot speculative 退化），单请求 tok/s 从 ~280 掉到 ~95–125 → 这就是 B 的并发回退来源。C 在 `--vram-reserve 256M` 下（槽位 171–174）恢复到 accept ~3.1（并发）/13（单路），吞吐回到 A 水平。

## 3. 参数优化（仅 B/C，v0.8.1）

| 配置 | load_s | 槽位 | c1 succ/h | c2 | c3 | c4 | tools |
|---|---:|---:|---:|---:|---:|---:|---:|
| B `--vram-reserve 512M` | 66.4 | 159/256 | 2969 | 2735 | 3246 | 2920 | 10/11 |
| B `--vram-reserve 256M` (r1) | 40.4 | 164/256 | 2583 | 2929 | 2901 | 3489 | 10/11 |
| C `--vram-reserve 512M` | 27.7 | 171/256 | 3420 | 2933 | 3103 | 3158 | 9/11 |
| **C `--vram-reserve 256M` r1** | 28.8 | 171/256 | 3539 | 3620 | 3822 | 3882 | 9/11 |
| **C `--vram-reserve 256M` r2** | 112.9 | 174/256 | 3936 | 3477 | 4116 | 4053 | — (coding40 39/40) |
| C `--vram-reserve off` | 134.4 | 175/256 | 773* | 3295 | 4041 | 4490 | — |
| C `--max-batch 4` | 31.5 | 167/256 | 798* | 2878 | 2847 | 3094 | — |
| C `--no-multi-slot-spec` | 36.2 | 168/256 | 2550 | 1341 | 2117 | 2029 | 9/11 |

`*` c1 首请求出现 49–51 s 停顿（TTFT 2.5–3.2 s、P95 36–39 s），不能当作稳定吞吐。

结论：
- **v0.8.1 的最优显存参数是 `--vram-reserve 256M`**（槽位 171–174/256，C 并发两轮平均 3738/3548/3969/3968，明显好于 512M 的 3420/2933/3103/3158）。
- `--vram-reserve off` 的 c3/c4（4041/4490）看似最高，但加载 134 s、c1 首请求 51 s 停顿（P95 39 s），不稳定，不采用。
- `--max-batch 4`、`--no-multi-slot-spec` 均更差（后者 accept 归零），**保持默认 multi-slot speculative decoding**。
- 不人为预留固定显存：256M 是把 reserve 压到“能稳定启动且槽位最多”的最小值（512M 时槽位掉到 159–171）；继续压到 0 会触发启动期 134 s 与首请求停顿。

## 4. 256K 长上下文质量与 Prefill（11 单元/深度，单次样本）

| 配置 | 128K 通过 / prefill | 192K 通过 / prefill | 250K 通过 / prefill | 合计 |
|---|---|---|---|---:|
| **A** v0.7.0+IQ4_XS | 8/11 · 67.6 s | 8/11 · 81.3 s | 7/11 · 138.5 s | 23/33 |
| **B** v0.8.1+IQ4_XS (512M) | 7/11 · 71.8 s | 7/11 · 81.9 s | 9/11 · 107.8 s | 23/33 |
| **C** v0.8.1+IQ3_S (512M) | 8/11 · 78.4 s | 7/11 · 78.2 s | 9/11 · 103.5 s | 24/33 |
| **C** v0.8.1+IQ3_S (256M) | 8/11 · 76.1 s | 7/11 · 76.7 s | 9/11 · 100.9 s | 24/33 |

- 失败集中在算术链：`planted_sum`、`code_dep_stage`、`code_dep_helper`、`state_track`（与 U04 一致，属模型算术能力，不是上下文长度退化）；A 250K 另失败 `planted_codes`。
- 检索/顺序/跨段/代码修改类单元（vault×3、planted_codes、ordered_seq、cross_segment、code_edit）在四组 × 三深度基本全过（仅 A@250K 的 planted_codes 失败）。
- 通过数 23/24/24/24 属 ±1 题的抽样噪声，**不构成能力差异**；每个深度只有 1 个文档、1 次生成，不能当独立能力样本。
- prefill：A 在 128K 最快（67.6 s），v0.8.1 在 250K 更快且更稳（100.9–107.8 s vs A 138.5 s；U04 的 A 250K 为 110.6 s → A 的 250K prefill 波动 110–139 s）。**单次测量差异受方差影响，不视为硬结论。**

## 5. 长会话 KV Cache 复用（128K 前缀，静置后追问）

| 配置 | 首次 prefill | 静置 | reuse | reused / 127,128 | prefill | wall |
|---|---:|---:|---|---:|---:|---:|
| A (v0.7.0) | 69.7 s | 35 s | none | 0 | 50.6 s | 50.6 s |
| A (v0.7.0) | 85.3 s | 45 s | none | 0 | 50.6 s | 50.7 s |
| A (v0.7.0) | 63.0 s | 60 s | none | 0 | 51.7 s | 51.8 s |
| **A (v0.7.0)** | — | **60 s（前一次 prefill 之后）** | **checkpoint** | **127,123** | **0.045 s** | **0.067 s** |
| C (v0.8.1 256M) | 55.1 s | 35 s | none | 0 | 52.3 s | 52.4 s |
| **C (v0.8.1 256M)** | — | **45 s（前一次 prefill 之后）** | **checkpoint** | **127,120** | **0.029 s** | **0.080 s** |

- 两个引擎都能在长会话静置后 checkpoint 命中（复用率 99.99%，TTFT 从 ~50 s 降到 0.03–0.05 s）。
- 本轮静置命中阈值比 U04 测到的 30 s 更长（45–60 s，宿主内存/自动预算状态相关）；立即追问（0 s）和 35 s 内追问仍 `reuse=none` 需重 prefill（~50 s）。**多会话交替时应保证同一会话两次请求间有 ≥60 s 静置，或接受重 prefill。**

## 6. Vision 冒烟（mmproj，vision=int8，256K）

| 配置 | 加载 | 纯色图颜色 | 方块颜色+方位 |
|---|---:|---|---|
| A (v0.7.0+IQ4_XS) | 35.2 s | PASS（red） | PASS（red, top-left） |
| B (v0.8.1+IQ4_XS, 256M) | 33.6 s | PASS | PASS |
| C (v0.8.1+IQ3_S, 256M) | 68.8 s | PASS | PASS |

三组 Vision 能力均正常（2/2）。

## 7. 资源占用与稳定性

- 峰值显存（遥测，`nvidia-smi` 采样）：A 15768 MiB、B 15509–15840、C 15357–15835 MiB（16GB 卡，全部贴近上限，未预留固定显存）。
- Seppia 工作集峰值：A 21.6 GB、B 21.0–21.8 GB、C 19.6–22.0 GB；系统内存峰值：A 62.5 GB、B 58.3–61.7 GB、C 56.2–60.4 GB（64GB 机器，接近上限）。
- 专家槽位：A 171/256；B 159–167/256；C 167–176/256（C 256M：171/174）。
- 加载时间方差：A 20–39 s；B 40–66 s；C 26–113 s（C 256M r2 出现一次 112.9 s）。**v0.8.1 的加载时间不稳定**。
- 两个首请求异常：C `--vram-reserve off` c1 51 s、C `--max-batch 4` c1 50 s（P95 36–39 s）→ 视为不稳定配置。

## 8. 推荐配置 / 备选 / 切换与回滚

### 8.1 推荐（生产不变）

- 模型：A0 = `G:\AI-Models\SC117\Qwen4-35B-A3B-abliterated-UD-GGUF\UD-IQ4_XS\...`（shard1 sha256 `7cfc30e5…`）
- 引擎：`qwen4_final_production_release\bin\v070_cu128\seppia.exe`（sha256 `9ac65c5f…`）
- 参数：`--ctx 262144 --quant kv=seal2 --quant vision=int8 --vision mmproj --drafter dflash2 --kv-host-budget auto --kv-disk-budget 4gb --prefill-chunk 2048 --embed-host on --kv-grow on --vram-budget auto`
- 入口：19000 / `local-coder`（Coordinator 19090 + GateV2 19012 + usage_api 19091 + llama-swap 19013 + Seppia 19151 + Open WebUI 3001）

### 8.2 备选（记录备查，未采用）

- C = SC117 Abliterated UD-IQ3_S v3.5（shard1 `9b9e23f7…`）+ Seppia v0.8.1（cu134）+ `--vram-reserve 256M` + 其余同上。
- 适用场景：若未来需要 250K 级 prefill 更快（~101 s vs ~138 s）且能接受 tools 少 1 项、加载时间方差大。

### 8.3 切换与回滚方案（本轮未执行切换）

前置：维护窗口、inflight=0、无 Codex/Open WebUI 活动会话；备份 `<Prod>\config\orchestrator_prod_p2.json`（sha256 `75619b99…`）与 `llama-swap-prod.yaml`（sha256 `b3f674d0…`）。

若未来切换到 C：
1. 暂停 watchdog：`New-Item -ItemType File "<Prod>\logs\watchdog_maintenance.until"` 写入未来时间（或 `Stop-ScheduledTask -TaskName LocalAI-Qwen4-BaseServices-Watchdog`）。
2. 通过 Coordinator 正常卸载：`POST http://127.0.0.1:19090/v1/llm/idle/unload` body `{"reason":"u06-switch","manual":true,"force":true}`；确认 `state=LLM_STANDBY`、VRAM 释放。
3. 修改 `llama-swap-prod.yaml` 中 `abliterated_vision256k` 的启动命令：seppia 路径指向 v0.8.1、模型指向 IQ3_S、追加 `--vram-reserve 256M`；保持 `--ctx 262144`、seal2、vision mmproj/int8、dflash2、kv-host-budget auto 不变。
4. 重载 llama-swap 配置（重启 19013，或按其 reload 接口）；`POST http://127.0.0.1:19090/v1/llm/idle/load`；确认 `/health` 为 `LLM_ACTIVE / loaded=true / gateway_ready=true`、`tier=abliterated_vision256k`。
5. 验证：19000 chat PONG、19091 ok、3001 ok、Vision 冒烟、`llama-swap.out.log` 无 503；恢复 watchdog。

回滚：恢复备份的 `llama-swap-prod.yaml`（校验 sha256 回到 `b3f674d0…`）→ 通过 Coordinator unload/load → 验证 `/health`、19000 PONG、19151 为 v0.7.0 + A0。回滚资产：`<Prod>\rollback\u05_2_pre_switch_20261231-010249\`、`round_u05_control_plane_recovery\backups\u05_2_recovery_backup_20261231.zip`（及 U06 重做备份）。

## 9. 限制与说明

- 编程能力样本：coding40 = 同一套 40 题（HumanEvalPlus 子集），三轮重复不构成独立样本；本轮三组各跑 1 次完整 coding40（C 256M 另跑 1 次确认），结论只做“非劣/退化”判断，不做显著性声明。
- 长上下文每深度只有 1 个文档 × 1 次生成（11 单元共享一次请求）；通过数 ±1 不构成能力差异。
- 并发套件为 12 题 × 1/2/3/4 路、每配置 1–2 轮（C 256M 2 轮）；轮间方差约 ±10%（如 C 256M c2 3619→3477）。
- 未跑：真实 Codex/Hermes 多轮 Agent 长会话（U05.2 生产验收已覆盖 Responses/Hermes/Open WebUI 协议层与 ~25K 跨会话 KV 复用）；B 256M 的 longctx（B 的 longctx 为 512M 口径）。
- 未重复测试已明确回退的 v0.8.7；未下载新权重（U02–U04 资产复用）。
- 生产控制面（重建版）在 U06 期间仅做正常 unload/load；watchdog 在 02:17–02:39 曾卡死（`last_check` 停更、任务 `MultipleInstances=IgnoreNew` 拒绝新实例），已重启并恢复（`last_check` 正常刷新，4 服务 healthy）；已打 coordinator 补丁（`_load_llm_locked` 在触发 chat 前 best-effort `POST /api/models/resume`），经本次 unload→load 实测自动恢复（llama-swap 日志 `inference paused` → `inference resumed`，无 503）。

