# coding: utf-8
"""
服务端数据类模块

定义服务端使用的数据类，包括任务（Task）和结果（Result）。
使用 dataclass 提供类型安全和清晰的数据结构。
"""

from dataclasses import dataclass, field
from typing import List, Optional


@dataclass
class Task:
    """
    语音识别任务

    封装发送到识别进程的任务数据，包含音频数据和元信息。

    Attributes:
        type: 任务类型 ('mic' 麦克风, 'file' 文件, 'cmd' 命令)
        data: 原始音频数据 (float32, 16kHz, mono)
        offset: 当前片段在整段音频中的时间偏移（秒）
        overlap: 片段重叠时间（秒），用于去重
        task_id: 任务唯一标识
        socket_id: WebSocket 连接标识
        owner_kind: 任务归属类型（'ws' 或 'http'）
        is_final: 是否为音频流的最后一个片段
        time_start: 录音/音频开始时间戳
        time_submit: 任务提交时间戳
        samplerate: 采样率，默认 16000 Hz
        seq_no: 任务内单调递增段序号（0 起），父进程 ReorderMerger 按它有序重排
    """
    type: str
    data: bytes
    offset: float
    overlap: float
    task_id: str
    socket_id: str
    is_final: bool
    time_start: float
    time_submit: float
    context: str = ''
    language: str = 'auto'
    samplerate: int = 16000
    command: str = ''           # 特殊命令，如 'gpu_boost' / 'gpu_unboost'
    owner_kind: str = 'ws'
    seq_no: int = 0


@dataclass
class Result:
    """
    语音识别结果
    
    封装识别进程返回的结果数据。
    
    Attributes:
        task_id: 任务唯一标识
        socket_id: WebSocket 连接标识
        owner_kind: 任务归属类型（'ws' 或 'http'）
        source: 音频来源 ('mic' 或 'file')
        duration: 已处理的音频总时长（秒）
        time_start: 录音/音频开始时间戳
        time_submit: 片段提交时间戳
        time_complete: 识别完成时间戳
        
        text: 主要输出 - 简单文本拼接（不依赖时间戳，用于语音输入）
        text_accu: 精确输出 - 时间戳去重拼接（用于字幕生成）
        tokens: 字级 token 列表（与 timestamps 对应）
        timestamps: 字级时间戳列表（秒）
        
        is_final: 是否已完成所有片段识别
        seq_no: 该结果对应的段序号；非负整数时父进程按它精确确认在途段
    """
    task_id: str
    socket_id: str
    type: str

    duration: float = 0.0
    time_start: float = 0.0
    time_submit: float = 0.0
    time_complete: float = 0.0
    
    # 主要输出（简单文本拼接）
    text: str = ''
    
    # 精确输出（时间戳拼接）
    text_accu: str = ''
    tokens: List[str] = field(default_factory=list)
    timestamps: List[float] = field(default_factory=list)
    
    is_final: bool = False
    error_code: str = ''
    error_message: str = ''
    owner_kind: str = 'ws'
    seq_no: Optional[int] = None


@dataclass
class SegmentResult:
    """
    单段增量识别结果

    Worker 侧无状态推理的回传载荷：只携带本段自身的 tokens/timestamps 与
    原始文本，不再在子进程累计整篇内容；跨段有序合并与最终格式化由父进程
    ReorderMerger 完成。

    Attributes:
        task_id / socket_id / type / owner_kind: 与 Task 对应的归属字段
        seq_no: 任务内单调递增段序号（与 Task.seq_no 对应）
        offset / overlap: 本段偏移与（扣除实际采样数后的）有效重叠秒数
        duration_delta: 本段对总时长的增量贡献（秒）
        time_start / time_submit / time_complete: 本段时序字段
        raw_text: 引擎本段原始输出文本（未拼接、未格式化）
        tokens / timestamps: 本段自身 token 与时间戳（独立拷贝）
        is_final: 仅在输入流末段置 True（父进程据此确定 final_seq）
        skipped_empty: 本段空/过短被跳过推理
        error_code / error_message: 本段推理失败时的错误信息
        infer_s: 本段纯推理耗时（秒，time.monotonic 口径）；
            空段与未计时的失败段为 None，绝不用墙钟差值冒充
    """
    task_id: str
    socket_id: str
    type: str
    seq_no: int = 0
    offset: float = 0.0
    overlap: float = 0.0
    duration_delta: float = 0.0
    time_start: float = 0.0
    time_submit: float = 0.0
    time_complete: float = 0.0
    raw_text: str = ''
    tokens: List[str] = field(default_factory=list)
    timestamps: List[float] = field(default_factory=list)
    is_final: bool = False
    skipped_empty: bool = False
    error_code: str = ''
    error_message: str = ''
    owner_kind: str = 'ws'
    infer_s: Optional[float] = None

@dataclass
class RecognitionSession:
    """
    识别会话
    
    封装单个 task_id 的所有中间识别状态。
    """
    task_id: str
    result: Result
    # 未来可在此扩展会话级状态，如 N-best 假设、中间特征缓存等
