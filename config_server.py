import math
import os
from pathlib import Path
from typing import Optional

# 版本信息
__version__ = '2.6'

# 项目根目录
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


# ---------------------------------------------------------------------------
# 部署环境覆盖 (Deployment Override)
# master 主线一份代码同时支持 Win/Linux/Mac 多平台、多部署实例：部署差异（引擎、
# 端口、GPU 开关）一律通过环境变量切换，无需改动源码，避免代码漂移。可用变量：
#   --- 部署标识（区分同机多实例）---
#   CW_MODEL_TYPE             ASR 引擎：qwen_asr(默认)/qwen_asr_mlx/qwen_asr_vllm/fun_asr_nano/sensevoice/paraformer/sensevoice_sherpa
#   CW_PORT                   WebSocket 监听端口：6016(默认)
#   CW_ADDR                   WebSocket 监听地址：0.0.0.0(默认)
#   CW_LOG_LEVEL              服务端日志级别：DEBUG(默认)/INFO/WARNING/ERROR/CRITICAL
#   CW_FORMAT_NUM             中文数字转阿拉伯数字：默认关闭；设为 1/true/yes/on 显式开启旧版正则 ITN
#   CW_NUM_WORKERS            识别子进程数：1(默认单进程)；>1 启用父进程 mic 优先调度池
#   CW_MAX_INFLIGHT_SEGMENTS  每任务已提交未出结果段数上限：未设置时随 Worker 数自适应
#                             max(4, min(num_workers*2, 32))，显式设置则按正整数覆盖
#   CW_MAX_TASKS              全局活动任务上限：8(默认)
#   CW_DRAIN_BATCH            Worker 每轮从队列取入任务上限：16(默认)
#   CW_UPLOAD_IDLE_SECONDS    上传空闲超时秒数：300(默认)
#   CW_SEGMENT_TIMEOUT        单段推理看门狗秒数：600(默认)
#   --- HTTP 文件任务（默认禁用，需成对提供）---
#   CW_HTTP_PORT              HTTP listener 端口：默认不设置（禁用）
#   CW_HTTP_DATA_DIR          HTTP 持久数据目录（稳定绝对路径）：默认不设置
#   --- GPU/后端加速 ---
#   CW_ONNX_PROVIDER          ONNX 后端：CPU(默认)/CUDA/DML/TRT   —— SenseVoice/FunASR/Qwen
#   CW_LLM_USE_GPU            GGUF LLM 是否用 GPU：0(默认)/1       —— FunASR/Qwen
#   CW_VULKAN_FORCE_FP32      Vulkan 强制 FP32：0(默认)/1          —— FunASR
#   CW_ALIGNER_ONNX_PROVIDER  对齐器 ONNX 后端：CPU(默认)/...      —— ForceAligner
#   CW_ALIGNER_LLM_USE_GPU    对齐器 GGUF 是否用 GPU：0(默认)/1       —— ForceAligner
#   --- Paraformer / 标点模型 ---
#   CW_PARAFORMER_MODEL       Paraformer 模型路径：默认 model.onnx，可直指 model.int8.onnx
#   CW_PARAFORMER_TOKENS      Paraformer 词表路径：默认模型目录下 tokens.txt
#   CW_PARAFORMER_THREADS     Paraformer ONNX 推理线程数：4(默认)，正整数
#   CW_PUNC_THREADS           CT-Transformer 标点模型 ONNX 线程数：4(默认)，正整数
#   --- SenseVoice-Sherpa 高速引擎（sherpa-onnx C++ 内核，自带标点/ITN/时间戳）---
#   CW_SENSEVOICE_SHERPA_MODEL     模型路径：默认 model_dir 下官方 2024-07-17 int8 版 model.int8.onnx
#   CW_SENSEVOICE_SHERPA_TOKENS    词表路径：默认该模型目录下 tokens.txt
#   CW_SENSEVOICE_SHERPA_THREADS   ONNX 推理线程数：4(默认)，正整数
#   CW_SENSEVOICE_SHERPA_LANGUAGE  识别语言：auto(默认)/zh/en/ja/ko/yue，其他值启动即报错
#   CW_SENSEVOICE_SHERPA_USE_ITN   是否启用逆文本正则化（口语数字→阿拉伯数字）：1(默认)/0
#   --- Qwen3-ASR MLX（Apple Silicon）GPU 批解码 ---
#   CW_MLX_BATCH_SIZE         单次 GPU 批解码段数上限：16(默认)，正整数；设为 1 即退回纯单段模式
#   CW_MLX_BATCH_WAIT_MS      长文件凑批最大微等毫秒数：50(默认)，非负整数；0 表示不等待，
#                             直接取当前已就绪段（mic / cmd / is_final 段始终零等待）
#   CW_MLX_QUANT_BITS         模型量化位数：0(默认，FP16 不量化)/4/8，其他值加载配置即报错
#   --- 对齐器后端选择（外挂 GGUF / 原生 MLX / CUDA 原生 PyTorch / 段内插值）---
#   CW_ALIGNER_BACKEND        对齐器后端：gguf(默认)/mlx/cuda/interpolate；mlx 为
#                             原生 MLX 版 Qwen3-ForcedAligner（仅 Apple Silicon）；
#                             cuda 为 CUDA 原生 PyTorch 版（NVIDIA GPU，固定 bs=1，
#                             实测 193× 实时且时间戳 0ms 偏差），两者均不依赖
#                             llama.cpp；interpolate 为零推理开销的段内线性插值
#                             （无模型无 GPU，仅段级时间定位，误差约 ±1~2s）
#   CW_MLX_ALIGNER_MODEL      MLX 对齐器模型：默认 Qwen/Qwen3-ForcedAligner-0.6B，
#                             可为 HF repo id（首次联网下载）或本地模型目录
#   CW_MLX_ALIGNER_DTYPE      MLX 对齐器权重 dtype：float16/bfloat16（大小写不敏感，
#                             非法值启动即报错），空=库默认
#   CW_MLX_ALIGNER_BITS       MLX 对齐器量化位数：4(默认，0.9GB 显存)/8/0（0=FP16 不量化）
#   --- Qwen3-ASR vLLM OpenAI HTTP 侧车（纯 HTTP 客户，不向本进程引入 PyTorch/vLLM）---
#   CW_VLLM_BASE_URL          侧车根地址：http://127.0.0.1:8018(默认)，须以 http:// 或 https:// 开头
#   CW_VLLM_MODEL             模型名：Qwen/Qwen3-ASR-1.7B(默认)
#   CW_VLLM_API_KEY           可选 Bearer token：空(默认)
#   CW_VLLM_ENDPOINT          接口：chat(默认)/transcriptions，其他值加载配置即报错
#   CW_VLLM_BATCH_SIZE        并发投递上限：16(默认)，正整数
#   CW_VLLM_BATCH_WAIT_MS     长文件凑批微等毫秒：50(默认)，非负整数；0 不等待
#   CW_VLLM_TIMEOUT_SEC       单请求超时秒：120(默认)，有限正数
#   CW_VLLM_MAX_TOKENS        chat 最大生成 token：512(默认)，正整数
#   CW_VLLM_TEMPERATURE       采样温度：0(默认)，有限非负数
#   --- Qwen3-ForcedAligner CUDA 原生 PyTorch 对齐器（NVIDIA GPU）---
#   CW_CUDA_ALIGNER_MODEL     CUDA 对齐器模型：默认 Qwen/Qwen3-ForcedAligner-0.6B，
#                             可为 HF repo id（首次联网下载）或本地模型目录
#   CW_CUDA_ALIGNER_DTYPE     CUDA 对齐器权重 dtype：bfloat16(默认)/float16（大小写
#                             不敏感，非法值启动即报错）
#   CW_CUDA_ALIGNER_DEVICE    CUDA 对齐器设备：cuda:0(默认)
# 示例（Linux GPU 部署）：export CW_ONNX_PROVIDER=CUDA CW_LLM_USE_GPU=1
# 示例（Mac MLX 部署到 6017）：export CW_MODEL_TYPE=qwen_asr_mlx CW_PORT=6017 CW_ALIGNER_LLM_USE_GPU=1
# 示例（vLLM 侧车）：export CW_MODEL_TYPE=qwen_asr_vllm CW_VLLM_BASE_URL=http://127.0.0.1:8018
# ---------------------------------------------------------------------------

