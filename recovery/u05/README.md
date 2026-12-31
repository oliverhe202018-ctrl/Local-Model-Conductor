# U05 / U05.1 — Control-plane recovery package (reimplemented from API contract)

> `REIMPLEMENTED_FROM_API_CONTRACT`. The original Coordinator / GateV2 / usage_api /
> launcher sources and the old V13.3 `responses_compat.py` were confirmed unrecoverable.
> This directory contains a clean-room reimplementation that satisfies the live
> 19090 / 19012 / 19000 / 19091 contract recorded in
> `round_u04_seppia_regression/docs/U04_RECOVERY_STATUS.md`, plus the U05.1 compatibility
> completion (Responses API, CUDA sticky self-heal, GPU yield/claim admission lock,
> usage-recorder durability, stateless emergency path).
> **It is not the original source. Field compatibility is not claimed as behavioral
> equivalence to the original; every claim is backed by the tests below.**

## Layout

| Path | Purpose |
|---|---|
| `run_coordinator_v2.py` | Coordinator entry (`--config --wait-budget --no-ensure-llm --no-manage-swap --mock-gpu --host --port`) |
| `control_plane/coordinator.py` | 19090 API, idle lifecycle state machine, broker lease, state persistence, tier switch/rollback, CUDA sticky fault recovery, unload/yield admission lock |
| `control_plane/gate_v2.py` | 19012 internal + 19000 public gates: 1:1 proxy, SSE, abort drain, key injection, `local-coder` alias rewrite, Responses adaptation, recorder health |
| `control_plane/responses_compat.py` | **U05.1 reimplementation**: Codex Responses API adaptation (custom tools, namespace flattening, `custom_tool_call`, `agent_message`, history resume, SSE + non-stream rewrite, stateful rejection) |
| `control_plane/usage_recorder.py` | `usage_log` writer: background thread, queue, batched commit (WAL + synchronous=NORMAL), write-failure retry/backoff, fatal reconnect, backlog metrics, graceful close flush |
| `control_plane/common.py` | atomic JSON, port probe, http_json, GPU query, heartbeat, pid_alive |
| `usage_api.py` | 19091 read-only usage query (`/usage/health`, `/usage/summary`) |
| `emergency/emergency_gateway.py` | **U05.1 new**: stateless emergency gateway (pass-through to llama-swap, `local-coder` rewrite, Codex Responses leaf; never starts/stops model processes) |
| `scripts/` | PowerShell launchers: WMI detached spawn + named mutex single-flight, plus `emergency_recover.ps1` (independent idempotent emergency recovery) |
| `config/` | `orchestrator_prod_p2.template.json`, `llama-swap-prod.template.yaml` (placeholders only) |
| `requirements.lock` | CPython 3.12, stdlib only; PowerShell 5.1+ |
| `manifest.sha256` | SHA256 of the 19 package files (not itself, not tests) |
| `tests/` | U05 16 isolated contract tests + U05.1 11 tests + Responses unit tests + mock llama-swap + real-config read-only compat test + real-backend compat test |

## Run the isolated tests (dynamic ports + mock backend; never touches production ports)

```powershell
python -B tests/run_isolated_tests.py        # expect: RESULT passed=16 failed=0
python -B tests/run_u051_tests.py            # expect: RESULT passed=11 failed=0
python -B tests/test_responses_compat_unit.py # expect: 6/6 PASS
python -B tests/test_prod_config_compat.py   # reads %USERPROFILE%\Documents\ChatGPT\qwen4\local_ai_final_production\config\orchestrator_prod_p2.json (read-only)
python -B tests/test_real_backend_compat.py  # isolated Coordinator adopts real llama-swap 19013 / Seppia 19151 (loads=0, unloads=0)
```

`test_prod_config_compat.py` only reads the production config; it writes a sanitized copy with
dynamic ports and dummy secrets into a temp ProdRoot under `logs/` and verifies that:
`tier=abliterated_vision256k`, `ctx=262144`, `usage_db=<ProdRoot>\usage\usage.db`,
and that production listener PIDs are unchanged before/after.

`test_real_backend_compat.py` reads the production swap key in memory and passes it to the
isolated Coordinator via the `U05_SWAP_API_KEY` environment variable; it is never written to
isolated config, logs or evidence. It snapshots production listener PIDs before/after.

## Verify the manifest

```powershell
python -c "import hashlib,pathlib; r=pathlib.Path('recovery/u05'); bad=[l.split(None,1)[1].strip() for l in (r/'manifest.sha256').read_text().splitlines() if l.strip() and hashlib.sha256((r/l.split(None,1)[1].strip()).read_bytes()).hexdigest()!=l.split(None,1)[0]]; print('bad=',bad)"
```

## Production switch

Not executed. See `docs/u05/U05_SWITCH_AND_ROLLBACK.md` and `docs/u05/U05_1_REPORT.md`
(requires explicit authorization for the "old control plane cannot be restored as-is" risk;
window must have `inflight=0`; llama-swap 19013, Seppia 19151 and Open WebUI 3001 are not touched;
`Qwen4FinishMigration` stays Disabled; A0 + Seppia v0.7.0 + `kv-host-budget auto` at 256K).

## Secrets

No production key, operator token, user name or absolute user path is stored here. Templates use
`{{SWAP_API_KEY}}` / `{{OPERATOR_TOKEN}}` / `{{PROD_ROOT}}` placeholders.

## U05.2 (2026-12-31) - deployed to production

- control_plane/responses_compat.py: removed _clip; history notes (local_shell_call / web_search_call / compaction / unknown items / agent_message) are kept in full - no silent truncation.
- control_plane/gate_v2.py: non-stream Responses 	ransform_json is no longer capped by the 4 MB buffer limit.
- mergency/emergency_gateway.py: /health and /gate/health now also expose CoordinatorV2-shaped 	ier{tier} and llm{adapter,loaded,gateway_ready,inflight} (still marked mergency: true, mode: emergency_gateway) so the production watchdog accepts the emergency floor as healthy.
- scripts/ONE_CLICK_START.ps1, scripts/ensure_base_services.ps1: when the full control plane fails to start and the API port is still closed, they automatically invoke mergency_recover.ps1 (EMERGENCY_FALLBACK_ACTIVE); healthy processes are never killed.
- scripts/restore_full_control_plane.ps1 (new): leaves the emergency floor - only when the API port owner is mergency_gateway.py - pauses the watchdog, stops only that process, runs ONE_CLICK_START.ps1 -NoEnsureLlm, verifies the full Coordinator shape, resumes the watchdog.
- manifest.sha256: 20 files, verified ad=[] after deployment.
- Tests: 	ests/run_u051_tests.py 12/12 (new esponses_history_no_truncation), 	ests/test_responses_compat_unit.py 7/7 (new 
o_truncation), new 	ests/test_emergency_fallback_isolated.py, 	ests/u052_prod_verify.py, 	ests/u052_cold_start_drill.py.
- Production evidence lives in the working directory ound_u05_control_plane_recovery/evidence/ (not committed: contains host-specific runtime data).