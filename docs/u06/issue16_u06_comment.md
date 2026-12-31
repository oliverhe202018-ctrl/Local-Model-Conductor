## U06 — Seppia v0.8.1 与 UD v3.5 最终生产选型（2026-12-31）

**结论：生产保持 A（Seppia v0.7.0 + SC117 Abliterated UD-IQ4_XS + seal2 + kv-host-budget auto + 256K），不切换。**
v0.8.1 单独升级（A→B）1–4 路并发 −14%～−32%；IQ3_S 权重在 v0.8.1 下（C）可回到与 A 持平，但 tools 9/11 vs 10/11、无可靠净收益。

### 1. 三组受控横评（256K、seal2、kv-host-budget auto、dflash2、vision mmproj/int8、prefill-chunk 2048、kv-disk 4gb）

| 组 | 引擎 + 权重 | load s | VRAM peak MiB | WS peak MiB | sys peak MiB | 槽位 | coding40 | tools | smoke | c1 | c2 | c3 | c4 (succ/h) |
|---|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|
| A | v0.7.0 + IQ4_XS（生产） | 39.3 | 15768 | 21632 | 62488 | 171/256 | 39/40 | 10/11 | 2/2 | 3657 | 4008 | 4091 | 4041 |
| B | v0.8.1 + IQ4_XS (reserve 512M) | 66.4 | 15509 | 21785 | 61711 | 159/256 | 39/40 | 10/11 | 2/2 | 2969 | 2735 | 3246 | 2920 |
| C | v0.8.1 + IQ3_S v3.5 (reserve 512M) | 27.7 | 15357 | 21977 | 58751 | 171/256 | 39/40 | 9/11 | 1/2 | 3420 | 2933 | 3103 | 3158 |

- coding40 三组唯一失败均为 `HumanEval/32`；tools 中 A/B 仅 `if_delim_1` 失败，C 另失败 `tool_schedule_backup`（且 C-512M 的 `smoke_tool` 失败）。
- B 在 2–4 路并发时 accept 从 ~13 掉到 ~3.1–3.6、单请求 tok/s 从 ~280 掉到 ~95–125 → 并发回退来源。

### 2. 参数优化（v0.8.1）

| 配置 | load s | 槽位 | c1 | c2 | c3 | c4 | 备注 |
|---|---:|---:|---:|---:|---:|---:|---|
| C reserve 512M | 27.7 | 171 | 3420 | 2933 | 3103 | 3158 | |
| C reserve 256M r1 | 28.8 | 171 | 3539 | 3620 | 3822 | 3882 | 最优显存参数 |
| C reserve 256M r2 | 112.9 | 174 | 3936 | 3477 | 4116 | 4053 | 两轮平均 3738/3548/3969/3968 |
| C reserve off | 134.4 | 175 | 773* | 3295 | 4041 | 4490 | 首请求 51 s 停顿，不稳定 |
| C max-batch 4 | 31.5 | 167 | 798* | 2878 | 2847 | 3094 | 首请求 50 s 停顿 |
| C no-multi-slot-spec | 36.2 | 168 | 2550 | 1341 | 2117 | 2029 | accept 归零，更差 |
| B reserve 256M r1 | 40.4 | 164 | 2583 | 2929 | 2901 | 3489 | tools 10/11，coding40 39/40 |

`*` 首请求 49–51 s 停顿（P95 36–39 s），不能当稳定吞吐。→ v0.8.1 最优为 `--vram-reserve 256M`，保持默认 multi-slot speculative decoding。

### 3. 256K 长上下文（11 单元/深度）与 KV 复用