def _env_str(key: str, default: str) -> str:
    """读取字符串型环境变量，未设置或为空时返回默认值。"""
    val = os.environ.get(key)
    return val if val else default


def _env_bool(key: str, default: bool = False) -> bool:
    """读取布尔型环境变量，接受 1/true/yes/on（不区分大小写）。"""
    val = os.environ.get(key)
    if val is None:
        return default
    return val.strip().lower() in ('1', 'true', 'yes', 'on')


def _env_positive_int(key: str, default: int) -> int:
    """读取正整数型环境变量，未设置或为空时返回默认值；非法值 fail-fast 上抛。"""
    val = _env_str(key, '')
    if not val:
        return default
    try:
        num = int(val)
    except ValueError as exc:
        raise ValueError(f"{key} 必须是正整数，当前值: {val}") from exc
    if num <= 0:
        raise ValueError(f"{key} 必须是正整数，当前值: {val}")
    return num


def _env_nonneg_int(key: str, default: int) -> int:
    """读取非负整数型环境变量，未设置或为空时返回默认值；非法值 fail-fast 上抛。

    与 _env_positive_int 的差别只在 0 是否合法：等待时长等「0 表示关闭」的
    开关量用它，误写成负数必须立刻报错而不是被悄悄当成关闭。
    """
    val = _env_str(key, '')
    if not val:
        return default
    try:
        num = int(val)
    except ValueError as exc:
        raise ValueError(f"{key} 必须是非负整数，当前值: {val}") from exc
    if num < 0:
        raise ValueError(f"{key} 必须是非负整数，当前值: {val}")
    return num


