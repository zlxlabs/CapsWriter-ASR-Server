# 部署维护与升级

从空环境完成首次安装，请先阅读[首次部署与第一次识别](../docs/guides/getting-started.md)。本页说明已有服务的更新脚本、守护进程边界和可选 llama.cpp 动态库准备。各主机个人布局与历史回滚记录见[维护者运维记录](../docs/maintainers/operations.md)，普通部署不需要这些配置。

## 更新脚本做什么

`update.sh` 和 `update.ps1` 在当前 clone 中切换到指定 Git ref，用服务实际使用的 Python 解释器安装依赖，重启一个已有服务，并检查 `/health`。脚本不会创建虚拟环境，也不会创建 PM2、计划任务或其它守护配置。

服务首次启动且确认健康后，再将更新脚本接入自己的守护进程。`hosts.example.toml` 只是无地址、无凭据的参数模板，不会被 shell 或 PowerShell 自动读取。

## 更新已有服务

macOS/Linux 在每个服务 clone 根目录运行。`DEPLOY_PYTHON` 必填，必须指向运行该服务的解释器；脚本优先使用该解释器的 pip，若 pip 不可用则使用 PATH 中的 uv。可以是可执行路径或 PATH 上的命令名。

```sh
DEPLOY_PYTHON="$PWD/.venv/bin/python" \
CW_MODEL_TYPE=paraformer DEPLOY_PROCESS_NAME=my-asr DEPLOY_PORT=6016 \
deploy/update.sh main
```

参数是本地分支名时，脚本会先抓取并优先部署对应的远端跟踪分支（例如 `main` 解析为 `origin/main`）；也可直接显式传 `origin/main`、标签或提交 SHA。脚本在切换工作树前解析一次目标 ref 的提交，并让依赖安装、checkout 和 `/health` 检查共同使用该提交 SHA。因此本地 `main` 落后时不会误部署旧的本地 HEAD。

需要为不同引擎或实例更新时，按实际服务分别设置 `CW_MODEL_TYPE`、`DEPLOY_PROCESS_NAME` 和 `DEPLOY_PORT`。`DEPLOY_PORT` 必须与该实例监听端口一致。

Windows 使用已创建的计划任务，须用 PowerShell 7（`pwsh`）运行；Windows 自带的 PowerShell 5.1 会被脚本开头的 `#Requires -Version 7` 直接拒绝：

```powershell
pwsh -NoProfile -File .\deploy\update.ps1 -Ref <git-ref> -Python .\.venv\Scripts\python.exe -TaskName My-ASR -Port 6016 -ModelType paraformer
```

`-Python` 必填，应指向计划任务实际使用的解释器。脚本优先使用该解释器的 pip，若 pip 不可用则使用 PATH 中的 uv；计划任务的启动脚本和环境变量由部署者自行维护。`-Ref` 可以是本地分支名、`origin/<分支>`、标签或提交 SHA；本地分支名在远端跟踪分支存在时解析为 `origin/<分支>`。

两个脚本会抓取 tags 并解析目标 ref；若传入本地分支名且存在对应远端跟踪分支，则使用 `origin/<分支>`。依赖安装器预检在 detached checkout 之前完成，预检失败不会改变当前 HEAD。预检通过后，脚本切换到解析出的提交、安装目标 requirements，再重启并轮询本机 `/health`，最多等待 300 秒。HTTP 状态非 200、超时或运行进程 `git_sha` 与同一目标提交不同会以非零退出。失败诊断只显示 `/health` 的 `status`、`git_sha`、`model` 和 `worker_alive`。

`/health` 的 `git_sha` 表示当前运行进程启动时加载的代码版本；磁盘上的 Git HEAD 改变后，只有服务重启完成才会更新。

## 可选模型所需的 llama.cpp 动态库

Paraformer、SenseVoice-Sherpa、proxy 不需要 llama.cpp 库。`qwen_asr` 的 GGUF 解码器和 `CW_ALIGNER_BACKEND=gguf` 的强制对齐器依赖 llama.cpp。当前版本由 [`llama_build_info.py`](../core/server/engines/llama_build_info.py) 固定为 `b10621`，动态库必须直接放在 `core/server/engines/llama/bin/b10621/`；程序不会退回 `bin/` 根目录。

