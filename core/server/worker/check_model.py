# coding: utf-8
"""
模型检查模块

检查配置的语音模型文件是否存在，如果不存在则提供下载链接。
"""

import sys
from pathlib import Path

from config_server import ServerConfig as Config
from config_server import ModelPaths, ModelDownloadLinks
from core.server.state import console
from . import logger



def check_model() -> None:
    """
    根据配置的模型类型检查所需的模型文件是否存在
    
    如果模型文件不存在，显示错误信息和下载链接后退出程序。
    
    Raises:
        SystemExit: 当模型类型不支持或模型文件缺失时退出
    """
    model_type = Config.model_type.lower()
    logger.debug(f"检查模型文件, 类型: {model_type}")

    # 根据模型类型确定需要检查的文件
    if model_type == 'fun_asr_nano':
        model_dir = ModelPaths.fun_asr_nano_gguf_dir
        required_files = [
            ModelPaths.fun_asr_nano_gguf_encoder_adaptor,
            ModelPaths.fun_asr_nano_gguf_ctc,
            ModelPaths.fun_asr_nano_gguf_llm_decode,
            ModelPaths.fun_asr_nano_gguf_token,
        ]
    elif model_type == 'sensevoice':
        model_dir = ModelPaths.sensevoice_dir
        required_files = [
            ModelPaths.sensevoice_encoder,
            ModelPaths.sensevoice_decoder,
            ModelPaths.sensevoice_tokenizer,
        ]
    elif model_type == 'paraformer':
        # 路径以 ParaformerArgs 为准（CW_PARAFORMER_MODEL/TOKENS 可覆盖），
        # 与加载器检查同一真实路径；错放上级目录提示也基于实际模型父目录。
        from config_server import ParaformerArgs
        model_dir = Path(ParaformerArgs.paraformer).parent
        required_files = [
            Path(ParaformerArgs.paraformer),
            Path(ParaformerArgs.tokens),
        ]
    elif model_type == 'sensevoice_sherpa':
        # 路径以 SenseVoiceSherpaArgs 为准（CW_SENSEVOICE_SHERPA_MODEL/TOKENS 可覆盖），
        # 与加载器检查同一真实路径。
        from config_server import SenseVoiceSherpaArgs
        model_dir = Path(SenseVoiceSherpaArgs.model).parent
        required_files = [
            Path(SenseVoiceSherpaArgs.model),
            Path(SenseVoiceSherpaArgs.tokens),
        ]
    elif model_type == 'qwen_asr':
        model_dir = ModelPaths.qwen3_asr_gguf_dir
        required_files = [
            ModelPaths.qwen3_asr_gguf_encoder_frontend,
            ModelPaths.qwen3_asr_gguf_encoder_backend,
            ModelPaths.qwen3_asr_gguf_llm_decode,
        ]
    elif model_type == 'qwen_asr_mlx':
        # MLX 版模型来源是 HF repo id（库自动下载）或本地目录，
        # 文件校验语义与其它引擎的本地多文件不同，单独处理并提前返回。
        from config_server import QwenASRMLXArgs
        model_ref = QwenASRMLXArgs.model
        if Path(model_ref).expanduser().exists():
            logger.info(f"模型文件检查通过 (qwen_asr_mlx, 本地目录: {model_ref})")
            console.print(f'[green4]模型文件检查通过 (qwen_asr_mlx, 本地目录: {model_ref})', end='\n\n')
        else:
            # repo id 旁路：不做本地文件校验，权重由 mlx-qwen3-asr 首次运行联网下载
            logger.info(f"qwen_asr_mlx 使用 HF repo id: {model_ref}，首次运行将联网下载权重")
            console.print(
                f'[green4]qwen_asr_mlx 使用 HF repo id [cyan]{model_ref}[/cyan]，首次运行需联网下载权重',
                end='\n\n')
        return
    elif model_type == 'qwen_asr_vllm':
        # 纯 HTTP 侧车：不校验本地权重。端点形状非法时立刻退出；
        # 侧车是否真的在听，由引擎启动期 /health 预检负责。
        from config_server import QwenASRVLLMArgs
        base_url = str(QwenASRVLLMArgs.base_url).strip()
        lowered = base_url.lower()
        if not (lowered.startswith('http://') or lowered.startswith('https://')):
            error_msg = (
                "qwen_asr_vllm 的 CW_VLLM_BASE_URL 必须是 http:// 或 https:// 开头，"
                f"当前值: {QwenASRVLLMArgs.base_url!r}"
            )
            logger.error(error_msg)
            console.print(f'[bold red]{error_msg}[/bold red]')
            sys.exit(1)
        logger.info(f"qwen_asr_vllm 使用 vLLM 侧车: {base_url}")
        console.print(
            f'[green4]qwen_asr_vllm 使用 vLLM 侧车 [cyan]{base_url}[/cyan]',
            end='\n\n',
        )
        return
    else:
        error_msg = f"不支持的模型类型: {Config.model_type}"
        logger.error(error_msg)
        console.print(f'''
    [bold red]不支持的模型类型：{Config.model_type}[/bold red]

    请在 config_server.py 中将 ServerConfig.model_type（或环境变量 CW_MODEL_TYPE）设置为：
    - 'fun_asr_nano'
    - 'sensevoice'
    - 'paraformer'
    - 'sensevoice_sherpa'
    - 'qwen_asr'
    - 'qwen_asr_mlx'  (仅 Apple Silicon)
    - 'qwen_asr_vllm'  (vLLM OpenAI HTTP 侧车)

        ''', style='bright_red')
        sys.exit(1)

    # 检查所有必需的文件
    missing_files = []
    for file_path in required_files:
        if not file_path.exists():
            missing_files.append(file_path)
            logger.warning(f"模型文件缺失: [bold yellow]{file_path}[/bold yellow]")

    # 如果有缺失的文件，显示错误信息并提供下载链接
    if missing_files:
        logger.error(f"模型文件检查失败，共 {len(missing_files)} 个文件缺失")
        error_msg = f'\n[bold red]未能找到模型文件[/bold red]\n\n'
        error_msg += f'当前配置的模型类型：[bold yellow]{model_type}[/bold yellow]\n\n'
        for file_path in missing_files:
            error_msg += f'未找到：[bold yellow]{file_path.name}[/bold yellow]\n'

        # 检查是否有文件被错放到上级目录
        for parent in model_dir.parents:
            if any((parent / fp.name).exists() for fp in missing_files):
                error_msg += f'\n模型文件似乎错放到了上级目录，请确保放到：[bold yellow]{model_dir}[/bold yellow]\n'
                break

        # 提供统一下载页面链接
        error_msg += f'\n模型发布页面：\n'
        error_msg += f'[cyan]{ModelDownloadLinks.models_page}[/cyan]\n\n'

        error_msg += f'请根据发布页说明，将模型解压到 [cyan]{ModelPaths.model_dir}[/cyan] 下的正确目录\n'
        error_msg += '\n'
        
        logger.error(error_msg)
        sys.exit(1)

    # 所有必需文件检查通过
    logger.info(f"模型文件检查通过 ({model_type})")
    console.print(f'[green4]模型文件检查通过 ({model_type})', end='\n\n')
