"""
防回归：_close_truncated_json 死循环

根因：第二轮丢残片时 cut 指向 '{' / '[' 会保留 body[:cut+1]，body 不变短，
下一轮 rfind 命中同一位置；退出条件 cut<=0 只在括号位于下标 0 时成立 → 线程永久挂起。

复现：
    PYTHONPATH=src timeout 5 python -c "from ai_assistant.core.ai_provider import _join_prefill as j, \
    extract_first_json_object as e; print(e(j('{\"valid\":', '```json\n{\"valid\": fal')))"
    exit=124 即死循环。

在子进程中执行并带超时，红灯表现为超时而非 collection error，且不会挂死 CI。
"""
import os
import pathlib
import subprocess
import sys

_SRC = str(pathlib.Path(__file__).resolve().parents[2] / "src")

_CODE = (
    "from ai_assistant.core.ai_provider import _join_prefill as j, extract_first_json_object as e\n"
    "e(j('{\"valid\":', '```json\\n{\"valid\": fal'))\n"
)


def test_truncated_json_recovery_terminates() -> None:
    env = dict(os.environ, PYTHONPATH=_SRC)
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _CODE], env=env, capture_output=True, text=True, timeout=10
        )
    except subprocess.TimeoutExpired:
        raise AssertionError("_close_truncated_json 死循环：10 秒内未返回")
    assert proc.returncode == 0, proc.stderr
