# coding: utf-8
from typing import Any, Dict, Type, Optional
from .base import BaseASREngine, BasePuncEngine, BaseAlignEngine
from config_server import (
    ServerConfig as Config,
    ParaformerArgs, SenseVoiceArgs, SenseVoiceSherpaArgs,
    FunASRNanoGGUFArgs, Qwen3ASRGGUFArgs, QwenASRMLXArgs, QwenASRVLLMArgs,
    ModelPaths, ForceAlignerGGUFArgs, ForceAlignerMLXArgs, ForceAlignerCUDAArgs
)


class EngineFactory:
    """
    引擎工厂类
    
    统一管理所有识别引擎、标点引擎和对齐引擎的实例化逻辑。
    使用延迟加载模式避免启动过慢。
    """

    # --- ASR 引擎加载器 ---

    @staticmethod
    def _load_sensevoice():
        from .sensevoice_onnx.asr_engine import SenseVoiceEngine, SenseVoiceConfig
        return SenseVoiceEngine, SenseVoiceConfig, SenseVoiceArgs

    @staticmethod
    def _load_paraformer():
        from .paraformer_onnx.asr_engine import ParaformerEngine, ParaformerConfig
        return ParaformerEngine, ParaformerConfig, ParaformerArgs

    @staticmethod
    def _load_sensevoice_sherpa():
        from .sensevoice_sherpa.asr_engine import SenseVoiceSherpaEngine, SenseVoiceSherpaConfig
        return SenseVoiceSherpaEngine, SenseVoiceSherpaConfig, SenseVoiceSherpaArgs

    @staticmethod
    def _load_fun_asr_nano():
        from .fun_asr_gguf.asr_engine import FunASREngine, ASREngineConfig as FunASRConfig
        return FunASREngine, FunASRConfig, FunASRNanoGGUFArgs

    @staticmethod
    def _load_qwen_asr():
        from .qwen_asr_gguf.asr_engine import QwenASREngine, ASREngineConfig as QwenASRConfig
        return QwenASREngine, QwenASRConfig, Qwen3ASRGGUFArgs

    @staticmethod
    def _load_qwen_asr_mlx():
        # 延迟导入：mlx_qwen3_asr 仅 Apple Silicon 可用，import 推迟到选中此引擎时
        from .qwen_asr_mlx.asr_engine import QwenASRMLXEngine, MLXEngineConfig
        return QwenASRMLXEngine, MLXEngineConfig, QwenASRMLXArgs

    @staticmethod
    def _load_qwen_asr_vllm():
        # 延迟导入：只在选中侧车引擎时加载 HTTP 适配层，不把 aiohttp 拖进其他引擎的导入链
        from .qwen_asr_vllm.asr_engine import QwenASRVLLMEngine, VLLMEngineConfig
        return QwenASRVLLMEngine, VLLMEngineConfig, QwenASRVLLMArgs

    _ASR_LOADERS = {
        'sensevoice': _load_sensevoice,
        'paraformer': _load_paraformer,
        'sensevoice_sherpa': _load_sensevoice_sherpa,
        'fun_asr_nano': _load_fun_asr_nano,
        'qwen_asr': _load_qwen_asr,
        'qwen_asr_mlx': _load_qwen_asr_mlx,
        'qwen_asr_vllm': _load_qwen_asr_vllm,
    }

    @staticmethod
    def create_asr_engine(model_type: str) -> BaseASREngine:
        """创建 ASR 核心引擎"""
        model_type = model_type.lower()
        if model_type not in EngineFactory._ASR_LOADERS:
            raise ValueError(f"EngineFactory: 不支持的 ASR 类型 '{model_type}'")

        loader = EngineFactory._ASR_LOADERS[model_type]
        EngineClass, ConfigClass, ArgsObj = loader()
        
        config_data = {k: v for k, v in ArgsObj.__dict__.items() if not k.startswith('_')}
        config = ConfigClass(**config_data)
        
        return EngineClass(config)

    # --- 辅助引擎加载器 ---

    @staticmethod
    def create_punc_engine() -> BasePuncEngine:
        """创建标点引擎 (目前使用 CT-Transformer)"""
        from .ct_transformer.punc_engine import CTTransformerPuncEngine
        model_path = ModelPaths.punc_model_dir.as_posix()
        return CTTransformerPuncEngine(model_path, num_threads=Config.punc_num_threads)

    @staticmethod
    def create_align_engine() -> BaseAlignEngine:
        """创建对齐引擎：按 CW_ALIGNER_BACKEND 分流 gguf（默认）/ mlx / cuda / interpolate。"""
        backend = Config.aligner_backend.lower()
        if backend == 'gguf':
            try:
                from .force_aligner_gguf.align_engine import QwenForceAligner, AlignerConfig
                align_cfg_data = {
                    k: v for k, v in ForceAlignerGGUFArgs.__dict__.items() 
                    if not k.startswith('_')
                }
                config = AlignerConfig(**align_cfg_data)
                return QwenForceAligner(config)
            except Exception as e:
                # 检查模型文件是否错放到上级目录
                aligner_dir = ModelPaths.force_aligner_gguf_dir
                aligner_files = [
                    ModelPaths.force_aligner_gguf_encoder_frontend,
                    ModelPaths.force_aligner_gguf_encoder_backend,
                    ModelPaths.force_aligner_gguf_llm_decode,
                ]
                misplaced = None
                for parent in aligner_dir.parents:
                    if any((parent / fp.name).exists() for fp in aligner_files):
                        misplaced = f"模型文件似乎错放到了上级目录，应解压到：{aligner_dir}"
                        break
                diagnosis = f"；{misplaced}" if misplaced else ""
                raise RuntimeError(f"对齐模型加载失败：{e}{diagnosis}") from e
        elif backend == 'mlx':
            from .force_aligner_mlx.align_engine import MLXForceAligner, MLXAlignerConfig
            mlx_cfg_data = {
                k: v for k, v in ForceAlignerMLXArgs.__dict__.items()
                if not k.startswith('_')
            }
            config = MLXAlignerConfig(**mlx_cfg_data)
            # 构造失败原样上抛：缺依赖/坏 dtype/坏 bits 都在启动预检期可见，不吞错
            return MLXForceAligner(config)
        elif backend == 'cuda':
            # 延迟导入：torch / qwen-asr 仅 CUDA 部署可用，只在选中此引擎时加载
            from .force_aligner_cuda.align_engine import CUDAForceAligner, CUDAAlignerConfig
            cuda_cfg_data = {
                k: v for k, v in ForceAlignerCUDAArgs.__dict__.items()
                if not k.startswith('_')
            }
            config = CUDAAlignerConfig(**cuda_cfg_data)
            # 构造失败原样上抛：缺依赖/坏配置都在启动预检期可见，不吞错
            return CUDAForceAligner(config)
        elif backend == 'interpolate':
            # 零推理开销的段内线性插值后端：不加载模型，也不引入任何推理依赖
            from .interpolate_aligner import InterpolateAligner
            return InterpolateAligner()
        else:
            raise ValueError(f"EngineFactory: 不支持的对齐器后端 '{backend}'（仅支持 gguf / mlx / cuda / interpolate）")
