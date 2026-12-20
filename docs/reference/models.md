# 模型支持

服务端通过 `CW_MODEL_TYPE` 选择 ASR 引擎。模型文件由使用者自行下载并放在仓库的 `models/` 目录中；服务首次启动会检查所选引擎的必要文件。

| `CW_MODEL_TYPE` | 后端 | 内建能力 | 说明 |
| --- | --- | --- | --- |
| `paraformer` | sherpa-onnx / ONNX | ASR、时间戳 | 推荐用于首次部署；CPU 推理；标点由 Punct-CT-Transformer 补足，不支持热词 |
| `sensevoice` | ONNX | ASR、标点、热词、时间戳 | 包含多语言 SenseVoice ONNX 模型 |
| `sensevoice_sherpa` | sherpa-onnx / ONNX | ASR、标点、时间戳 | sherpa-onnx C++ 内核高速版 SenseVoice（中/英/粤/日/韩），原生标点与字级时间戳，CPU int8 推理，不支持热词；速度显著快于 `sensevoice` |
| `fun_asr_nano` | ONNX + GGUF | ASR、标点、热词、时间戳 | GGUF 解码器，需要 llama.cpp 动态库 |
| `qwen_asr` | ONNX + GGUF | ASR、标点 | Qwen3-ASR 1.7B；时间戳需额外的 Qwen3 ForcedAligner |
| `qwen_asr_mlx` | Apple MLX | ASR、标点 | 只适用于 Apple Silicon；首次运行可从 Hugging Face 下载模型，或用 `CW_MLX_MODEL` 指向本地模型目录；可选 4/8-bit 量化（`CW_MLX_QUANT_BITS`）；时间戳需额外的 ForcedAligner（默认外挂 GGUF，可用 `CW_ALIGNER_BACKEND=mlx` 切换原生 MLX 版，免 llama.cpp） |
| `qwen_asr_vllm` | vLLM OpenAI HTTP 侧车 | ASR、标点 | 把批解码投递到独立 `vllm serve` 进程（OpenAI 兼容 HTTP），本服务进程不加载 PyTorch/vLLM；Linux/NVIDIA GPU 推荐；时间戳需额外的 ForcedAligner（默认外挂 GGUF，可用 `CW_ALIGNER_BACKEND=cuda` 切换 CUDA 原生 PyTorch 版） |

## 中文数字改写

服务端的 `format_num` 默认关闭，不再对识别正文执行旧版中文数字正则 ITN，避免对现役 Qwen3-ASR 等模型已经输出的正文进行静默改写。需要兼容旧版模型时，可显式设置环境变量后启动服务：

```bash
export CW_FORMAT_NUM=1       # 也支持 true、yes、on
```

未设置 `CW_FORMAT_NUM` 时保持默认关闭；`format_spell` 的默认值不受此开关影响。


## 当前冻结模型

`fun_asr_nano` 与纯 ONNX `sensevoice` 当前处于冻结状态：小团队没有在线部署消费者，因此不为它们继续投入部署维护。新部署优先选择 `qwen_asr_mlx`、`qwen_asr` 或 `sensevoice_sherpa`；只有出现明确在线部署需求并附运行证据时，才重新评估冻结状态。

## Qwen3-ASR MLX 引擎调优（Apple Silicon）

`qwen_asr_mlx` 支持 GPU 批解码与原生 MLX 对齐器，典型推荐搭配（单机 16GB/64GB Mac）：

```bash
export CW_MODEL_TYPE=qwen_asr_mlx
export CW_MLX_BATCH_SIZE=16          # 单次 GPU 批解码段数上限；64GB 内存机器可试 32
export CW_MLX_BATCH_WAIT_MS=50       # 长文件凑批最大微等毫秒数；0 表示不等待
export CW_MLX_QUANT_BITS=8           # ASR 模型 8-bit 量化（0=FP16 不量化 / 4 / 8，默认 0；实测对比见下文）
export CW_MAX_INFLIGHT_SEGMENTS=32   # 每任务在途段上限，配合凑批窗口
export CW_ALIGNER_BACKEND=mlx        # 原生 MLX 对齐器：免 llama.cpp 动态库，1 小时素材对齐器单组件约 37.7s（4-bit；全链路见下文实测对比）
export CW_MLX_ALIGNER_BITS=4         # 对齐器 4-bit 量化（峰值显存约 0.9GB，实测对齐时间戳 start_time 与 FP16 一致）
```

环境变量说明：

