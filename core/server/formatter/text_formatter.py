# coding: utf-8
"""
文本格式化处理器

负责可选的外置标点与空格调整。
"""

from core.tools.format_tools import adjust_space
from config_server import ServerConfig as Config


class TextFormatter:
    """
    文本格式化处理器
    
    整合多种文本处理工具，提供统一的格式化接口。
    """
    def __init__(self, punc_model=None):
        """
        初始化格式化器
        
        Args:
            punc_model: 标点预测模型实例（可选）
        """
        self.punc_model = punc_model

    def format(self, text: str) -> str:
        """
        对输入文本应用一组格式化规则

        流程：
        1. 自动补全标点符号 (punc_model.punctuate)
        2. 调整中英文/数字间的空格 (adjust_space)
        
        Args:
            text: 原始待处理文本

        Returns:
            处理完成的格式化文本
        """
        if not text:
            return ""

        if self.punc_model is not None:
            # 调用标准化 PuncEngine 接口
            text = self.punc_model.punctuate(text)

        if Config.format_spell:
            text = adjust_space(text)

        return text