def _env_aligner_backend(key: str, default: str = 'gguf') -> str:
    """读取对齐器后端选择环境变量。

    允许值仅限 gguf/mlx/cuda/interpolate（大小写不敏感，规范化为小写）；未设置
    或仅空白时回落 default；其他值在加载配置时立刻抛 ValueError，避免服务启动
    到一半才发现后端拼写错误。
    """
    val = _env_str(key, '')
    if not val.strip():
        return default
    normalized = val.strip().lower()
    if normalized not in {'gguf', 'mlx', 'cuda', 'interpolate'}:
        raise ValueError(
            f"{key} 必须是 gguf、mlx、cuda 或 interpolate，当前值: {val}"
        )
    return normalized


def _env_cuda_aligner_dtype(key: str, default: str = 'bfloat16') -> str:
    """读取 CUDA 对齐器权重 dtype 环境变量。

    仅允许 bfloat16/float16（大小写不敏感，规范化为小写）；未设置或纯空白时
    返回 default；其他值（如 int32/bool_ 等非权重浮点 dtype）在加载配置时
    立刻抛 ValueError，避免拖到推理阶段才炸。
    """
    val = _env_str(key, '')
    if not val.strip():
        return default
    normalized = val.strip().lower()
    if normalized not in {'bfloat16', 'float16'}:
        raise ValueError(f"{key} 必须是 bfloat16 或 float16，当前值: {val}")
    return normalized


def _env_mlx_aligner_dtype(key: str, default: Optional[str] = None) -> Optional[str]:
    """读取 MLX 对齐器权重 dtype 环境变量。

    仅允许 float16/bfloat16（大小写不敏感，规范化为小写）；未设置或空串时
    返回 default（None=库默认）；其他值（如 int32/bool_ 等非权重浮点 dtype）
    在加载配置时立刻抛 ValueError，避免拖到推理阶段才炸。
    """
    val = _env_str(key, '')
    if not val.strip():
        return default
    normalized = val.strip().lower()
    if normalized not in {'float16', 'bfloat16'}:
        raise ValueError(f"{key} 必须是 float16 或 bfloat16，当前值: {val}")
    return normalized


def _env_mlx_bits(key: str, default: int) -> int:
    """读取 MLX 量化位数环境变量（ASR 的 CW_MLX_QUANT_BITS 与对齐器的
    CW_MLX_ALIGNER_BITS 共用这一份解析）。

    仅允许 0（FP16/不量化）/4（4-bit）/8（8-bit）；未设置或空字符串时回落
    default；其他值立刻抛 ValueError，避免模型加载后才发现量化配置非法。
    """
    val = _env_str(key, '')
    if not val.strip():
        return default
    normalized = val.strip()
    if normalized not in {'0', '4', '8'}:
        raise ValueError(f"{key} 必须是 0、4 或 8，当前值: {val}")
    return int(normalized)


def _env_sensevoice_sherpa_language(key: str, default: str = 'auto') -> str:
    """读取 SenseVoice-Sherpa 识别语言环境变量。

    允许值仅限 auto/zh/en/ja/ko/yue（大小写不敏感，规范化为小写）；
    未设置或仅空白时回落 default；其他值在加载配置时立刻抛 ValueError，
    避免等到推理阶段才发现配置错误。
    """
    val = _env_str(key, '')
    if not val.strip():
        return default
    normalized = val.strip().lower()
    if normalized not in {'auto', 'zh', 'en', 'ja', 'ko', 'yue'}:
        raise ValueError(f"{key} 必须是 auto/zh/en/ja/ko/yue 之一，当前值: {val}")
    return normalized


def _env_vllm_endpoint(key: str, default: str = 'chat') -> str:
    """读取 vLLM 侧车接口选择。

    仅允许 chat / transcriptions（去首尾空白并小写规范化）；未设置或纯空白
    返回 default；其他值在加载配置时立刻抛 ValueError。
    """
    val = os.environ.get(key)
    if val is None or not val.strip():
        return default
    normalized = val.strip().lower()
    if normalized not in {'chat', 'transcriptions'}:
        raise ValueError(f"{key} 必须是 chat 或 transcriptions，当前值: {val}")
    return normalized


def _env_positive_float(key: str, default: float) -> float:
    """读取有限正浮点数。未设置、空串或纯空白返回 default；非法值 fail-fast。"""
    raw = os.environ.get(key)
    if raw is None or not raw.strip():
        return default
    try:
        num = float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{key} 必须是有限正数，当前值: {raw}") from exc
    if not (math.isfinite(num) and num > 0):
        raise ValueError(f"{key} 必须是有限正数，当前值: {raw}")
    return num


def _env_nonneg_float(key: str, default: float) -> float:
    """读取有限非负浮点数。未设置、空串或纯空白返回 default；非法值 fail-fast。"""
    raw = os.environ.get(key)
    if raw is None or not raw.strip():
        return default
    try:
        num = float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{key} 必须是有限非负数，当前值: {raw}") from exc
    if not (math.isfinite(num) and num >= 0):
        raise ValueError(f"{key} 必须是有限非负数，当前值: {raw}")
    return num


