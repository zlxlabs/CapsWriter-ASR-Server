# coding: utf-8
import multiprocessing
from multiprocessing import freeze_support
from core.logger import enable_faulthandler
from core.server.app import CapsWriterServer

if __name__ == '__main__':
    # 启用对 PyInstaller 打包后的多进程支持
    freeze_support()

    # 统一子进程启动方式为 spawn：Linux 默认 fork 会在父进程已有线程
    # （如多 Worker 的 cw-dispatch 调度线程）时复制线程状态，存在死锁风险；
    # spawn 全新解释器无此问题。未设置才设置（重复设置会 RuntimeError，不吞错）
    if multiprocessing.get_start_method(allow_none=True) is None:
        multiprocessing.set_start_method('spawn')

    # 尽早启用 faulthandler：原生层 SIGSEGV 时保留 Python 线程调用栈（幂等）
    enable_faulthandler('server')

    # 直接实例化并启动门面类即可
    # 环境初始化职责已下放至 CapsWriterServer
    CapsWriterServer().start()