从 [llama.cpp b10621 官方发行页](https://github.com/ggml-org/llama.cpp/releases/tag/b10621)获取匹配操作系统和 CPU 架构的资产。仓库中记录的资产包括：

- macOS Apple Silicon：`llama-b10621-bin-macos-arm64.tar.gz`
- Windows x64 Vulkan：`llama-b10621-bin-win-vulkan-x64.zip`
- Windows x64 CPU：`llama-b10621-bin-win-cpu-x64.zip`
- Linux Ubuntu x64 CPU：`llama-b10621-bin-ubuntu-x64.tar.gz`

解压后，当前平台的 `ggml`、`ggml-base` 和 `llama` 三个核心动态库应直接位于 `b10621/` 子目录。Linux GPU 部署需要针对具体发行版、驱动和后端单独验证；本页不提供通用 CUDA/Vulkan 配方。不同平台和后端的资产不能混放进同一版本目录。

保留旧版本库目录，以便回滚到要求旧版本的代码。首次从旧版代码升级时，先按目标提交的 `LLAMA_BUILD` 准备新目录，再重启服务。

## 任务级复盘台账

服务端把每个已受理任务的终态写成一行 JSON，与 DEBUG 滚动日志分开。默认文件是仓库根目录下的 `logs/tasks.jsonl`，按 UTC 零点轮转，轮转文件名为 `tasks.jsonl.YYYY-MM-DD`。台账不写识别文本，也不写 RTF。

环境变量（改完需重启服务）：

| 变量 | 默认 | 含义 |
|---|---|---|
| `CW_TASK_LEDGER_ENABLED` | `1` | `0` / `false` / `off` 关闭台账，不写文件 |
| `CW_TASK_LEDGER_PATH` | `logs/tasks.jsonl` | 台账文件路径 |
| `CW_TASK_LEDGER_RETENTION_DAYS` | `30` | 保留轮转文件的天数；非正整数回退 30 并打一条 `task-ledger-init-degraded` 日志 |

路径不可写时台账初始化 fail-open：服务照常启动，日志里有一条可 grep 的 `task-ledger-init-degraded`。运行期写入失败同样不影响识别。

每行是一个 JSON 对象，`v` 固定为 `1`：

- `event=node_start`：进程就绪时一条，带 `model`、`git_sha`、`llama_build`、`aligner`、`aligner_backend`。
- `event=task` 且 `status=done` 或 `failed`：每个已受理任务恰好一条。`failed` 的 `code` 非空；`done` 的 `code` 为 `null`。同一连接重开任务时，被覆盖的旧任务记 `code=superseded`。
- `event=task` 且 `status=rejected`：任务尚未受理就被拒绝（如 WS `overloaded`、HTTP `server_busy` / `too_many_jobs`），`code` 非空。

任务行的耗时都是同一进程内 `time.monotonic()` 差值，单位秒；没有发生的量写 `null`，不写 `0`：

| 字段 | 含义 |
|---|---|
| `audio_s` | 已解码样本数 / 16000；尚未收到样本时为 `0` |
| `wall_s` | 从受理到终态的墙钟耗时 |
| `recv_s` | 从受理到音频收齐；未收齐为 `null` |
| `tail_s` | 从音频收齐到终态（推理尾延迟）；未收齐为 `null` |
| `infer_s` | 各段 worker 纯推理耗时之和；未推理为 `null`。不是 `time_complete - time_submit` |
| `segments` | 已提交段数 |
| `source` | `mic` 或 `file`；未收齐时可为 `null` |
| `encoding` | 任务编码，默认 `v1` |

汇总用只读脚本，不要手工改台账文件：

```sh
python3 scripts/task_ledger_summary.py logs/tasks.jsonl
python3 scripts/task_ledger_summary.py logs/tasks.jsonl --json
```

脚本会一并读同目录下的轮转文件，按模型、通道（`ws` / `http`）和状态汇总任务数、音频时长、平均与 P95 `tail_s`、平均 `infer_s`、等效 RTF（`infer_s` 之和 / `audio_s` 之和）以及失败与拒绝原因分布。字段为 `null` 的行不进入该字段的均值与分位。
