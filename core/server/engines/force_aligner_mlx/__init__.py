# coding: utf-8
"""
force_aligner_mlx: 原生 MLX 版 Qwen3-ForcedAligner（仅 Apple Silicon）。

与 force_aligner_gguf 是同一对齐模型（Qwen3-ForcedAligner-0.6B）的不同推理后端：
  - force_aligner_gguf: ONNX encoder + llama.cpp(GGUF) decoder，跨平台，需 llama 动态库
  - force_aligner_mlx : Apple MLX / Metal 原生实现，免 llama.cpp；4-bit 峰值显存约 0.9GB

由 CW_ALIGNER_BACKEND=mlx 显式切换（EngineFactory 分流），默认仍走 GGUF，
既有部署零影响。适配层把推理委托给第三方包 mlx-qwen3-asr 的 ForcedAligner，
标点还原（reconcile_aligned_items）在本层用纯 Python + unicodedata 完成，
不导入 GGUF 包的任何模块。
"""
from .. import logger  # noqa: F401
