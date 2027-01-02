# coding: utf-8
"""
识别子进程工作包 (Worker Package)

包含模型加载、任务处理和 Worker 门面类。
"""

import os
from multiprocessing import Queue
from core.logger import enable_faulthandler, get_logger, setup_logger
from .worker import RecognizerWorker

logger = get_logger('server')

def start_worker(
    queue_in: Queue,
    queue_out: Queue,
    stdin_fn: int,
    drain_batch: int | None = None,
):
    """识别子进程启动入口（drain_batch=None 沿用 Config.drain_batch）"""
    # spawn 模式子进程不继承父进程 faulthandler 状态，必须在子进程内显式启用（幂等）
    enable_faulthandler('worker')
    # spawn Worker 与主进程共享模块导入链，但不得再轮转 server_latest.log。
    setup_logger(
        'server',
        level=os.environ.get('CW_LOG_LEVEL') or 'INFO',
        log_filename=f'server_worker_{os.getpid()}',
    )
    # Only the parent writes input. Closing this end also lets a worker
    # blocked on a partially written frame wake when the parent is killed.
    queue_in._writer.close()
    worker = RecognizerWorker(queue_in, queue_out, stdin_fn=stdin_fn, drain_batch=drain_batch)
    worker.run()

__all__ = ['RecognizerWorker', 'start_worker']