def _env_float_in_range(key: str, default: float, *, minimum: float, maximum: float) -> float:
    """读取限定在 [minimum, maximum] 闭区间内的有限浮点数。

    未设置、空串或纯空白回落 default；非数值、NaN/inf 或超出闭区间一律立即
    抛 ValueError（fail-fast），绝不静默截断或回落默认值。
    """
    raw = os.environ.get(key)
    if raw is None or not raw.strip():
        return default
    try:
        num = float(raw.strip())
    except ValueError as exc:
        raise ValueError(
            f"{key} 必须是 [{minimum}, {maximum}] 内的有限数值，当前值: {raw}"
        ) from exc
    if not math.isfinite(num) or num < minimum or num > maximum:
        raise ValueError(
            f"{key} 必须是 [{minimum}, {maximum}] 内的有限数值，当前值: {raw}"
        )
    return num


# 服务端配置
class ServerConfig:
    addr = _env_str('CW_ADDR', '0.0.0.0')   # 监听地址，环境变量可覆盖
    port = _env_str('CW_PORT', '6016')       # 监听端口，环境变量可覆盖（同机多实例靠它区分）
    # 多 Worker 进程池：>1 时由 ProcessManager 装配父进程 TaskDispatcher；
    # 单 Worker 保持既有直连 state.queue_in 行为，零破坏
    num_workers = _env_positive_int('CW_NUM_WORKERS', 1)
    # 每任务在途段上限：未显式设置时随 Worker 数有界放大（1→4，零破坏），
    # 显式设置时必须是正整数，非法值 fail-fast
    max_inflight_segments = _env_positive_int(
        'CW_MAX_INFLIGHT_SEGMENTS', max(4, min(num_workers * 2, 32))
    )
    max_tasks = int(_env_str('CW_MAX_TASKS', '8'))
    drain_batch = int(_env_str('CW_DRAIN_BATCH', '16'))
    upload_idle_seconds = float(_env_str('CW_UPLOAD_IDLE_SECONDS', '300'))

    # 标点模型 ONNX 推理线程数（CW_PUNC_THREADS 可覆盖）
    punc_num_threads = _env_positive_int('CW_PUNC_THREADS', 4)

    # 语音模型选择：'qwen_asr', 'qwen_asr_mlx', 'qwen_asr_vllm', 'fun_asr_nano',
    #   'sensevoice', 'paraformer', 'sensevoice_sherpa'
    #   'qwen_asr_mlx' 为 Apple MLX 版 Qwen3-ASR，仅 Apple Silicon (arm64 macOS) 可用
    #   'qwen_asr_vllm' 把批解码投递到独立 vLLM OpenAI 兼容 HTTP 侧车，本进程不加载模型
    #   'sensevoice_sherpa' 为 sherpa-onnx C++ 内核高速版 SenseVoice，自带标点/ITN/时间戳
    #   部署时由 CW_MODEL_TYPE 覆盖，无需改源码
    model_type = _env_str('CW_MODEL_TYPE', 'qwen_asr')

    # 对齐器后端：'gguf'（默认，外挂 GGUF 对齐器）/ 'mlx'（原生 MLX 对齐器，
    # 仅 Apple Silicon）/ 'cuda'（CUDA 原生 PyTorch 对齐器，NVIDIA GPU）
    aligner_backend = _env_aligner_backend('CW_ALIGNER_BACKEND', 'gguf')

    format_num = _env_bool('CW_FORMAT_NUM', False)  # 输出时是否将中文数字转为阿拉伯数字
    format_spell = True     # 输出时是否调整中英之间的空格

    hotwords_path = Path(BASE_DIR) / 'hot-server.txt' # 全局热词配置文件路径

    # 日志配置
    log_level = 'DEBUG'        # 日志级别：'DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'
    aligner_idle_timeout = 10  # 对齐引擎空闲多少秒后自动释放显存 (0 表示不释放)

    # 分段切点吸附（避免固定时长盲切剁在连续语音中间，导致对齐器时间戳畸变）
    # 详见 core/server/connection/segmenter.py 模块说明
    seg_cut_snap = True         # 总开关；关闭则回到固定时长盲切
    seg_search_before = 5.0     # 名义切点向前搜索窗口（秒）
    seg_search_after = 5.0      # 名义切点向后搜索窗口（秒）
    seg_max_cut = 72.0          # file 任务弹性延长上限的全局默认值（秒）；段长=切点+overlap，须 ≤ 引擎 chunk_size(80)。
                                # 按引擎生效的实际上限见 core/server/segmenter.py::effective_max_cut
    # sensevoice_sherpa 的弹性延长上限（秒）：SenseVoice 长段识别成本超线性上涨，
    # 同样本 2231.3s 音频从 72 秒段压到 30 秒段，端到端由 86 倍升到 113 倍实时，
    # 正文字数不降（13338 → 13504），因此该引擎取 min(seg_max_cut, 本值)。
    seg_max_cut_sensevoice_sherpa = 30.0
    # qwen_asr_mlx 的弹性延长上限（秒），同样取 min(seg_max_cut, 本值)：Mac Studio M1 Max
    # 上 2231.3s 真实音频对照实测，段长由 60 秒压到 30 秒后 4-bit MLX 对齐器单组件
    # 由 23.41s 降到 19.90s；配合 Q8 量化与超批按长度排序，端到端 19.9 倍升到 55.4 倍实时。
    seg_max_cut_qwen_asr_mlx = 30.0
    seg_vad_threshold = 0.15    # VAD 人声概率低于该值视为静音帧（嘈杂多人声下 0.2~0.4 仍可能是弱语音，须收紧）
    seg_min_quiet = 0.4         # 可信断点要求的静音持续时长下限（秒），与 ffmpeg silencedetect 惯例一致

    # GPU 预加速配置（有识别任务时，提前调高显存频率，降低延迟，需管理员权限运行）
    gpu_boost_enabled = False                   # 总开关，默认关闭
    gpu_boost_cmd = 'nvidia-smi -lmc 9000'      # GPU 预加速命令，锁定显存频率到9000MHz（根据实际 GPU 调整）
    gpu_unboost_cmd = 'nvidia-smi -rmc'         # GPU 取消预加速命令，恢复显存到默认频率
    gpu_unboost_timeout = 1                     # 空闲多少秒后取消加速

    # 集成显卡兼容性补丁
    # os.environ["GGML_VK_DISABLE_COOPMAT"] = "1"   # AMD集显无法加载 GGUF 模型时尝试
    # os.environ["GGML_VK_DISABLE_F16"] = "1"       # 集成显卡解码有误，强制熔断时尝试




