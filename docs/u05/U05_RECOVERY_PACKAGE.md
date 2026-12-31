# U05 · 恢复包说明（可复现冷启动）

工作目录：`D:\project\本地模型管理\round_u05_control_plane_recovery\`
恢复包根：`recovery\`（16 个文件 + `manifest.sha256`）

## 1. 包结构

```
recovery/
  manifest.sha256                      # 16 个文件的 SHA256 清单（不含自身）
  requirements.lock                    # CPython 3.12 / 零第三方 Python 依赖 / PowerShell 5.1+
  run_coordinator_v2.py                # Coordinator 入口
  usage_api.py                         # 19091 只读用量查询 API
  control_plane/
    __init__.py
    common.py                          # 原子写、port_open、http_json、GPU 查询、心跳、pid_alive
    usage_recorder.py                  # usage_log 23 列；后台单写线程 + 队列 + 批量提交（WAL, synchronous=NORMAL）
    gate_v2.py                         # 19012 内部 Gate + 19000 公共 Gate（1:1 转发、SSE、drain、key 注入）
    coordinator.py                     # 19090 API + idle 状态机 + broker 租约 + 状态持久化 + tier 回滚
  scripts/
    launcher_common.ps1                # WMI detached spawn、命名 Mutex、端口/健康探针、Get-DefaultProdRoot
    ONE_CLICK_START.ps1                # 冷启动入口（Coordinator → llama-swap → usage_api → Open WebUI）
    ensure_base_services.ps1           # 4 个常驻服务独立幂等拉起（watchdog 调用入口）
    usage_api_start.ps1                # usage_api 幂等启动（-Port / -DbPath）
    llama_swap_start.ps1               # llama-swap v275 幂等 detached 启动（不加载模型）
    ensure_openwebui_3001.ps1          # 复用 E:\openwebui_prod\launch_open_webui.ps1
  config/
    orchestrator_prod_p2.template.json # 生产配置模板（{{PROD_ROOT}} / {{SWAP_API_KEY}} / {{OPERATOR_TOKEN}} …）
    llama-swap-prod.template.yaml      # llama-swap 生产模板（4 档、256K、--kv-host-budget auto）
