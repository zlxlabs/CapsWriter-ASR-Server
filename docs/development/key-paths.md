## 关键路径

- [服务端入口](../../start_server.py) — 初始化并启动 ASR Server。
- [Proxy 入口](../../start_proxy.py) — 初始化并启动 ASR Proxy。
- [服务端配置](../../config_server.py) — 网络、模型、并发、分段和 GPU 参数。
- [Proxy 配置](../../config_proxy.py) — 后端地址、权重与监听参数。
- [服务端核心](../../core/server/) — WebSocket、任务处理、worker 与引擎管理。
- [HTTP 文件 runner](../../core/server/http_file_runner.py) — 原容器解码、Job 调度与结果持久 sink。
- [HTTP 持久存储](../../core/server/http_store.py) — 上传/Job/结果的唯一持久真源。
- [任务级台账](../../core/server/task_ledger.py) — 复盘用 JSONL 单一事实源（默认 `logs/tasks.jsonl`）。已受理任务只在 `state.transition_terminal` 写一条终态；`begin_task` 之前的拒绝写 `status=rejected`；不存识别文本、不存 RTF。缺失的耗时（`recv_s` / `tail_s` / `infer_s`）写 JSON `null`，`infer_s` 是各段 worker 纯推理耗时之和。
- [台账汇总](../../scripts/task_ledger_summary.py) — 只读 CLI：`python3 scripts/task_ledger_summary.py logs/tasks.jsonl`（加 `--json` 输出机读结果）。等效 RTF 由读者事后用 `infer_s / audio_s` 计算。
- [Proxy 核心](../../core/proxy/) — 后端连接、健康状态与任务路由。
- [SDK](../../sdk/) — Python 文件转录 API 和命令行。
- [模型支持](../reference/models.md) — 引擎与辅助模型列表。
- [部署说明](../../deploy/README.md) — 依赖安装、进程托管、更新与回滚。
