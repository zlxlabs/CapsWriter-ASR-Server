# CapsWriter ASR Server

源自 [CapsWriter-Offline](https://github.com/HaujetZhao/CapsWriter-Offline) 的独立离线语音识别服务，供各种应用通过 WebSocket 接入。仓库包含多种 ASR 引擎、推荐的 Python SDK，以及可选的多后端负载均衡 proxy。

## 快速开始

第一次部署请从[首次部署与第一次识别](docs/guides/getting-started.md)开始。指南涵盖平台对应的依赖文件、推荐的 Paraformer 模型、健康检查和 SDK 接入入口。

| 部署环境 | 依赖文件 | 说明 |
| --- | --- | --- |
| Windows x64 | `requirements-server.txt` | 还需安装 `colorama`；本仓库未提供 Windows ARM64 配方 |
| macOS Apple Silicon | `requirements-server-macos.txt` | MLX 引擎只支持 Apple Silicon；首次部署也可选择 Paraformer |
| Linux | `requirements-server-linux.txt` | 依赖文件存在；不同发行版和 GPU 安装仍需按指南说明核验 |

## 接入应用

- [Python SDK 安装与首次识别](sdk/README.md) — 推荐的文件转录入口。
- [WebSocket 协议](docs/reference/protocol.md) — 其它语言或自定义客户端可直接使用协议。
- [下游客户端接入指南](docs/guides/下游客户端接入指南.md) — 接入路线与最小示例。

## 能力与模型

`CW_MODEL_TYPE` 可选：

- `paraformer`
- `sensevoice`
- `sensevoice_sherpa`（高速多语种 int8）
- `fun_asr_nano`
- `qwen_asr`（GGUF）
- `qwen_asr_mlx`（Apple Silicon 原生 MLX）
- `qwen_asr_vllm`（Linux / NVIDIA GPU vLLM 侧车）

协议通过 WebSocket 提交音频；`GET /health` 返回服务和推理 Worker 状态。可选 proxy 将多个 ASR 后端汇聚到单一入口。

原生 MLX 对齐器（`CW_ALIGNER_BACKEND=mlx`）与原生 CUDA 对齐器（`CW_ALIGNER_BACKEND=cuda`）均**无需 llama.cpp 动态库**；仅 GGUF 解码器或 GGUF 对齐器需要 llama.cpp 动态库。按首次部署指南选择 `paraformer` 时同样不需要该动态库。

**1 小时真实音频端到端性能速览**（口径：16kHz 3600s 音频，文件转录含标点与字级时间戳。详细参数与启动命令见[模型支持](docs/reference/models.md)。）

| 方案 | 实测条件 | 1 小时端到端 | 资源与定位 |
| --- | --- | --- | --- |
| `sensevoice_sherpa` | Mac mini M2 Pro 16GB，多 Worker CPU int8 | **24.8s（145.2× 实时）** | 峰值内存约 1.5 GB；极速多语种 CPU 档 |
| `qwen_asr_mlx` + `force_aligner_mlx` | Mac mini M2 Pro 16GB，FP16 `bs=16` + 4-bit MLX 对齐器 | **209.37s（17.19× 实时）**；相对逐段 CER 差异 0.00% | 峰值内存约 5.8 GB；Apple Silicon 无损高精度档 |
| `qwen_asr_vllm` + `force_aligner_cuda` | RTX 3060 12GB，BF16 `bs=16` + BF16 CUDA 对齐器 `bs=1` | 服务端 `commit→DONE` **29.75s（121.01× 实时）**；含 115MB WAV 上传全程 **31.64s（113.78× 实时）** | 峰值显存 **9.41 GiB / 12 GiB**；HTTP 满载下 5s 实时 `mic` 抢占 `p50=201.1ms`；NVIDIA GPU 无损高精度 + 百倍速档 |

模型能力、文件目录和首次选择建议见[模型支持](docs/reference/models.md)与[模型下载说明](docs/guides/模型下载的若干问题.md)。

## 进一步阅读

- [部署维护与升级](deploy/README.md)
- [Python SDK](sdk/README.md)
- [ASR 负载均衡代理](docs/guides/ASR负载均衡代理.md)
- [架构与工作流](docs/development/architecture-workflows.md)
- [协议](docs/reference/protocol.md) · [数据流](docs/development/data-flow.md) · [配置热词](docs/guides/热词功能如何使用.md)
- [文档总导航](docs/README.md)
- [项目来源与上游同步记录](UPSTREAM.md)

本仓库从上游 CapsWriter 演进为面向应用接入的服务端项目；来源、取舍和同步方式见 [UPSTREAM.md](UPSTREAM.md)。

## 许可证

本项目使用 [MIT 许可证](LICENSE)。
