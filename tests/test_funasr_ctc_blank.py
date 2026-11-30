# coding: utf-8
"""FunASR CTC：贪心解码与雷达必须共用词表认出的 blank ID（#118 F5）。

词表加载器精准认出 <blk>（可以不是最大 ID），但贪心解码按最大 ID 另推 blank：
blank 非最大 ID 的词表下，贪心会把 <blk> 当正文输出、把真正的最大 ID 当 blank 丢掉。
修：单一来源，同一 blank 传给贪心与雷达。
测试用生产词表格式（base64 token + id）经真实加载路径。

桩注入全部收敛在 ctc_decoder_cls fixture 内（monkeypatch 作用域），
禁止模块顶层改 sys.modules——收集阶段的全局污染会击穿同会话其他用例
（CI 运行 46499250776：空 onnxruntime 桩使 SileroVAD 构造失败）。
"""
import base64
import importlib
import logging
import sys
import types
from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
INFERENCE_PREFIX = "core.server.engines.fun_asr_gguf.inference"
CTC_MODULE = f"{INFERENCE_PREFIX}.ctc_decoder"


@pytest.fixture()
def ctc_decoder_cls(monkeypatch):
    """在打桩作用域内真实导入被测 CTCDecoder，fixture 结束随 monkeypatch 恢复。

    - onnxruntime / pypinyin：CI 只装 requirements-dev.txt，缺则以空桩替换
      （被测词表加载与贪心解码路径不触碰推理会话与拼音纠错）；已装真依赖则保留。
    - fun_asr_gguf 父包与 llama：父包 __init__ 会校验 llama 二进制（本环境不存在），
      注入带真实 __path__ 的轻量桩包绕开，inference 子模块仍从真实目录加载。
    - 被测模块若已被导入过，先移出 sys.modules，确保在桩下重新导入。
    """
    if "onnxruntime" not in sys.modules:
        monkeypatch.setitem(sys.modules, "onnxruntime", types.ModuleType("onnxruntime"))
    if "pypinyin" not in sys.modules:
        pypinyin_stub = types.ModuleType("pypinyin")
        pypinyin_stub.pinyin = lambda *args, **kwargs: []
        pypinyin_stub.Style = type("Style", (), {})
        monkeypatch.setitem(sys.modules, "pypinyin", pypinyin_stub)
    if "core.server.engines.fun_asr_gguf" not in sys.modules:
        pkg = types.ModuleType("core.server.engines.fun_asr_gguf")
        pkg.__path__ = [str(REPO_ROOT / "core/server/engines/fun_asr_gguf")]
        pkg.logger = logging.getLogger("ctc-blank-test")
        pkg.console = object()
        monkeypatch.setitem(sys.modules, "core.server.engines.fun_asr_gguf", pkg)
    pkg = sys.modules["core.server.engines.fun_asr_gguf"]
    monkeypatch.setattr(pkg, "inference", None, raising=False)
    if "core.server.engines.llama" not in sys.modules:
        llama = types.ModuleType("core.server.engines.llama")
        llama.llama = types.ModuleType("core.server.engines.llama.llama")
        monkeypatch.setitem(sys.modules, "core.server.engines.llama", llama)
    for name in tuple(sys.modules):
        if name == INFERENCE_PREFIX or name.startswith(INFERENCE_PREFIX + "."):
            monkeypatch.delitem(sys.modules, name)
    try:
        yield importlib.import_module(CTC_MODULE).CTCDecoder
    finally:
        # 不留下引用 ONNX Runtime 或拼音桩的推理子模块。
        for name in tuple(sys.modules):
            if name == INFERENCE_PREFIX or name.startswith(INFERENCE_PREFIX + "."):
                del sys.modules[name]


def _write_vocab(path, entries):
    """按生产词表格式写文件：每行 base64(token) + id。"""
    lines = [
        f"{base64.b64encode(text.encode('utf-8')).decode()} {token_id}"
        for text, token_id in entries
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _decoder(decoder_cls, tmp_path, entries):
    """跳过 ONNX 会话，只走真实词表加载路径。"""
    vocab = tmp_path / "tokens.txt"
    _write_vocab(vocab, entries)
    decoder = decoder_cls.__new__(decoder_cls)
    decoder.tokens_path = str(vocab)
    decoder._load_tokens()
    return decoder


# blank 非最大 ID：<blk>=2，最大 ID=3 是正常 token「世」
NON_MAX_BLANK_VOCAB = [("你", 0), ("好", 1), ("<blk>", 2), ("世", 3)]
# blank=最大 ID 对照
MAX_BLANK_VOCAB = [("你", 0), ("好", 1), ("<blk>", 2)]


def test_greedy_uses_vocab_blank_id_not_max(ctc_decoder_cls, tmp_path):
    decoder = _decoder(ctc_decoder_cls, tmp_path, NON_MAX_BLANK_VOCAB)
    assert decoder.blank_id == 2
    # 帧序列：blank,blank, 你,你, blank, 好, blank, 世,世, blank
    indices = np.array([2, 2, 0, 0, 2, 1, 2, 3, 3, 2])
    text, results = decoder._greedy_decode(indices)
    assert text == "你好世"          # 旧实现把最大 ID「世」当 blank 丢掉
    assert "<blk>" not in text      # 旧实现把 <blk> 当正文输出
    assert [r.text for r in results] == ["你", "好", "世"]


def test_greedy_blank_frames_produce_no_tokens(ctc_decoder_cls, tmp_path):
    decoder = _decoder(ctc_decoder_cls, tmp_path, NON_MAX_BLANK_VOCAB)
    text, results = decoder._greedy_decode(np.array([2, 2, 2]))
    assert text == ""
    assert results == []


def test_max_id_blank_vocab_unchanged(ctc_decoder_cls, tmp_path):
    # blank=最大 ID 对照：修复前后保持一致
    decoder = _decoder(ctc_decoder_cls, tmp_path, MAX_BLANK_VOCAB)
    assert decoder.blank_id == 2
    text, results = decoder._greedy_decode(np.array([0, 2, 2, 1]))
    assert text == "你好"
    assert [r.text for r in results] == ["你", "好"]


def test_decode_shares_non_max_blank_id_with_radar(ctc_decoder_cls, tmp_path):
    decoder = _decoder(ctc_decoder_cls, tmp_path, NON_MAX_BLANK_VOCAB)
    # 固定 ONNX Top-K 输出：[batch, frame, rank]；首列是 CTC 贪心帧。
    indices = np.array([[[2, 0], [0, 2], [0, 2], [2, 0], [1, 2], [2, 1], [3, 2]]])
    log_probs = np.broadcast_to(np.log([0.9, 0.1]), indices.shape)
    decoder.sess = Mock()
    decoder.sess.run.return_value = (log_probs, indices)
    decoder.radar = Mock()
    decoder.radar.scan.return_value = []
    decoder.corrector = None

    results, _, _ = decoder.decode(np.zeros((1, 7, 1)), enable_ctc=True, top_k=2)

    decoder.radar.scan.assert_called_once()
    assert decoder.radar.scan.call_args.kwargs["blank_id"] == 2
    assert [r.text for r in results] == ["你", "好", "世"]