- `CW_MLX_BATCH_SIZE`：单次 GPU 批解码段数上限（默认 16，正整数）；设为 1 退回逐段推理。批解码与逐段数学等价。
- `CW_MLX_BATCH_WAIT_MS`：长文件首批凑批的最大微等毫秒数（默认 50，非负整数）；mic/命令/is_final 段永不等待。
- `CW_MLX_QUANT_BITS`：ASR 模型权重量化位数（默认 `0` = FP16 不量化；`4` / `8` = 模型加载后用 `mlx_qwen3_asr.convert.quantize_model`（`group_size=64`）原地组量化，再 `mx.eval` + `mx.clear_cache`；其他值加载配置即报错）。与 `CW_MLX_ALIGNER_BITS` 共用同一套取值规则。
- `CW_ALIGNER_BACKEND`：文件任务字级时间戳的对齐器后端，`gguf`（默认，外挂 GGUF 对齐器，需 llama.cpp 动态库）、`mlx`（原生 MLX 版，仅 Apple Silicon）、`cuda`（CUDA 原生 PyTorch 版，NVIDIA GPU）或 `interpolate`（零推理开销的段内线性插值，见下文专节）。实测同素材下 4-bit 原生 MLX 版比外挂 GGUF 版快约 3.9 倍。
- `CW_MLX_ALIGNER_MODEL`：MLX 对齐器模型来源（默认 `Qwen/Qwen3-ForcedAligner-0.6B`，HF repo id 或本地目录）。
- `CW_MLX_ALIGNER_DTYPE`：MLX 对齐器权重 dtype（`float16`/`bfloat16`，空为库默认）。
- `CW_MLX_ALIGNER_BITS`：MLX 对齐器量化位数（默认 `4`；`8` 更高精度；`0` 为 FP16 不量化）。

选择 `CW_ALIGNER_BACKEND=mlx` 时不再需要 llama.cpp 动态库与 `models/Qwen3-ForcedAligner/` 下的 GGUF/ONNX 资产；`deploy/update.sh` 的 llama 预检也会相应跳过。与 CUDA 对齐器一样，原生 MLX 对齐器也会按当前分段音频时长裁剪越界时间戳（对齐器分类头不受输入分段时长约束），防止跨段正文交错污染。

### Qwen3-ASR MLX 量化与切段实测（Mac Studio M1 Max）

口径：Mac Studio M1 Max，`BV14Fh86CEew.m4a`，2231.3 秒（约 37 分钟）真实音频；实时倍率 = 音频时长 ÷ 端到端耗时。「字差异率」是该行正文相对 FP16 行的差异占比。

| 配置 | 端到端耗时 | 实时倍率 | 峰值内存 | 字差异率 |
| --- | --- | --- | --- | --- |
| FP16，60 秒切段，不排序 | 112.07s | 19.9× | 17.8 GB | 基准 |
| Q8，30 秒切段，超批按长度排序 | 40.31s | 55.4× | 9.0 GB | 0.06% |
| Q4，30 秒切段，超批按长度排序 | 43.00s | 51.9× | 7.9 GB | 0.70% |

- 后两行相对第一行同时改变了量化位数、切段上限与超批排序三项，19.9× → 55.4× 是三项合计的收益，不能归到单独一项。切段上限单独量到的贡献：段长 60 秒改 30 秒后，4-bit MLX ForcedAligner 单组件由 23.41s 降到 19.90s。
- 推荐生产实例设 `CW_MLX_QUANT_BITS=8`：三行里最快，字差异率 0.06%；`4` 比 `8` 再省约 1.1 GB 内存，但略慢且字差异率升到 0.70%。不设则保持 FP16，行为与之前一致。
- 超批排序与 30 秒切段上限都不需要配置：段数超过 `CW_MLX_BATCH_SIZE` 时，`decode_streams` 自动按音频长度升序分组后按 `CW_MLX_BATCH_SIZE` 切片，同批长度相近，左填充与 encoder padding 最少，结果仍按原位置写回；不超过时单批直跑，行为与之前一致。切段上限见下文「首次选择」一节。

## Qwen3-ASR vLLM 侧车 + CUDA 对齐器（Linux / NVIDIA GPU）