class HttpConfigError(Exception):
    """显式启用 HTTP 但配置不满足契约：必须 fail fast，不得自动选端口或退回 disabled。"""


def resolve_http_settings() -> 'tuple[str, int, Path] | None':
    """解析 HTTP listener 的 (addr, port, data_dir)；默认禁用。

    CW_HTTP_PORT 与 CW_HTTP_DATA_DIR 必须成对出现；HTTP 端口不得与 WS 相同；
    数据目录必须是稳定绝对路径；监听地址沿用当前 ASR 监听地址。
    """
    raw_port = _env_str('CW_HTTP_PORT', '')
    raw_dir = _env_str('CW_HTTP_DATA_DIR', '')
    if not raw_port and not raw_dir:
        return None  # 默认禁用：旧 WS 部署完全不受影响
    if not raw_port or not raw_dir:
        raise HttpConfigError('CW_HTTP_PORT 与 CW_HTTP_DATA_DIR 必须同时提供')
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise HttpConfigError(f'CW_HTTP_PORT 不是有效端口：{raw_port}') from exc
    if not 1 <= port <= 65535:
        raise HttpConfigError(f'CW_HTTP_PORT 超出合法范围：{port}')
    if port == int(ServerConfig.port):
        raise HttpConfigError('CW_HTTP_PORT 不得与 WebSocket 端口相同')
    data_dir = Path(raw_dir)
    if not data_dir.is_absolute():
        raise HttpConfigError('CW_HTTP_DATA_DIR 必须是稳定绝对路径')
    return ServerConfig.addr, port, data_dir


class ModelDownloadLinks:
    """模型下载链接配置"""
    # 统一导向 GitHub Release 模型页面
    models_page = "https://github.com/HaujetZhao/CapsWriter-Offline/releases/tag/models"