```

测试资产（不在 `recovery\` 内，位于 `tests\`）：

| 文件 | 作用 |
|---|---|
| `tests\run_isolated_tests.py` | 16 项隔离契约测试（动态端口 + mock 后端；不接触生产端口） |
| `tests\mock_llama_swap.py` | mock llama-swap + 双 tier Seppia 后端（可注入 503、慢 SSE、4 路并发观测） |
| `tests\test_prod_config_compat.py` | 真实生产 `orchestrator_prod_p2.json` 脱敏副本只读兼容测试 |

## 2. 依赖锁定

- Python：CPython 3.12（本机验证：`G:\tools\python\cpython-3.12-windows-x86_64-none\python.exe`），**仅标准库**（`http.server`、`http.client`、`sqlite3`、`threading`、`queue`、`urllib`、`subprocess`）。
- PowerShell：Windows PowerShell 5.1+（`Win32_Process.Create` WMI detached spawn、`System.Threading.Mutex`、`Get-NetTCPConnection`）。
- 外部二进制（复用，不 vendoring）：llama-swap v275（`llm.swap_exe`）、Seppia v0.7.0（`llm.seppia_exe`）、Open WebUI `E:\openwebui_prod\bootstrap_serve.py`。
- 无 NuGet / pip / npm 新增依赖。

## 3. 配置模板与占位符

| 占位符 | 含义 |
|---|---|
| `{{PROD_ROOT}}` | 生产根（`%USERPROFILE%\Documents\ChatGPT\qwen4\local_ai_final_production`） |
| `{{SWAP_API_KEY}}` | llama-swap API key（生产值不入库、不入模板） |
| `{{OPERATOR_TOKEN}}` | GPU 强制释放 operator token（生产值不入库） |
| `{{SWAP_EXE}}` / `{{SEPPIA_EXE}}` / `{{A0_MODEL_GGUF}}` / `{{DRAFTER_PATH}}` / `{{KV_ROOT}}` | 二进制与权重路径 |

> 现网 `orchestrator_prod_p2.json` 不需要改任何键即可被重建 Coordinator 读取：
> 缺省 `service.usage_db` → 自动推导 `<ProdRoot>\usage\usage.db`；缺省 `llm.active_tier` → 默认 `abliterated_vision256k`（ctx 262144）；缺省 `llm.manage_swap` → `true`（`--no-manage-swap` 可关）。
> 模板中的 `service.usage_db` / `llm.active_tier` / `llm.idle` 等字段是显式写法，便于新部署；**生产切换不改配置**。

## 4. 冷启动手册（隔离 → 生产）

### 4.1 隔离验证（随时可跑，不碰生产）

```powershell
cd D:\project\本地模型管理\round_u05_control_plane_recovery
& 'G:\tools\python\cpython-3.12-windows-x86_64-none\python.exe' -B tests\run_isolated_tests.py
& 'G:\tools\python\cpython-3.12-windows-x86_64-none\python.exe' -B tests\test_prod_config_compat.py
```

- 通过标准：`RESULT passed=16 failed=0`，`evidence\isolated_test_results.json` 更新；compat 输出 `"ok": true` 且 `"production_ports_untouched": true`。
- 所有测试端口为 127.0.0.1 动态分配；mock 后端；不访问 19000/19012/19090/19013/19091/19151/3001。

### 4.2 生产部署（**需批准**，见 `U05_SWITCH_AND_ROLLBACK.md`）

1. 备份配置/脚本（§1 of 切换文档）。
2. 复制 `recovery\` → `<ProdRoot>\control_plane_recovery\`（排除 `__pycache__`）。
3. 写 5 个 forwarder（`ONE_CLICK_START.ps1`、`ensure_base_services.ps1`、`ensure_openwebui_3001.ps1`、`llama_swap_start.ps1`、`production_candidate\usage_api_start.ps1`）。
4. 语法检查 → `watchdog_maintenance.ps1 -PauseMinutes 20` → 确认 inflight=0 → 停旧 Coordinator/usage_api → `ONE_CLICK_START.ps1 -NoEnsureLlm` → `POST /v1/llm/idle {"enabled":false,"keep_resident":true,"idle_s":5400}` → 验证清单 → `watchdog_maintenance.ps1 -Resume`。

### 4.3 恢复包自检（离线，不启动服务）

```powershell
cd <ProdRoot>\control_plane_recovery
# 校验清单
Get-Content manifest.sha256 | ForEach-Object {
  $h,$p = $_ -split '  ',2
  $a = (Get-FileHash -Algorithm SHA256 -LiteralPath $p).Hash.ToLower()
  if ($a -ne $h) { "MISMATCH $p" }
}
"manifest check done"
& '<python>' -B -c "import py_compile,glob; [py_compile.compile(f, doraise=True) for f in glob.glob('control_plane/*.py')+['run_coordinator_v2.py','usage_api.py']]; print('py_compile ok')"
```

## 5. 文件摘要（`recovery\manifest.sha256`）

| 文件 | SHA256 |
|---|---|
| `config/llama-swap-prod.template.yaml` | `fae96339106da228baf1109aaec1eb884a615ea0b6ae2ed6914606c22a9b2507` |
| `config/orchestrator_prod_p2.template.json` | `1955dc4759d3475ea35a52e52ca8f05c335f9ca7b5ff03cd1a653c663bc48b97` |
| `control_plane/__init__.py` | `1548250b549f78ab7e8724a6999fd612f8f09baa372d320c930e15080123817c` |
| `control_plane/common.py` | `bddc665b4100313e56b771214fa14925b2486aa46afe57aecb70178a0cb9b468` |
| `control_plane/coordinator.py` | `4344e3721b954553d18678e89ee36b15e6cac7c67fedd00f84473c5059c9d2cc` |
| `control_plane/gate_v2.py` | `44ef168d73f49716a86a881ce8ec0c75446d1e0707626e06ed9530f9e1c354fa` |
| `control_plane/usage_recorder.py` | `8302a5b2b84d64ba1c9984466e0d4e259f4eba526170119ff0cdf2602a220f46` |
| `requirements.lock` | `3621e5cfec1924c0f22bf4bb18450743cdb49259d1fed875b53b6f09b9041adb` |
| `run_coordinator_v2.py` | `e431f5562a2a5591114d99493e6e3073250564f74a90f4918071b20b554979fd` |
| `scripts/ensure_base_services.ps1` | `062b8a9eee22fc3c81904fb02e919f2fc7480fafa26edefbfcac97becd7f2428` |
| `scripts/ensure_openwebui_3001.ps1` | `a626e731ddd32840a70fd690785cfefbbf068cd240eb0b91a50a7187a6899f18` |
| `scripts/launcher_common.ps1` | `7ce2f547b1b2b51c223caf7730b21748bd0570607dd27272f0279b399a070e3d` |
| `scripts/llama_swap_start.ps1` | `f58e23d29b7fe9aa2850cd800f22ec2e004f025fc40ea5e40859a23fe62fedb8` |
| `scripts/ONE_CLICK_START.ps1` | `cdff8325a3af8efb8f5bf564b75afaa8a20efd7778e046e62c2cc6474960bcec` |
| `scripts/usage_api_start.ps1` | `81e4b52eb605ee4debc4101384721d7db69ccd5d63f8cb8b651af2e50575492b` |
| `usage_api.py` | `a34ef2e691a238bd96820332e3bd17d342e02dd912d3679d2c063a761400959b` |

## 6. 脱敏说明

- 模板中 `swap_api_key` / `operator_token` 为 `{{SWAP_API_KEY}}` / `{{OPERATOR_TOKEN}}` 占位符；测试用假值 `u05-test-swap-key-not-production` / `u05-test-op-token`。
- 启动器默认 `$ProdRoot` 由 `$env:USERPROFILE` 推导（`Get-DefaultProdRoot`），不含用户名；测试脚本用 `Path.home()`。
- 提交 GitHub 的目录为 `recovery/u05/`（脱敏后源码 + 文档），不含生产配置原件、`usage.db`、日志、证据中的生产路径。
