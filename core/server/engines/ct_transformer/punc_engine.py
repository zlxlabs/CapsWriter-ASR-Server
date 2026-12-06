# coding: utf-8
from ..base import BasePuncEngine


class CTTransformerPuncEngine(BasePuncEngine):
    """
    基于 CT-Transformer 的标点补全引擎 (使用 sherpa-onnx 实现)
    """

    def __init__(self, model_path: str, num_threads: int = 4):
        super().__init__(model_path)
        self.model_path = model_path
        self.num_threads = num_threads
        self.engine = None
        self._initialize()

    def _initialize(self):
        """延迟初始化内核"""
        import sherpa_onnx
        punc_cfg = sherpa_onnx.OfflinePunctuationConfig(
            model=sherpa_onnx.OfflinePunctuationModelConfig(
                ct_transformer=self.model_path,
                num_threads=self.num_threads,
            ),
        )
        self.engine = sherpa_onnx.OfflinePunctuation(punc_cfg)

    def punctuate(self, text: str) -> str:
        """为文本注入标点"""
        if not self.engine or not text:
            return text
        return self.engine.add_punctuation(text)

    def cleanup(self):
        """释放资源"""
        self.engine = None