`qwen_asr_vllm` 把 ASR 批解码投递到独立的 `vllm serve` 进程（OpenAI 兼容 HTTP 侧车），本服务进程零 PyTorch/vLLM 依赖；文件任务字级时间戳用 `CW_ALIGNER_BACKEND=cuda` 切到 CUDA 原生 PyTorch 对齐器（`Qwen3-ForcedAligner-0.6B` BF16）。RTX 3060 12GB 同卡共存要区分单组件估算与 1 小时真实全链路实测：单组件基准中 `vllm serve`（`c=16`）约 6.10 GiB、CUDA 对齐器（`bs=1`）新增约 1.83 GiB；全链路实测静默显存 6.78 GiB、1 小时压测峰值 **9.41 GiB / 12 GiB**（零 OOM，余量约 2.6 GiB）。早先「约 7.9 GiB」是单组件相加估算，不是全链路峰值。

### 1. 启动 vLLM 侧车

```bash
# 独立进程启动（与 CapsWriter 服务同机；显存紧张时可下调 --gpu-memory-utilization）
vllm serve Qwen/Qwen3-ASR-1.7B \
  --dtype bfloat16 \
  --gpu-memory-utilization 0.48 \
  --max-model-len 2048 \
  --max-num-seqs 32
```

RTX 3060 12GB 单组件基准（`Qwen3-ASR-1.7B` BF16，`c=16` 峰值显存 6.10 GiB）：1 小时素材 ASR 仅 29.7s（约 121× 实时）。侧车是独立进程，可与同机其他服务共享同一份 `vllm serve`。

同机 1 小时真实端到端（BF16 `bs=16` + BF16 CUDA 对齐器 `bs=1`，文件转录含标点与字级时间戳）：服务端 `commit→DONE` **29.75s（121.01× 实时）**、含 115MB WAV 上传全程 **31.64s（113.78× 实时）**；HTTP 满载下 5s 实时 `mic` 抢占 `p50=201.1ms`。

### 2. CapsWriter 侧环境变量

```bash
export CW_MODEL_TYPE=qwen_asr_vllm
export CW_VLLM_BASE_URL=http://127.0.0.1:8018   # 侧车根地址
export CW_VLLM_BATCH_SIZE=16                     # 并发投递上限
export CW_VLLM_FREQUENCY_PENALTY=0.1             # 抑制贪心解码重复幻觉循环；范围 0.0~2.0，设 0 完全禁用
export CW_MAX_INFLIGHT_SEGMENTS=32               # 每任务在途段上限，配合凑批窗口
export CW_ALIGNER_BACKEND=cuda                   # CUDA 原生 PyTorch 对齐器，免 llama.cpp
export CW_CUDA_ALIGNER_DTYPE=bfloat16            # 权重 dtype（bfloat16/float16）
export CW_CUDA_ALIGNER_DEVICE=cuda:0             # torch device
```

### 2.5 请求参数：重复幻觉抑制

`CW_VLLM_FREQUENCY_PENALTY`（默认 `0.1`，范围 `0.0~2.0`，设 `0` 禁用）：标准 OpenAI
采样参数，随 `/v1/chat/completions` 请求体透传给 vLLM。`vllm serve` 在
`temperature=0.0` 且无重复惩罚时，真实长音频上有段会陷入 512-token 重复幻觉循环
（1 小时实测 45/186 段中招，单段耗时暴增 4 倍）；实测 `frequency_penalty=0.1` 可把
循环段压回正常耗时并完整找回被循环吞掉的语音，正常段文字保持不变。设 `0` 时请求
体完全省略该键，兼容拒绝未知参数的严格代理。

### 3. CUDA 对齐器实测与部署注意

- CUDA 对齐器**固定按单段 `bs=1` 调用**官方 `qwen-asr` 包（不对外暴露批大小开关）：实测 `bs>=4` 变长批处理有 2.2s~4.4s 时间戳漂移；`bs=1` 下 1 小时素材（277 段 `15s+2s`）仅 18.65s（约 193× 实时），时间戳 0.0ms 偏差，新增显存约 1.83 GiB。
- 对齐器与 `vllm serve` 同卡共存（RTX 3060 12GB）：单组件估算为 `vllm serve`（`c=16`）约 6.10 GiB、CUDA 对齐器（`bs=1`）新增约 1.83 GiB；1 小时真实全链路实测静默显存 6.78 GiB、压测峰值 **9.41 GiB / 12 GiB**（零 OOM，余量约 2.6 GiB）。早先「约 7.9 GiB」是单组件相加估算，不是全链路峰值。
- **段级时间戳裁剪**：Qwen3-ForcedAligner 用 5000 类（0..400s，80ms 步长）分类头预测时间戳，不受输入分段音频时长约束；密集/重复文本下底层会吐出远超分段时长的时间戳。CUDA 与 MLX 对齐器都会先把时间戳硬裁进当前分段音频时长 `[0, 段长]` 再叠加段偏移，确保段级输出严格落在段内，防止越界时间戳在 overlap 归并时把本段文字交错插入后续段正文。
- `deploy/update.sh`：`CW_ALIGNER_BACKEND` 规范化后为 `cuda` 时跳过 llama 预检（CUDA 对齐器不链 llama.cpp，不再需要 llama 动态库与 `models/Qwen3-ForcedAligner/` 下的 GGUF/ONNX 资产）。

