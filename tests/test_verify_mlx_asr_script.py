# coding: utf-8
"""
_verify_mlx_asr.py 的入口级验证测试（真实适配层 + 假 Session，无需 Metal）。

驱动脚本真实入口 main()，锁定：
- 边界输入：恰好 80*16000 个样本进入 Session 一次，100*16000 个样本被
  ValueError 拒绝（拒绝原因须为适配器的时长上限，其他 ValueError 上抛不吞）；
- 拒绝后流程继续：语言映射推理与 cleanup 照常完成，入口正常结束（退出码 0）；
- 模块级副作用（ServerConfig.model_type、CW_MLX_MODEL、sys.path）在加载
  前后被完整快照与还原（覆盖环境变量原本缺失与已提供两种情形）。
"""
import contextlib
import importlib.util
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from config_server import ServerConfig

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / 'scripts' / '_verify_mlx_asr.py'


@contextlib.contextmanager
def _loaded_script_module():
    """加载脚本模块；导入前快照其会改写的全局值，退出时逐样还原。

    快照必须在 exec_module 之前：脚本的模块级代码会改写
    ServerConfig.model_type、CW_MLX_MODEL（缺失时 setdefault）与 sys.path，
    先导入再 monkeypatch 会把 teardown 还原成被改写后的值。
    """
    old_model_type = ServerConfig.model_type
    env_present = 'CW_MLX_MODEL' in os.environ
    old_env = os.environ.get('CW_MLX_MODEL')
    old_sys_path = list(sys.path)
    try:
        spec = importlib.util.spec_from_file_location('_verify_mlx_asr', SCRIPT_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        yield module
    finally:
        ServerConfig.model_type = old_model_type
        if env_present:
            os.environ['CW_MLX_MODEL'] = old_env
        else:
            os.environ.pop('CW_MLX_MODEL', None)
        sys.path[:] = old_sys_path


@pytest.fixture
def mlx_verify_script(fake_mlx):
    with _loaded_script_module() as module:
        yield module


def test_script_main_entry_full_flow(mlx_verify_script, mlx_engine, monkeypatch):
    """入口 main() 全程：80s 进 Session，100s 被拒后语言推理与清理照常，退出码 0。"""
    session = mlx_engine._session  # main() 末尾 cleanup 会置空，先留引用
    monkeypatch.setattr(mlx_verify_script, 'get_engine', lambda: (mlx_engine, None))
    monkeypatch.setattr(sys, 'argv', ['_verify_mlx_asr.py'])  # 不传音频 → 1s 静音

    try:
        result = mlx_verify_script.main()
    except SystemExit as e:
        raise AssertionError(f'脚本入口非正常退出: SystemExit({e.code})') from e
    assert result is None, '入口应正常返回（退出码 0），不得中途 sys.exit'

    lens = [c['audio_len'] for c in session.transcribe_calls]
    # mic 1s + 边界 80s + chinese 1s + english 1s：恰好 4 次进入 Session
    assert len(lens) == 4, f'提前返回或多跑：{lens}'
    assert lens.count(80 * 16000) == 1, f'80s 边界样本须恰好进入一次：{lens}'
    assert 100 * 16000 not in lens, f'100s 超上限样本不得进入 Session：{lens}'
    # 拒绝之后语言映射推理照常完成
    langs = [c['kwargs'].get('language') for c in session.transcribe_calls]
    assert langs.count('Chinese') == 1 and langs.count('English') == 1, langs
    # 清理照常执行
    assert mlx_engine._session is None


def test_boundary_check_propagates_non_limit_value_error(mlx_verify_script):
    """非时长上限的 ValueError 不得被当作合法拒绝吞掉，须原样上抛。"""

    class _Stream:
        def accept_waveform(self, sample_rate, audio):
            self.audio = audio

    class _Engine:
        config = SimpleNamespace(chunk_size=80.0)

        def create_stream(self):
            return _Stream()

        def decode_stream(self, stream):
            if len(stream.audio) > 80 * 16000:
                raise ValueError('unrelated failure')

    with pytest.raises(ValueError, match='unrelated failure'):
        mlx_verify_script.check_chunk_size_boundary(_Engine())


def test_load_isolated_restores_state_env_missing(monkeypatch):
    """CW_MLX_MODEL 原本缺失：加载的副作用确实发生，退出后三者全部还原。"""
    monkeypatch.delenv('CW_MLX_MODEL', raising=False)
    before_model_type = ServerConfig.model_type
    before_sys_path = list(sys.path)
    with _loaded_script_module():
        # 副作用确实发生（否则还原断言恒真）
        assert ServerConfig.model_type == 'qwen_asr_mlx'
        assert os.environ.get('CW_MLX_MODEL') == 'Qwen/Qwen3-ASR-0.6B'
        assert sys.path != before_sys_path
    assert ServerConfig.model_type == before_model_type
    assert 'CW_MLX_MODEL' not in os.environ
    assert sys.path == before_sys_path


def test_load_isolated_restores_state_env_present(monkeypatch):
    """CW_MLX_MODEL 原本已提供：setdefault 不覆盖它，退出后三者全部还原。"""
    monkeypatch.setenv('CW_MLX_MODEL', '/local/model')
    before_model_type = ServerConfig.model_type
    before_sys_path = list(sys.path)
    with _loaded_script_module():
        assert ServerConfig.model_type == 'qwen_asr_mlx'
        assert os.environ['CW_MLX_MODEL'] == '/local/model'
        assert sys.path != before_sys_path
    assert ServerConfig.model_type == before_model_type
    assert os.environ['CW_MLX_MODEL'] == '/local/model'
    assert sys.path == before_sys_path
