# coding: utf-8
"""
识别子进程工作包 (Worker Package)

包含模型加载、任务处理和 Worker 门面类。
"""

from multiprocessing import Queue
from multiprocessing.managers import ListProxy
from .. import logger
from core.logger import enable_faulthandler
from .worker import RecognizerWorker

def start_worker(
    queue_in: Queue,
    queue_out: Queue,
    sockets_id: ListProxy,
    stdin_fn: int,
    active_http_jobs: ListProxy = None,
    drain_batch: int | None = None,
):
    """识别子进程启动入口（drain_batch=None 沿用 Config.drain_batch）"""
    # spawn 模式子进程不继承父进程 faulthandler 状态，必须在子进程内显式启用（幂等）
    enable_faulthandler('worker')
    worker = RecognizerWorker(
        queue_in,
        queue_out,
        sockets_id,
        stdin_fn,
        active_http_jobs,
        drain_batch,
    )
    worker.run()

__all__ = ['RecognizerWorker', 'start_worker']