| 配置 | 128K 通过/prefill | 192K | 250K | 合计 |
|---|---|---|---|---:|
| A v0.7.0+IQ4_XS | 8/11 · 67.6 s | 8/11 · 81.3 s | 7/11 · 138.5 s | 23/33 |
| B v0.8.1+IQ4_XS (512M) | 7/11 · 71.8 s | 7/11 · 81.9 s | 9/11 · 107.8 s | 23/33 |
| C v0.8.1+IQ3_S (512M) | 8/11 · 78.4 s | 7/11 · 78.2 s | 9/11 · 103.5 s | 24/33 |
| C v0.8.1+IQ3_S (256M) | 8/11 · 76.1 s | 7/11 · 76.7 s | 9/11 · 100.9 s | 24/33 |

- 失败集中在算术链（planted_sum / code_dep_stage / code_dep_helper / state_track），属模型算术，不是上下文退化；23/24/24/24 不构成能力差异（单次样本）。
- KV 复用（128K 前缀静置后追问）：C 45 s 命中 checkpoint reused 127,120/127,128（prefill 0.029 s，wall 0.08 s）；A 60 s 命中 reused 127,123/127,128（prefill 0.045 s，wall 0.067 s）；≤35–45 s 静置仍 reuse=none（~50 s 重 prefill）。
- Vision 冒烟（mmproj/int8）：A / B / C 均 2/2 PASS（纯色图颜色 + 方块颜色/方位）。

### 4. 四个问题的回答

1. v0.8.1 相比 v0.7.0 是否值得升级？—— **否（单独升级）**：同权重下并发 −14%～−32%，无净收益。
2. IQ3_S v3.5 相比 IQ4_XS 是否有优势？—— **能力没有**（coding40 同 39/40，tools 9 vs 10，长上下文 ±1 题）；**效率有条件**（在 v0.8.1 下 IQ3_S 明显快于 IQ4_XS，因为 16GB 卡上更小的权重缓解专家缓存/换页压力）。
3. 三组中哪个最适合 RTX 4060 Ti 16GB + 64GB？—— **A（v0.7.0 + IQ4_XS）**；C 为唯一接近的备选（并发 +2%/−11%/−3%/−2%，250K prefill 更快，但 tools 回退 1 项、加载时间方差大）。
4. 哪种最有利于长上下文、多 Agent 并行编程？—— **A**（工具调用 10/11、TTFT/P95 最好、128K prefill 最快；KV 复用两者等价）。

### 5. 生产与配套

- 生产未切换：A0 + v0.7.0 + seal2 + kv-host-budget auto + 256K + Vision + DFlash2 + 19000 + `local-coder` 不变；配置哈希未变（`orchestrator_prod_p2.json` `75619b99…`、`llama-swap-prod.yaml` `b3f674d0…`）。
- U06 期间通过 Coordinator 正常 unload→load 让出/收回 GPU，发现并修复：unload 的 `/api/models/pause` 后 load 触发 chat 返回 503（inference paused）→ Coordinator `_load_llm_locked` 现在在触发 chat 前 best-effort `POST /api/models/resume`（llama-swap 日志 `inference paused` → `inference resumed`，load 成功，无 503）。
- watchdog 02:17–02:39 曾卡死（`last_check` 停更、任务 `MultipleInstances=IgnoreNew` 拒绝新实例），已重启恢复（4 服务 healthy，`last_check` 正常刷新）。
- 复验：U05.1 隔离 12/12、U05 隔离 16/16、Responses 单元 7/7、生产验收 `u052_prod_verify` 7/7（含 Codex 多 Agent/历史恢复/Hermes/Open WebUI/工具调用/跨会话 KV/128K 长上下文）。
- 原始数据与报告：`round_u06_seppia_v081_selection\docs\U06_REPORT.md`、`evidence\summary_u06.{json,md}`、`evidence\bench\*`、`evidence\longctx\*`、`evidence\vision\vision_smoke.json`。
- 回滚资产：`<Prod>\rollback\u05_2_pre_switch_20261231-010249\`、`round_u05_control_plane_recovery\backups\u05_2_recovery_backup_20261231_r2.zip`（含 coordinator 补丁，sha256 `b2622788…`）。