class ModelPaths:
    """模型文件路径配置"""

    # 基础目录（锚定到 config_server.py 所在目录，避免子进程 cwd 漂移导致 ONNX 找不到）
    model_dir = Path(BASE_DIR) / 'models'

    # Paraformer 模型路径
    paraformer_dir = model_dir / 'Paraformer' / "speech_paraformer-large-vad-punc_asr_nat-zh-cn-16k-common-vocab8404-onnx"
    paraformer_model = paraformer_dir / 'model.onnx'
    paraformer_tokens = paraformer_dir / 'tokens.txt'

    # 标点模型路径
    punc_model_dir = model_dir / 'Punct-CT-Transformer' / 'sherpa-onnx-punct-ct-transformer-zh-en-vocab272727-2024-04-12' / 'model.onnx'

    # SenseVoice 模型路径，自带标点
    sensevoice_dir = model_dir / 'SenseVoice-Small' / 'Sensevoice-Small-ONNX'
    sensevoice_encoder = sensevoice_dir / 'SenseVoice-Encoder.fp16.onnx'
    sensevoice_decoder = sensevoice_dir / 'SenseVoice-CTC.fp16.onnx'
    sensevoice_tokenizer = sensevoice_dir / 'tokenizer.bpe.model'

    # SenseVoice-Sherpa 高速引擎模型路径（官方原版 2024-07-17 int8，自带标点）
    # 注意：切勿使用 2025-09-09 无标点粤语微调版，目录名锁定官方原版以防误用
    sensevoice_sherpa_dir = model_dir / 'SenseVoice-Sherpa' / 'sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17'
    sensevoice_sherpa_model = sensevoice_sherpa_dir / 'model.int8.onnx'
    sensevoice_sherpa_tokens = sensevoice_sherpa_dir / 'tokens.txt'


    # Fun-ASR-Nano 模型路径，自带标点
    fun_asr_nano_gguf_dir = model_dir / 'Fun-ASR-Nano' / 'Fun-ASR-Nano-GGUF'
    fun_asr_nano_gguf_encoder_adaptor = fun_asr_nano_gguf_dir / 'Fun-ASR-Nano-Encoder-Adaptor.fp16.onnx'
    fun_asr_nano_gguf_ctc = fun_asr_nano_gguf_dir / 'Fun-ASR-Nano-CTC.fp16.onnx'
    fun_asr_nano_gguf_llm_decode = fun_asr_nano_gguf_dir / 'Fun-ASR-Nano-Decoder.q5_k.gguf'
    fun_asr_nano_gguf_token = fun_asr_nano_gguf_dir / 'tokens.txt'
    fun_asr_nano_gguf_hotwords = Path(BASE_DIR) / 'hot-server.txt'

    # Qwen3-ASR 模型路径，自带标点
    qwen3_asr_gguf_dir = model_dir / 'Qwen3-ASR' / 'Qwen3-ASR-1.7B'
    qwen3_asr_gguf_encoder_frontend = qwen3_asr_gguf_dir / 'qwen3_asr_encoder_frontend.onnx'
    qwen3_asr_gguf_encoder_backend = qwen3_asr_gguf_dir / 'qwen3_asr_encoder_backend.onnx'
    qwen3_asr_gguf_llm_decode = qwen3_asr_gguf_dir / 'qwen3_asr_llm.gguf'

    # silero-VAD 模型路径（分段切点吸附用，~2.3MB，缺失时自动降级 RMS 能量检测）
    silero_vad_model = model_dir / 'silero-vad' / 'silero_vad.onnx'

    # Force-Aligner 模型路径
    force_aligner_gguf_dir = model_dir / 'Qwen3-ForcedAligner' / 'Qwen3-ForcedAligner-0.6B'
    force_aligner_gguf_encoder_frontend = force_aligner_gguf_dir / 'qwen3_aligner_encoder_frontend.int4.onnx'
    force_aligner_gguf_encoder_backend = force_aligner_gguf_dir / 'qwen3_aligner_encoder_backend.int4.onnx'
    force_aligner_gguf_llm_decode = force_aligner_gguf_dir / 'qwen3_aligner_llm.q5_k.gguf'



class ParaformerArgs:
    """Paraformer 模型参数配置

    公开类属性集合与 ParaformerConfig dataclass 字段严格对应（EngineFactory
    会原样展开 __dict__）。模型/词表/线程数可用环境变量覆盖：部署 int8
    量化模型时把 CW_PARAFORMER_MODEL 直指 model.int8.onnx 即可，
    check_model 与加载器读取同一来源，不会出现「检查通过、加载才失败」。
    """

    paraformer = _env_str('CW_PARAFORMER_MODEL', ModelPaths.paraformer_model.as_posix())
    tokens = _env_str('CW_PARAFORMER_TOKENS', ModelPaths.paraformer_tokens.as_posix())
    num_threads = _env_positive_int('CW_PARAFORMER_THREADS', 4)
    sample_rate = 16000
    feature_dim = 80
    decoding_method = 'greedy_search'
    provider = 'cpu'            # Paraformer 不支持 GPU 加速，固定 CPU（不随 CW_ONNX_PROVIDER 变化）
    debug = False


class SenseVoiceArgs:
    """SenseVoice 模型参数配置"""

    encoder_path = ModelPaths.sensevoice_encoder.as_posix()
    decoder_path = ModelPaths.sensevoice_decoder.as_posix()
    tokenizer_path = ModelPaths.sensevoice_tokenizer.as_posix()
    itn = True                  # 原生输出阿拉伯数字
    onnx_provider = _env_str('CW_ONNX_PROVIDER', 'CPU')  # ONNX 推理后端 (CPU/CUDA/DML)，环境变量可覆盖
    top_k = 8                   # 热词检索的 CTC 空间大小
    dml_pad_to = 30             # 开启 DirectML 加速时，短音频统一填充到指定长度，有加速效果


class SenseVoiceSherpaArgs:
    """SenseVoice-Sherpa 高速引擎参数配置

    公开类属性集合与 SenseVoiceSherpaConfig dataclass 字段严格对应
    （EngineFactory 会原样展开 __dict__）。语言固定在构造期绑定，
    provider 固定 'cpu'（已实测 CoreML 慢 7~10 倍，不随 CW_ONNX_PROVIDER 改变）。
    """

    model = _env_str('CW_SENSEVOICE_SHERPA_MODEL', ModelPaths.sensevoice_sherpa_model.as_posix())
    tokens = _env_str('CW_SENSEVOICE_SHERPA_TOKENS', ModelPaths.sensevoice_sherpa_tokens.as_posix())
    num_threads = _env_positive_int('CW_SENSEVOICE_SHERPA_THREADS', 4)
    sample_rate = 16000
    feature_dim = 80
    decoding_method = 'greedy_search'
    provider = 'cpu'            # 已实测 CoreML 慢 7~10 倍，固定 CPU
    language = _env_sensevoice_sherpa_language('CW_SENSEVOICE_SHERPA_LANGUAGE', 'auto')
    use_itn = _env_bool('CW_SENSEVOICE_SHERPA_USE_ITN', True)
    debug = False


