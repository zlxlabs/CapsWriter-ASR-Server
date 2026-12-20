# coding: utf-8

import os
import sys
import time
import faulthandler
import logging
import signal
from pathlib import Path
from logging.handlers import RotatingFileHandler
from rich.logging import RichHandler


# faulthandler 崩溃转储目标文件的模块级引用：faulthandler 虽在内部持有目标对象，
# 但不同解释器实现行为有差异，这里再持一份引用确保文件对象不被回收、fd 不被关闭，
# 否则崩溃转储会静默写空。
_faulthandler_file = None
# 幂等闸：进程内只初始化一次，重复调用返回首次结果（不重复打开文件、不重复注册）
_faulthandler_done = False
_faulthandler_result = True


def _open_fault_target(role: str, log_dir: str | None):
    """按优先级解析 faulthandler 崩溃转储目标流。

    优先级：CW_FAULT_LOG 环境变量 > 原始 sys.__stderr__（而非被 Rich / pytest
    capsys 替换后的 sys.stderr）> logs/{role}_fault.log 独立追加文件。

    Returns:
        (target, ok, reason)：ok=False 表示显式指定的目标打不开，需 fail-open 降级。
    """
    env_path = (os.environ.get('CW_FAULT_LOG') or '').strip()
    if env_path:
        try:
            return open(env_path, 'a', encoding='utf-8'), True, None
        except OSError as exc:
            # 显式指定的崩溃日志打不开：按 fail-open 降级上报，不静默换目标——
            # 运维盯着 CW_FAULT_LOG 等崩溃栈，静默换目标等于让他们等一个不会出现的文件
            return None, False, f'CW_FAULT_LOG={env_path} 打开失败: {exc}'

    # 检查原始 stderr 是否具备有效 fileno()：Windows pythonw / 计划任务下
    # sys.__stderr__ 可能为 None，Rich / capsys 包装对象无有效 fileno()
    raw_stderr = sys.__stderr__
    if raw_stderr is not None:
        try:
            if raw_stderr.fileno() >= 0:
                return raw_stderr, True, None
        except (AttributeError, ValueError, OSError):
            pass

    base_dir = log_dir or os.path.join(str(Path(__file__).resolve().parents[1]), 'logs')
    os.makedirs(base_dir, exist_ok=True)
    target = open(os.path.join(base_dir, f'{role}_fault.log'), 'a', encoding='utf-8')
    # 写一行启动头便于归因（哪个角色、哪个进程、何时开始写崩溃栈）；faulthandler
    # 直接写 fd 绕过缓冲，头部必须 flush 才能保证先于崩溃栈落盘
    target.write(f'[faulthandler] role={role} pid={os.getpid()} time={time.strftime("%Y-%m-%d %H:%M:%S")}\n')
    target.flush()
    return target, True, None


def enable_faulthandler(role: str, log_dir: str | None = None) -> bool:
    """在进程启动早期启用 faulthandler（幂等，可安全多处调用）。

    原生层（llama.cpp / onnxruntime / mlx / sherpa_onnx / torch）触发 SIGBUS /
    SIGSEGV 时，把全线程 Python 调用栈写入目标流；POSIX 上另注册 SIGUSR1
    作为运行期手动导出全线程堆栈的通道（chain=False：不执行默认终止）。

    目标流优先级见 _open_fault_target。spawn 模式下子进程不继承父进程的
    faulthandler 状态，主进程 / Worker / Proxy 三类入口都必须各自调用。

    fail-open：目标打不开或启用失败只记一条含 faulthandler-init-degraded 的
    降级 warning（可 grep），返回 False，不阻断服务启动。

    Args:
        role: 进程角色名，用于降级文件命名 logs/{role}_fault.log 与启动头
        log_dir: 降级文件目录，默认仓库根 logs/

    Returns:
        True 表示已启用；False 表示 fail-open 降级；重复调用返回首次结果
    """
    global _faulthandler_file, _faulthandler_done, _faulthandler_result
    if _faulthandler_done:
        return _faulthandler_result
    _faulthandler_done = True
    try:
        target, ok, reason = _open_fault_target(role, log_dir)
        if not ok:
            logging.getLogger(__name__).warning('faulthandler-init-degraded: role=%s %s', role, reason)
            _faulthandler_result = False
            return False
        faulthandler.enable(file=target, all_threads=True)
        if hasattr(signal, 'SIGUSR1'):
            faulthandler.register(signal.SIGUSR1, file=target, all_threads=True, chain=False)
        _faulthandler_file = target
        _faulthandler_result = True
        return True
    except Exception as exc:
        logging.getLogger(__name__).warning(
            'faulthandler-init-degraded: role=%s 启用 faulthandler 失败: %r', role, exc)
        _faulthandler_result = False
        return False