## 段内线性插值对齐后端（`CW_ALIGNER_BACKEND=interpolate`）

只对段落级时间定位有需求的下游（例如把 `tokens`/`timestamps` 聚合成 80~300 字的
大段落、再按段落切字幕或生成索引），可以完全跳过 ForcedAligner 推理：

```bash
export CW_ALIGNER_BACKEND=interpolate   # 段内线性插值对齐器：无模型、无 GPU、无 llama.cpp
```

- **实现**：`core/server/engines/interpolate_aligner.py::InterpolateAligner`。按字符切分正文，把 `[0, 本段音频时长]` 均分给每个字符，再叠加段偏移 `offset_sec`；不加载任何模型，构造与 `cleanup()` 都是轻量/幂等操作。
- **契约与推理后端完全一致**：`len(tokens) == len(timestamps)` 且 `"".join(tokens) == text_accu`（标点与空格逐字保留），时间戳单调非降且全部落在 `[offset_sec, offset_sec + 本段音频时长]` 内。下游无需区分后端。
- **精度**：≤30s 段内线性插值，字级时间误差约 ±1~2s。每个切点都按本段实际音频重新计算，误差不跨段累积漂移（切点归零）。需要字级精度的场景仍应用 `gguf`/`mlx`/`cuda`。
- **代价**：串行对齐不再是瓶颈。以 Mac Studio 30s 切段 + Q8 为例，37 分钟音频端到端 88.6s 中约 22s 花在 ForcedAligner 上，切到 `interpolate` 后这部分归零。
- **部署**：`deploy/update.sh` 对该值跳过 llama.cpp 预检（不依赖 llama 动态库与 `models/Qwen3-ForcedAligner/` 资产）。注意 `qwen_asr` / `fun_asr_nano` 的 **ASR 本体**仍依赖 llama.cpp，其预检不受本开关影响。
- **兼容**：默认仍为 `gguf`，不设该变量时行为与之前完全一致。

## 1 小时端到端实测对比

口径：16kHz 单声道 3600s 真实语音，全链路含解码、切段、ASR、字级时间戳对齐、标点与契约校验（`len(tokens)==len(timestamps)` 且 `"".join(tokens)==text_accu`）。下表只列已实测方案。M1 Max 64GB 可配 `CW_MLX_BATCH_SIZE=32`，但本表没有该机的 1 小时数字。上文 MLX 调优示例里「约 37.7s」与 CUDA 章节「ASR 仅 29.7s」「对齐器 18.65s」都是单组件耗时，不是本表全链路。

| 方案 / 实测硬件 | 模型精度与对齐器 | 1 小时端到端耗时与实时倍率 | 显存/内存占用 | 备注 |
| --- | --- | --- | --- | --- |
| `sensevoice_sherpa` / Mac mini M2 Pro 16GB | 多 Worker CPU int8；原生标点与字级 CTC 时间戳，无外置对齐器 | **24.8s（145.2× 实时）** | 峰值内存约 1.5 GB | 极速多语种 CPU 档。本档实测未单列相对逐段 CER 与并发 `mic` 抢占延迟。 |
| `qwen_asr_mlx` + `force_aligner_mlx` / Mac mini M2 Pro 16GB | FP16 `bs=16` + 4-bit MLX 对齐器 | **209.37s（17.19× 实时）** | 峰值内存约 5.8 GB | Apple Silicon 无损高精度档。相对逐段 CER 差异 0.00%。未单列并发 `mic` 抢占延迟。 |
| `qwen_asr_vllm` + `force_aligner_cuda` / RTX 3060 12GB | BF16 `bs=16` + BF16 CUDA 对齐器 `bs=1` | 服务端 `commit→DONE` **29.75s（121.01× 实时）**；含 115MB WAV 上传全程 **31.64s（113.78× 实时）** | 峰值显存 **9.41 GiB / 12 GiB**（静默 6.78 GiB，零 OOM，余量约 2.6 GiB） | NVIDIA GPU 无损高精度 + 百倍速档。HTTP 满载下 5s 实时 `mic` 抢占 `p50=201.1ms`。本行未单列 CER 百分比。 |

