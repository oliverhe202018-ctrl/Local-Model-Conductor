# U05 · 恢复包说明（可复现冷启动）

工作目录：`D:\project\本地模型管理\round_u05_control_plane_recovery\`
恢复包根：`recovery\`（20 个文件 + `manifest.sha256`；U05.1 新增 Responses 兼容层与应急路径，U05.2 新增应急兜底与 `restore_full_control_plane.ps1`）

## 1. 包结构

```
recovery/
  manifest.sha256                      # 20 个文件的 SHA256 清单（不含自身）
  requirements.lock                    # CPython 3.12 / 零第三方 Python 依赖 / PowerShell 5.1+
  run_coordinator_v2.py                # Coordinator 入口
  usage_api.py                         # 19091 只读用量查询 API
  control_plane/
    __init__.py
    common.py                          # 原子写、port_open、http_json、GPU 查询、心跳、pid_alive
    usage_recorder.py                  # usage_log 23 列；后台单写线程 + 队列 + 批量提交（WAL, synchronous=NORMAL）
    gate_v2.py                         # 19012 内部 Gate + 19000 公共 Gate（1:1 转发、SSE、drain、key 注入）
    responses_compat.py                # U05.1 重实现：Codex Responses API 适配（custom/namespace/agent_message/SSE）
    coordinator.py                     # 19090 API + idle 状态机 + broker 租约 + 状态持久化 + tier 回滚
  emergency/
    emergency_gateway.py               # U05.1 新实现：无状态应急网关（直通 llama-swap，不启停模型）
  scripts/
    launcher_common.ps1                # WMI detached spawn、命名 Mutex、端口/健康探针、Get-DefaultProdRoot
    ONE_CLICK_START.ps1                # 冷启动入口（Coordinator → llama-swap → usage_api → Open WebUI）
    ensure_base_services.ps1           # 4 个常驻服务独立幂等拉起（watchdog 调用入口）
    usage_api_start.ps1                # usage_api 幂等启动（-Port / -DbPath）
    llama_swap_start.ps1               # llama-swap v275 幂等 detached 启动（不加载模型）
    ensure_openwebui_3001.ps1          # 复用 E:\openwebui_prod\launch_open_webui.ps1
    emergency_recover.ps1              # U05.1 新实现：独立应急恢复（不杀健康进程，幂等）
    restore_full_control_plane.ps1     # U05.2 新增：从 emergency_gateway 兜底恢复完整 Coordinator/GateV2
  config/
    orchestrator_prod_p2.template.json # 生产配置模板（{{PROD_ROOT}} / {{SWAP_API_KEY}} / {{OPERATOR_TOKEN}} …）
    llama-swap-prod.template.yaml      # llama-swap 生产模板（4 档、256K、--kv-host-budget auto）
```

测试资产（不在 `recovery\` 内，位于 `tests\`）：

| 文件 | 作用 |
|---|---|
| `tests\run_isolated_tests.py` | 16 项隔离契约测试（动态端口 + mock 后端；不接触生产端口） |
| `tests\run_u051_tests.py` | 12 项 U05.1/U05.2 专项测试（Responses 含不截断 / CUDA / usage / 应急路径） |
| `tests\mock_llama_swap.py` | mock llama-swap + 双 tier Seppia 后端（可注入 503、慢 SSE、4 路并发观测） |
| `tests\test_prod_config_compat.py` | 真实生产 `orchestrator_prod_p2.json` 脱敏副本只读兼容测试 |
| `tests\test_real_backend_compat.py` | 隔离控制面连接真实 llama-swap/Seppia 的兼容与接管测试 |
| `tests\test_responses_compat_unit.py` | Responses API 适配单元测试（6 项） |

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
& 'G:\tools\python\cpython-3.12-windows-x86_64-none\python.exe' -B tests\run_u051_tests.py
& 'G:\tools\python\cpython-3.12-windows-x86_64-none\python.exe' -B tests\test_responses_compat_unit.py
& 'G:\tools\python\cpython-3.12-windows-x86_64-none\python.exe' -B tests\test_prod_config_compat.py
& 'G:\tools\python\cpython-3.12-windows-x86_64-none\python.exe' -B tests\test_real_backend_compat.py
```

