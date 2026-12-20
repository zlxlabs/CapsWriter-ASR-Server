# coding: utf-8
"""中文 ITN：重复出现的成语不得按首次位置误判而转换（#121 D3）。

旧实现用整句 string.find(idiom) 的首次出现位置判断当前匹配是否落在成语内；
「前天乱七八糟，今天还是乱七八糟。」中第二处成语的首次位置不在其匹配区间内，
被当作数值转换成「乱7~8糟」。修：按当前匹配实例跨度判断。
测试经真实 TextFormatter.format 路径。
"""
from config_server import ServerConfig
from core.server.formatter.text_formatter import TextFormatter
from core.tools.chinese_itn import chinese_to_num


def _formatter(monkeypatch):
    monkeypatch.setattr(ServerConfig, "format_num", True)
    monkeypatch.setattr(ServerConfig, "format_spell", False)
    return TextFormatter(punc_model=None)


def test_explicit_numeric_conversion_keeps_spaced_digits_safe():
    expected = {
        "编号是三 一 四": "编号是3 1 4",
        "一 二 三": "1 2 3",
        "零 一": "0 1",
    }
    for text, converted in expected.items():
        assert chinese_to_num(text) == converted


def test_default_formatter_preserves_literal_chinese_number_phrases(monkeypatch):
    monkeypatch.setattr(ServerConfig, "format_num", False)
    monkeypatch.setattr(ServerConfig, "format_spell", True)
    fmt = TextFormatter(punc_model=None)
    for text in ("万一下雨", "下午三点二十开会", "反正一样", "编号是三 一 四"):
        assert fmt.format(text) == text


def test_repeated_idiom_stays_literal(monkeypatch):
    fmt = _formatter(monkeypatch)
    text = "前天乱七八糟，今天还是乱七八糟。"
    assert fmt.format(text) == text


def test_idiom_with_prior_numeric_conversion_stays_literal(monkeypatch):
    # 成语之前存在其他数值转换时，成语本身仍保持原样（对照）
    fmt = _formatter(monkeypatch)
    assert fmt.format("三千烦恼丝，不如乱七八糟。") == "3000烦恼丝，不如乱七八糟。"


def test_real_numeric_range_still_normalized(monkeypatch):
    # 非成语的真实数值范围仍应归一化
    fmt = _formatter(monkeypatch)
    assert fmt.format("他三四天没来了。") == "他3~4天没来了。"