## 首次选择

首次部署推荐 `paraformer`：仓库已有 sherpa-onnx 依赖路径，模型只需准备 Paraformer 与标点模型，不需要 llama.cpp，也不要求 GPU。依赖安装与目录结构见[首次部署指南](../guides/getting-started.md)。

追求识别速度的多语种部署推荐 `sensevoice_sherpa`：sherpa-onnx C++ 内核直接加载官方 int8 模型，中/英/粤/日/韩 5 语种均原生输出标点与字级 CTC 时间戳，不需要外置 Punct-CT-Transformer 与强制对齐器。**模型版本锁定官方原版 `sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17`，切勿使用 2025-09-09 的无标点粤语微调版**（该版本缺失标点与 ITN，会破坏输出契约）。语言由 `CW_SENSEVOICE_SHERPA_LANGUAGE` 在启动期绑定（默认 `auto`，允许 `zh`/`en`/`ja`/`ko`/`yue`）；线程数用 `CW_SENSEVOICE_SHERPA_THREADS` 调整（默认 4）。

`sensevoice_sherpa` 与 `qwen_asr_mlx` 的文件任务切点弹性延长上限按引擎取值：取 `min(seg_max_cut, 30)` 秒（`config_server.py::ServerConfig.seg_max_cut_sensevoice_sherpa` 与 `seg_max_cut_qwen_asr_mlx`，均为 `30.0`），其余引擎维持全局 `seg_max_cut`（默认 72 秒）。SenseVoice 的原因是长段识别成本超线性上涨——同样本（2231.3s 音频，4 Worker × 2 线程）把上限从 72 秒压到 30 秒，端到端由 86 倍实时升到 113 倍，正文字数不降（13338 → 13504）。`qwen_asr_mlx` 的原因是 30 秒段更短更均匀：Mac Studio M1 Max 上 4-bit MLX 对齐器单组件由 23.41s 降到 19.90s，配合量化与超批排序端到端由 19.9 倍升到 55.4 倍实时（见上文「Qwen3-ASR MLX 量化与切段实测」）。取值逻辑见 `core/server/segmenter.py::effective_max_cut`。

如需原生标点和热词支持，可选择 `sensevoice`。Fun-ASR-Nano 和 Qwen3-ASR 使用 GGUF 解码器或对齐器，除模型文件外还要准备与当前代码版本匹配的 llama.cpp 动态库。MLX 后端仅适用于 Apple Silicon。

| 引擎 | 模型目录 |
| --- | --- |
| Paraformer | `models/Paraformer/speech_paraformer-large-vad-punc_asr_nat-zh-cn-16k-common-vocab8404-onnx/` |
| Punct-CT-Transformer | `models/Punct-CT-Transformer/sherpa-onnx-punct-ct-transformer-zh-en-vocab272727-2024-04-12/` |
| SenseVoice | `models/SenseVoice-Small/Sensevoice-Small-ONNX/` |
| SenseVoice-Sherpa | `models/SenseVoice-Sherpa/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17/` |
| Fun-ASR-Nano | `models/Fun-ASR-Nano/Fun-ASR-Nano-GGUF/` |
| Qwen3-ASR GGUF | `models/Qwen3-ASR/Qwen3-ASR-1.7B/` |
| Qwen3 ForcedAligner | `models/Qwen3-ForcedAligner/Qwen3-ForcedAligner-0.6B/` |

所有模型下载入口和必须保留的解压目录层次见[模型下载说明](../guides/模型下载的若干问题.md)。引擎能力列表对应各引擎实现的 `capabilities` 声明；没有内建标点或时间戳时，服务会尝试加载配置的辅助模型。

## GGUF 模型转换

本仓不再内置 llama.cpp 的 GGUF 转换器。如需从 Hugging Face 模型转换为 GGUF，请检出上游 llama.cpp 的 [`b7750` 标签](https://github.com/ggml-org/llama.cpp/tree/b7750)，使用该标签下的 [`convert_hf_to_gguf.py`](https://github.com/ggml-org/llama.cpp/blob/b7750/convert_hf_to_gguf.py) 及同一标签下的 [`gguf-py`](https://github.com/ggml-org/llama.cpp/tree/b7750/gguf-py)。仅运行服务无需执行转换器。