- 通过标准：`run_isolated_tests.py` 为 `RESULT passed=16 failed=0`；`run_u051_tests.py` 为 `RESULT passed=11 failed=0`；`test_responses_compat_unit.py` 6/6 PASS；compat 输出 `"ok": true` 且 `"production_ports_untouched": true`；真实后端输出 `"ok": true, loads=0, unloads=0`。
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
| `control_plane/common.py` | `14a32fd681419c5d032d2e31ba6014c36ae63a2a37fd49c2d170070d143372d7` |
| `control_plane/coordinator.py` | `e88e1ab15ba87c581fe59bd60badcc4f56a9246a1526914f393ed87f0f962ecd` |
| `control_plane/gate_v2.py` | `f4809304f5e107e8d201d77c9eaf8fee76c2cd9f8fdaaf407d661cd1df697d91` |
| `control_plane/responses_compat.py` | `21736b288f664aa953ae8d42074b29b5caea0f1265155c487e8cf005237bca2b` |
| `control_plane/usage_recorder.py` | `1fa20ba65a59c0dab13f35980f32800750d467ae62c7bc01e2340064a11a03f9` |
| `emergency/emergency_gateway.py` | `1ff3293fa39170260e60ce1c53835176507cdd38317901c5820bb49d4349de14` |
| `requirements.lock` | `3621e5cfec1924c0f22bf4bb18450743cdb49259d1fed875b53b6f09b9041adb` |
| `run_coordinator_v2.py` | `e431f5562a2a5591114d99493e6e3073250564f74a90f4918071b20b554979fd` |
| `scripts/ensure_base_services.ps1` | `b3e0218ea5e0e71eb132352c1a8f9ae386db3cf9a698d038513a81079a03df91` |
| `scripts/ensure_openwebui_3001.ps1` | `a626e731ddd32840a70fd690785cfefbbf068cd240eb0b91a50a7187a6899f18` |
| `scripts/emergency_recover.ps1` | `ea7de3e7fdba9ffedbdaff3f1043cecc34f0755ac25f0d3a5ea2621092ac3193` |
| `scripts/launcher_common.ps1` | `7ce2f547b1b2b51c223caf7730b21748bd0570607dd27272f0279b399a070e3d` |
| `scripts/llama_swap_start.ps1` | `f58e23d29b7fe9aa2850cd800f22ec2e004f025fc40ea5e40859a23fe62fedb8` |
| `scripts/ONE_CLICK_START.ps1` | `32f06dde9daf6ce961004177d32c3b4fd371357468808dc137bc2c9bf281076e` |
| `scripts/usage_api_start.ps1` | `81e4b52eb605ee4debc4101384721d7db69ccd5d63f8cb8b651af2e50575492b` |
| `scripts/restore_full_control_plane.ps1` | `4a3a4c5ee813f3d0965db350928729ef56da38864c86df54bf354cf990447c33` |
| `usage_api.py` | `a34ef2e691a238bd96820332e3bd17d342e02dd912d3679d2c063a761400959b` |

## 6. 脱敏说明

- 模板中 `swap_api_key` / `operator_token` 为 `{{SWAP_API_KEY}}` / `{{OPERATOR_TOKEN}}` 占位符；测试用假值 `u05-test-swap-key-not-production` / `u05-test-op-token`。
- 启动器默认 `$ProdRoot` 由 `$env:USERPROFILE` 推导（`Get-DefaultProdRoot`），不含用户名；测试脚本用 `Path.home()`。
- 提交 GitHub 的目录为 `recovery/u05/`（脱敏后源码 + 文档），不含生产配置原件、`usage.db`、日志、证据中的生产路径。
