# coding: utf-8
from multiprocessing import freeze_support
from core.logger import enable_faulthandler
from core.server.app import CapsWriterServer

if __name__ == '__main__':
    # 启用对 PyInstaller 打包后的多进程支持
    freeze_support()

    # 尽早启用 faulthandler：原生层 SIGSEGV 时保留 Python 线程调用栈（幂等）
    enable_faulthandler('server')

    # 直接实例化并启动门面类即可
    # 环境初始化职责已下放至 CapsWriterServer
    CapsWriterServer().start()