# U05 — Control-plane recovery package (reimplemented from API contract)

> `REIMPLEMENTED_FROM_API_CONTRACT`. The original Coordinator / GateV2 / usage_api /
> launcher sources were confirmed unrecoverable. This directory contains a clean-room
> reimplementation that satisfies the live 19090 / 19012 / 19000 / 19091 contract
> recorded in `round_u04_seppia_regression/docs/U04_RECOVERY_STATUS.md`.
> **It is not the original source.**

## Layout

| Path | Purpose |
|---|---|
| `run_coordinator_v2.py` | Coordinator entry (`--config --wait-budget --no-ensure-llm --no-manage-swap --mock-gpu --host --port`) |
| `control_plane/coordinator.py` | 19090 API, idle lifecycle state machine, broker lease, state persistence, tier switch/rollback |
| `control_plane/gate_v2.py` | 19012 internal + 19000 public gates: 1:1 proxy, SSE, abort drain, key injection |
| `control_plane/usage_recorder.py` | `usage_log` writer (background thread, queue, batched commit, WAL + synchronous=NORMAL) |
| `control_plane/common.py` | atomic JSON, port probe, http_json, GPU query, heartbeat, pid_alive |
| `usage_api.py` | 19091 read-only usage query (`/usage/health`, `/usage/summary`) |
| `scripts/` | PowerShell launchers: WMI detached spawn + named mutex single-flight |
| `config/` | `orchestrator_prod_p2.template.json`, `llama-swap-prod.template.yaml` (placeholders only) |
| `requirements.lock` | CPython 3.12, stdlib only; PowerShell 5.1+ |
| `manifest.sha256` | SHA256 of the 16 package files |
| `tests/` | 16 isolated contract tests + mock llama-swap + real-config read-only compatibility test |

## Run the isolated tests (dynamic ports + mock backend; never touches production ports)

```powershell
python -B tests/run_isolated_tests.py        # expect: RESULT passed=16 failed=0
python -B tests/test_prod_config_compat.py   # reads %USERPROFILE%\Documents\ChatGPT\qwen4\local_ai_final_production\config\orchestrator_prod_p2.json
```

`test_prod_config_compat.py` only reads the production config; it writes a sanitized copy with
dynamic ports and dummy secrets into a temp ProdRoot under `logs/` and verifies that:
`tier=abliterated_vision256k`, `ctx=262144`, `usage_db=<ProdRoot>\usage\usage.db`,
and that production listener PIDs are unchanged before/after.

## Production switch

Not executed. See `docs/u05/U05_SWITCH_AND_ROLLBACK.md` (requires approval; window must have
`inflight=0`; llama-swap 19013, Seppia 19151 and Open WebUI 3001 are not touched).

## Secrets

No production key, operator token, user name or absolute user path is stored here. Templates use
`{{SWAP_API_KEY}}` / `{{OPERATOR_TOKEN}}` / `{{PROD_ROOT}}` placeholders.