class Logger:
    """日志系统管理器"""

    _loggers = {}

    @classmethod
    def setup(cls, name: str, log_dir: str = None, level: str = 'INFO', max_bytes: int = 10 * 1024 * 1024, log_filename: str = None):
        """
        设置并返回一个日志记录器

        Args:
            name: 日志记录器名称（通常是 'server' 或 'client'）
            log_dir: 日志文件目录，默认为项目根目录下的 logs 文件夹
            level: 日志级别，可选值：'DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'
            max_bytes: 单个日志文件最大大小，默认 10MB
            backup_count: 保留的日志文件数量，默认 5 个
            log_filename: 自定义日志文件名前缀，如果不填则默认使用 name 或 'root'

        Returns:
            logging.Logger: 配置好的日志记录器
        """
        # 设置日志级别
        file_log_level = getattr(logging, level.upper(), logging.INFO)
        console_log_level = logging.WARNING  # 控制台强制只打印 WARNING 及以上

        # 如果已经初始化过，更新级别并在显式指定文件名时切换文件处理器。
        if name in cls._loggers:
            logger = cls._loggers[name]
            logger.setLevel(min(file_log_level, console_log_level))
            if log_filename is not None:
                desired = os.path.abspath(os.path.join(
                    log_dir or os.path.join(str(Path(__file__).resolve().parents[1]), 'logs'),
                    f'{log_filename}_latest.log',
                ))
                current = next(
                    (handler for handler in logger.handlers
                     if isinstance(handler, RotatingFileHandler)),
                    None,
                )
                if current is None or os.path.abspath(current.baseFilename) != desired:
                    if current is not None:
                        logger.removeHandler(current)
                        current.close()
                    Path(os.path.dirname(desired)).mkdir(parents=True, exist_ok=True)
                    replacement = RotatingFileHandler(
                        desired, maxBytes=max_bytes, backupCount=5, encoding='utf-8'
                    )
                    replacement.setLevel(file_log_level)
                    replacement.setFormatter(logging.Formatter(
                        fmt='%(asctime)s.%(msecs)03d %(levelname)-5s [%(filename)20s:%(lineno)-3d] %(message)s',
                        datefmt='%Y-%m-%d %H:%M:%S',
                    ))
                    logger.addHandler(replacement)
            for handler in logger.handlers:
                if isinstance(handler, RotatingFileHandler):
                    handler.setLevel(file_log_level)
                elif isinstance(handler, logging.StreamHandler):
                    handler.setLevel(console_log_level)
            return logger

        # 创建日志记录器
        logger = logging.getLogger(name if name else None)
        logger.setLevel(min(file_log_level, console_log_level))

        # 确保不会传播到 root logger
        if name:
            logger.propagate = False

        # 确定日志目录
        if log_dir is None:
            # 默认仓库根目录下的 logs/（本文件位于 core/ 下，上一级即仓库根），
            # 服务端导入链因此不再依赖任何客户端模块
            log_dir = os.path.join(str(Path(__file__).resolve().parents[1]), 'logs')

        # 创建日志目录
        Path(log_dir).mkdir(parents=True, exist_ok=True)


        # 1. 文件处理器（根据传入 level 记录）
        file_name_prefix = log_filename or name or 'root'
        log_file = os.path.join(log_dir, f'{file_name_prefix}_latest.log')
        formatter = logging.Formatter(
            fmt='%(asctime)s.%(msecs)03d %(levelname)-5s [%(filename)20s:%(lineno)-3d] %(message)s',
            datefmt='%Y-%m-%d %H:%M:%S'
        )
        file_handler = RotatingFileHandler(
            log_file,
            maxBytes=max_bytes,
            backupCount=5,
            encoding='utf-8'
        )
        file_handler.setLevel(file_log_level)
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)

        # 2. 控制台处理器（固定 WARNING 及以上，使用 rich 渲染）
        stream_handler = RichHandler(
            level=console_log_level,
            rich_tracebacks=True,
            markup=True,
            show_path=False
        )
        logger.addHandler(stream_handler)

        # 缓存日志记录器
        cls._loggers[name] = logger

        return logger

    @classmethod
    def get_logger(cls, name: str):
        """
        获取已创建的日志记录器，如果不存在则创建一个默认的

        Args:
            name: 日志记录器名称

        Returns:
            logging.Logger: 日志记录器
        """
        if name not in cls._loggers:
            # 如果 logger 还没有被初始化，先创建一个默认的（INFO 级别）
            return cls.setup(name, level='INFO')
        return cls._loggers[name]


# 便捷函数
def setup_logger(name: str, log_dir: str = None, level: str = 'INFO', **kwargs):
    """设置日志记录器的便捷函数"""
    return Logger.setup(name, log_dir, level, **kwargs)


def get_logger(name: str):
    """获取日志记录器的便捷函数"""
    return Logger.get_logger(name)
