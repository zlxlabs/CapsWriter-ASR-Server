# coding: utf-8
"""FunASR CTC：贪心解码与雷达必须共用词表认出的 blank ID（#118 F5）。

词表加载器精准认出 <blk>（可以不是最大 ID），但贪心解码按最大 ID 另推 blank：
blank 非最大 ID 的词表下，贪心会把 <blk> 当正文输出、把真正的最大 ID 当 blank 丢掉。
修：单一来源，同一 blank 传给贪心与雷达。
测试用生产词表格式（base64 token + id）经真实加载路径。
"""
import base64
import logging
import sys
import types
from pathlib import Path

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]


def _install_package_stubs():
    """父包 __init__ 会加载 llama 二进制（本环境不存在）；
    注入轻量桩包绕开二进制检查，真实加载被测 ctc_decoder 模块。
    CI 只装 requirements-dev.txt，不含 pypinyin 等模型原生依赖，
    同样以桩替换（被测词表/贪心路径不触碰拼音纠错）。"""
    sys.modules.setdefault("onnxruntime", types.ModuleType("onnxruntime"))
    if "pypinyin" not in sys.modules:
        pypinyin_stub = types.ModuleType("pypinyin")
        pypinyin_stub.pinyin = lambda *args, **kwargs: []
        pypinyin_stub.Style = type("Style", (), {})
        sys.modules["pypinyin"] = pypinyin_stub
    if "core.server.engines.fun_asr_gguf" not in sys.modules:
        pkg = types.ModuleType("core.server.engines.fun_asr_gguf")
        pkg.__path__ = [str(REPO_ROOT / "core/server/engines/fun_asr_gguf")]
        pkg.logger = logging.getLogger("ctc-blank-test")
        pkg.console = object()
        sys.modules["core.server.engines.fun_asr_gguf"] = pkg
    if "core.server.engines.llama" not in sys.modules:
        llama = types.ModuleType("core.server.engines.llama")
        llama.llama = types.ModuleType("core.server.engines.llama.llama")
        sys.modules["core.server.engines.llama"] = llama


_install_package_stubs()

from core.server.engines.fun_asr_gguf.inference.ctc_decoder import CTCDecoder


def _write_vocab(path, entries):
    """按生产词表格式写文件：每行 base64(token) + id。"""
    lines = [
        f"{base64.b64encode(text.encode('utf-8')).decode()} {token_id}"
        for text, token_id in entries
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _decoder(tmp_path, entries):
    """跳过 ONNX 会话，只走真实词表加载路径。"""
    vocab = tmp_path / "tokens.txt"
    _write_vocab(vocab, entries)
    decoder = CTCDecoder.__new__(CTCDecoder)
    decoder.tokens_path = str(vocab)
    decoder._load_tokens()
    return decoder


# blank 非最大 ID：<blk>=2，最大 ID=3 是正常 token「世」
NON_MAX_BLANK_VOCAB = [("你", 0), ("好", 1), ("<blk>", 2), ("世", 3)]
# blank=最大 ID 对照
MAX_BLANK_VOCAB = [("你", 0), ("好", 1), ("<blk>", 2)]


def test_greedy_uses_vocab_blank_id_not_max(tmp_path):
    decoder = _decoder(tmp_path, NON_MAX_BLANK_VOCAB)
    assert decoder.blank_id == 2
    # 帧序列：blank,blank, 你,你, blank, 好, blank, 世,世, blank
    indices = np.array([2, 2, 0, 0, 2, 1, 2, 3, 3, 2])
    text, results = decoder._greedy_decode(indices)
    assert text == "你好世"          # 旧实现把最大 ID「世」当 blank 丢掉
    assert "<blk>" not in text      # 旧实现把 <blk> 当正文输出
    assert [r.text for r in results] == ["你", "好", "世"]


def test_greedy_blank_frames_produce_no_tokens(tmp_path):
    decoder = _decoder(tmp_path, NON_MAX_BLANK_VOCAB)
    text, results = decoder._greedy_decode(np.array([2, 2, 2]))
    assert text == ""
    assert results == []


def test_max_id_blank_vocab_unchanged(tmp_path):
    # blank=最大 ID 对照：修复前后保持一致
    decoder = _decoder(tmp_path, MAX_BLANK_VOCAB)
    assert decoder.blank_id == 2
    text, results = decoder._greedy_decode(np.array([0, 2, 2, 1]))
    assert text == "你好"
    assert [r.text for r in results] == ["你", "好"]
