# coding: utf-8
"""
_verify_file_transcribe.py 的 SRT 时间行格式化契约测试。

用真实协议 final 消息（RecognitionMessage.to_json() 序列化、再 from_dict
还原）喂给脚本的 _write_srt，断言落盘 SRT 字节里的时间行。锁定毫秒舍入
进位：先量化总毫秒再拆时分秒——0.9999375s → 00:00:01,000（跨 1 秒）、
59.9996s → 00:01:00,000（跨 1 分钟），不得出现 1000ms 的非法时间行。
"""
import importlib.util
import json
import sys
from pathlib import Path

from core.protocol import RecognitionMessage

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / 'scripts' / '_verify_file_transcribe.py'


def _load_script_module():
    # 脚本模块级代码会改写 sys.path，先快照再加载，加载后还原
    old_sys_path = list(sys.path)
    try:
        spec = importlib.util.spec_from_file_location(
            '_verify_file_transcribe', SCRIPT_PATH
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path[:] = old_sys_path


def _final_message(tokens: list[str], timestamps: list[float]) -> RecognitionMessage:
    msg = RecognitionMessage(
        task_id='srt-test',
        is_final=True,
        duration=timestamps[-1],
        time_start=1.0,
        time_submit=2.0,
        time_complete=3.0,
        text=''.join(tokens),
        text_accu=''.join(tokens),
        tokens=tokens,
        timestamps=timestamps,
    )
    # 走真实协议序列化往返，模拟脚本收到的 final 消息
    return RecognitionMessage.from_dict(json.loads(msg.to_json()))


def test_srt_ms_rounding_carries_into_seconds(tmp_path):
    """0.9999375s 舍入到 1000ms 时必须进位为 1 秒，而不是 00:00:00,1000。"""
    module = _load_script_module()
    message = _final_message(['。'], [0.9999375])
    out = tmp_path / 'out.srt'
    module._write_srt(message, out)
    assert b'00:00:01,000 --> 00:00:01,500' in out.read_bytes()


def test_srt_ms_rounding_carries_into_minutes(tmp_path):
    """59.9996s 舍入进位必须跨分钟：00:01:00,000，而不是 00:00:59,1000。"""
    module = _load_script_module()
    message = _final_message(['。'], [59.9996])
    out = tmp_path / 'out.srt'
    module._write_srt(message, out)
    assert b'00:01:00,000 --> 00:01:00,500' in out.read_bytes()
