# coding: utf-8
"""
force_aligner_cuda: CUDA 原生 PyTorch 版 Qwen3-ForcedAligner（NVIDIA GPU）。

与 force_aligner_gguf 是同一对齐模型（Qwen3-ForcedAligner-0.6B）的不同推理后端：
  - force_aligner_gguf: ONNX encoder + llama.cpp(GGUF) decoder，跨平台，需 llama 动态库
  - force_aligner_cuda: 原生 PyTorch（BF16/FP16），免 llama.cpp；RTX 3060 12GB
    实测 bs=1 下 193× 实时（1 小时素材 18.65s），新增显存约 1.83 GiB

由 CW_ALIGNER_BACKEND=cuda 显式切换（EngineFactory 分流），默认仍走 GGUF，
既有部署零影响。推理委托给官方 PyPI 包 qwen-asr 的 Qwen3ForcedAligner，
标点还原（reconcile_aligned_items）由共享模块 aligner_reconcile 用纯
Python + unicodedata 完成，不导入 GGUF 包的任何模块。
"""
from .. import logger  # noqa: F401
