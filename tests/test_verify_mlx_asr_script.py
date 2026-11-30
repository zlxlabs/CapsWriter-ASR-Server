# coding: utf-8
"""
_verify_mlx_asr.py 的 chunk_size 边界断言测试（真实适配层 + 假 Session，无需 Metal）。

锁定脚本边界步骤的契约：80s（≤chunk_size）音频必须进入 Session 推理；
100s 超上限必须被 ValueError 拒绝，且拒绝后脚本流程不中断（本函数返回即
表示边界断言通过，main 继续后续验证）。
"""
import importlib.util
import os
from pathlib import Path

import pytest

from config_server import ServerConfig

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / 'scripts' / '_verify_mlx_asr.py'


@pytest.fixture
def mlx_verify_script(monkeypatch, fake_mlx):
    """加载脚本模块；其模块级副作用（model_type、CW_MLX_MODEL）随测试结束还原。"""
    old_model_type = ServerConfig.model_type
    old_env = os.environ.get('CW_MLX_MODEL')
    spec = importlib.util.spec_from_file_location('_verify_mlx_asr', SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(ServerConfig, 'model_type', old_model_type)
    if old_env is None:
        monkeypatch.delenv('CW_MLX_MODEL', raising=False)
    else:
        monkeypatch.setenv('CW_MLX_MODEL', old_env)
    return module


def test_chunk_size_boundary_80s_accepted_100s_rejected(
    mlx_verify_script, mlx_engine
):
    """80s 进入 Session（恰好一次推理），100s 被 ValueError 拒绝且函数正常返回。"""
    mlx_verify_script.check_chunk_size_boundary(mlx_engine)
    assert len(mlx_engine._session.transcribe_calls) == 1
    assert mlx_engine._session.transcribe_calls[0]['audio_len'] == 80 * 16000