class FunASRNanoGGUFArgs:
    """Fun-ASR-Nano-GGUF 模型参数配置"""

    # 模型路径
    encoder_onnx_path = ModelPaths.fun_asr_nano_gguf_encoder_adaptor.as_posix()
    ctc_onnx_path = ModelPaths.fun_asr_nano_gguf_ctc.as_posix()
    decoder_gguf_path = ModelPaths.fun_asr_nano_gguf_llm_decode.as_posix()
    tokens_path = ModelPaths.fun_asr_nano_gguf_token.as_posix()

    # 显卡加速（默认 CPU，部署时由环境变量覆盖）
    onnx_provider = _env_str('CW_ONNX_PROVIDER', 'CPU')   # ONNX 推理后端 (CPU/CUDA/DML)
    llm_use_gpu = _env_bool('CW_LLM_USE_GPU', False)      # 是否启用 GPU 加速 GGUF 模型
    vulkan_force_fp32 = _env_bool('CW_VULKAN_FORCE_FP32', False)  # 强制 FP32（Intel 集显精度溢出时设 1）
    
    # 模型细节
    enable_ctc = True           # 是否启用 CTC 热词检索
    n_predict = 512             # LLM 最大生成 token 数
    n_threads = None            # 线程数，None 表示自动
    similar_threshold = 0.6     # 热词相似度阈值，超过阈值的热词会被传入 llm decoder 的上下文
    max_hotwords = 20           # 传入上下文的热词数量上限
    dml_pad_to = 30             # 开启 DirectML 加速时，短音频统一填充到指定长度，有加速效果
    verbose = False

class Qwen3ASRGGUFArgs:
    """Qwen3-ASR-GGUF 模型参数配置"""

    # 模型路径
    model_dir = ModelPaths.qwen3_asr_gguf_dir.as_posix()
    encoder_frontend_fn = ModelPaths.qwen3_asr_gguf_encoder_frontend.name
    encoder_backend_fn = ModelPaths.qwen3_asr_gguf_encoder_backend.name
    llm_fn = ModelPaths.qwen3_asr_gguf_llm_decode.name

    # 显卡加速（默认 CPU，部署时由环境变量覆盖）
    onnx_provider = _env_str('CW_ONNX_PROVIDER', 'CPU')  # ONNX 推理后端 (CPU/CUDA/DML)
    llm_use_gpu = _env_bool('CW_LLM_USE_GPU', False)     # 是否启用 GPU 加速 GGUF 模型

    # 模型细节
    n_ctx = 2048                # 上下文窗口大小
    chunk_size = 80.0           # 分段长度（秒）
    memory_num = 1              # 记忆段数
    dml_pad_to = 30             # 开启 DirectML 加速时，短音频统一填充到指定长度，有加速效果
    verbose = False


class QwenASRMLXArgs:
    """Qwen3-ASR MLX (Apple Silicon) 模型参数配置。

    公开类属性会被 EngineFactory 原样展开成 MLXEngineConfig(**...) 的 kwargs，
    字段名必须与 MLXEngineConfig 的 dataclass 字段严格对应。
    """
    # 模型来源：HF repo id（首次运行联网下载）或本地模型目录绝对路径
    # 默认 1.7B 与 GGUF 部署对齐（嘈杂/多人声素材文本质量明显优于 0.6B）；
    # 内存紧张的机器可用 CW_MLX_MODEL=Qwen/Qwen3-ASR-0.6B 降回
    model = _env_str('CW_MLX_MODEL', 'Qwen/Qwen3-ASR-1.7B')
    dtype = _env_str('CW_MLX_DTYPE', '') or None   # 'float16' / 'bfloat16' / 空=库默认
    chunk_size = 80.0                              # 单段最大音频时长（秒），超出截断
    # GPU 批解码：单次批解码的段数上限。1 即退回纯单段模式（逐段 Session.transcribe）
    batch_size = _env_positive_int('CW_MLX_BATCH_SIZE', 16)
    # 长文件首批凑批的最大微等毫秒数；0 表示不等待，直接取当前已就绪段。
    # mic / cmd / is_final 段永不等待，实时麦克风不饿死
    batch_wait_ms = _env_nonneg_int('CW_MLX_BATCH_WAIT_MS', 50)
    # 权重量化位数：0 = FP16 不量化（默认，零回归）；4 / 8 = 模型加载后用
    # mlx_qwen3_asr.convert.quantize_model(group_size=64) 原地量化，省显存、提速度，
    # 实测对比见 docs/reference/models.md
    quant_bits = _env_mlx_bits('CW_MLX_QUANT_BITS', 0)
    verbose = False


class QwenASRVLLMArgs:
    """Qwen3-ASR vLLM OpenAI HTTP 侧车参数。

    公开类属性会被 EngineFactory 原样展开成 VLLMEngineConfig(**...)，
    字段名必须与 VLLMEngineConfig 的 dataclass 字段严格一一对应。
    非法环境变量在加载本模块时立刻抛 ValueError，不推迟到推理。
    """

    base_url = _env_str('CW_VLLM_BASE_URL', 'http://127.0.0.1:8018')
    model = _env_str('CW_VLLM_MODEL', 'Qwen/Qwen3-ASR-1.7B')
    api_key = _env_str('CW_VLLM_API_KEY', '')
    endpoint = _env_vllm_endpoint('CW_VLLM_ENDPOINT', 'chat')
    chunk_size = 80.0
    batch_size = _env_positive_int('CW_VLLM_BATCH_SIZE', 16)
    batch_wait_ms = _env_nonneg_int('CW_VLLM_BATCH_WAIT_MS', 50)
    timeout_sec = _env_positive_float('CW_VLLM_TIMEOUT_SEC', 120.0)
    max_tokens = _env_positive_int('CW_VLLM_MAX_TOKENS', 512)
    temperature = _env_nonneg_float('CW_VLLM_TEMPERATURE', 0.0)
    # 贪心解码重复幻觉抑制：vLLM 在 temperature=0 且无重复惩罚时，真实长音频
    # 上有段会陷入 512-token 重复循环（实测 RTX 3060，45/186 段）；标准 OpenAI
    # 参数 frequency_penalty=0.1 可把循环段压回正常耗时并完整找回被吞语音。
    # 设 0 完全禁用（请求体省略该键，兼容严格代理）。
    frequency_penalty = _env_float_in_range(
        'CW_VLLM_FREQUENCY_PENALTY', 0.1, minimum=0.0, maximum=2.0,
    )


class ForceAlignerMLXArgs:
    """原生 MLX Force-Aligner（Apple Silicon）参数配置。

    公开类属性会被 EngineFactory 原样展开成 MLXAlignerConfig(**...) 的 kwargs，
    字段名必须与 MLXAlignerConfig 的 dataclass 字段严格对应。默认 4-bit 量化：
    峰值显存约 0.9GB 且实测对齐时间戳（start_time）与 FP16 一致（1 小时素材
    对齐 37.7s，快外挂 GGUF 3.9 倍）；设 CW_MLX_ALIGNER_BITS=0 回到 FP16。
    """

    # 模型来源：HF repo id（首次运行联网下载）或本地模型目录绝对路径
    model = _env_str('CW_MLX_ALIGNER_MODEL', 'Qwen/Qwen3-ForcedAligner-0.6B')
    dtype = _env_mlx_aligner_dtype('CW_MLX_ALIGNER_DTYPE')   # 'float16' / 'bfloat16' / None=库默认
    bits = _env_mlx_bits('CW_MLX_ALIGNER_BITS', 4)


class ForceAlignerCUDAArgs:
    """CUDA 原生 Force-Aligner（NVIDIA GPU）参数配置。

    公开类属性会被 EngineFactory 原样展开成 CUDAAlignerConfig(**...) 的 kwargs，
    字段名必须与 CUDAAlignerConfig 的 dataclass 字段严格对应。推理适配器固定
    按单段 bs=1 调用官方 qwen-asr 包（实测 bs>=4 变长批处理有 2.2s~4.4s 时间戳
    漂移；bs=1 已达 193× 实时且时间戳 0ms 偏差，不对外暴露批大小开关）。
    """

    # 模型来源：HF repo id（首次运行联网下载）或本地模型目录绝对路径
    model = _env_str('CW_CUDA_ALIGNER_MODEL', 'Qwen/Qwen3-ForcedAligner-0.6B')
    dtype = _env_cuda_aligner_dtype('CW_CUDA_ALIGNER_DTYPE', 'bfloat16')
    device = _env_str('CW_CUDA_ALIGNER_DEVICE', 'cuda:0')


class ForceAlignerGGUFArgs:
    """Force-Aligner-GGUF 模型参数配置"""

    # 模型路径
    model_dir = ModelPaths.force_aligner_gguf_dir.as_posix()
    encoder_frontend_fn = ModelPaths.force_aligner_gguf_encoder_frontend.name
    encoder_backend_fn = ModelPaths.force_aligner_gguf_encoder_backend.name
    llm_fn = ModelPaths.force_aligner_gguf_llm_decode.name

    # 显卡加速（对齐器独立开关，默认 CPU；对齐器调用稀疏，GPU 收益有限）
    onnx_provider = _env_str('CW_ALIGNER_ONNX_PROVIDER', 'CPU')  # ONNX 推理后端 (CPU/CUDA/DML)
    llm_use_gpu = _env_bool('CW_ALIGNER_LLM_USE_GPU', False)     # 是否启用 GPU 加速 GGUF 模型

    # 对齐细节
    n_ctx = 4096                # 上下文窗口大小
    dml_pad_to = 30             # 开启 DirectML 加速时，短音频统一填充到指定长度，有加速效果
