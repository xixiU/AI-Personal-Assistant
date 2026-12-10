"""
LLM 调用日志与工具日志关联：request_id(trace_id) → call_id → tool_use_id

原 bug：_call_with_retry 在 finally 里还原 call_id，工具在 LLM 返回之后才执行，
工具日志 call_id 全是 "-"；线程池不继承 ContextVar，并行工具 request_id 也是 "-"。
复现：触发一次带工具的 agentic 回复，grep "工具调用结束"，call_id=- / request_id=-。
约束：
  1. call_id 不得在 finally 里还原；
  2. 内部重试共用一个 call_id，开始/结束日志各 1 条；
  3. status 不看结果里的 "error" 键；
  4. 本文件必须能单独运行；测试不要传 messages=[]。
"""

import concurrent.futures
import contextvars
import re
import sys
from unittest.mock import MagicMock

import pytest

# 防回归：本文件必须能单独运行；setdefault 不覆盖已有的桩或真实模块
try:
    import anthropic  # noqa: F401
except ImportError:
    sys.modules.setdefault('anthropic', MagicMock())
    sys.modules.setdefault('anthropic.types', MagicMock())

from loguru import logger  # noqa: E402

from ai_assistant.core.trace_context import (  # noqa: E402
    get_call_id, get_trace_id, set_call_id, set_trace_id,
)
from ai_assistant.providers.anthropic_provider import (  # noqa: E402
    AnthropicProvider, audit_api_messages,
)
from ai_assistant.utils.tool_log import (  # noqa: E402
    STATUS_ERROR, STATUS_OK, STATUS_TIMEOUT, log_tool_end, log_tool_start, tool_status,
)

_MSGS = [{"role": "user", "content": "hi"}]  # 不传 messages=[]


@pytest.fixture
def logs():
    lines = []
    sink_id = logger.add(lambda m: lines.append(m.record["message"]), format="{message}")
    set_trace_id("req000000001")
    set_call_id(None)
    yield lines
    logger.remove(sink_id)
    set_call_id(None)


def _provider(guarded):
    p = AnthropicProvider.__new__(AnthropicProvider)
    p._call_with_retry_guarded = guarded
    return p


def _resp():
    r = MagicMock()
    r.stop_reason = "tool_use"
    return r


def _field(line, key):
    m = re.search(rf"{key}=([^,\s]+)", line)
    return m.group(1) if m else None


def _grep(lines, kw):
    return [x for x in lines if kw in x]


# a
def test_tool_end_call_id_matches_llm_start(logs):
    p = _provider(lambda *a, **k: (_resp(), None))
    p._call_with_retry("agentic", model="m", messages=_MSGS)
    log_tool_start("search_code", "toolu_A")
    log_tool_end("search_code", "toolu_A", STATUS_OK, 5, 10)

    llm_cid = _field(_grep(logs, "LLM 调用开始")[0], "call_id")
    end = _grep(logs, "工具调用结束")[0]
    assert llm_cid and llm_cid != "-"
    assert _field(end, "call_id") == llm_cid, "call_id 被还原：不得在 finally 里 set_call_id"
    assert _field(end, "request_id") == "req000000001"


# b
def test_timeout_retried_twice_logs_once(logs):
    attempts = {"n": 0}

    def guarded(*a, **k):  # 模拟内部 2 次超时重试后成功，内部不得再调 _call_with_retry
        for _ in range(2):
            attempts["n"] += 1
        attempts["n"] += 1
        return _resp(), None

    p = _provider(guarded)
    p._call_with_retry("agentic", model="m", messages=_MSGS)
    assert attempts["n"] == 3
    assert len(_grep(logs, "LLM 调用开始")) == 1
    assert len(_grep(logs, "LLM 调用结束")) == 1


def test_exception_still_logs_end_once(logs):
    def guarded(*a, **k):
        raise RuntimeError("boom")

    p = _provider(guarded)
    p._err_brief = lambda e: type(e).__name__
    with pytest.raises(RuntimeError):
        p._call_with_retry("agentic", model="m", messages=_MSGS)
    end = _grep(logs, "LLM 调用结束")
    assert len(end) == 1 and "outcome=exception" in end[0]
    assert get_call_id() != "-", "异常路径也不得还原 call_id"


# c + e
def _run_parallel(ids, use_ctx=True):
    def work(tid):
        log_tool_start("search_code", tid)
        log_tool_end("search_code", tid, STATUS_OK, 1, 1)
        return get_trace_id(), get_call_id()

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        if use_ctx:
            futs = [ex.submit(contextvars.copy_context().run, work, t) for t in ids]
        else:
            futs = [ex.submit(work, t) for t in ids]
        return [f.result() for f in futs]


def test_parallel_same_name_paired_by_tool_use_id(logs):
    set_call_id("cid00001")
    _run_parallel(["toolu_X1", "toolu_X2"])
    starts = sorted(_field(x, "tool_use_id") for x in _grep(logs, "工具调用开始"))
    ends = sorted(_field(x, "tool_use_id") for x in _grep(logs, "工具调用结束"))
    assert len(starts) == 2 and len(set(starts)) == 2
    assert starts == ends


def test_threadpool_request_id_not_dash(logs):
    set_call_id("cid00002")
    for rid, cid in _run_parallel(["t1", "t2"]):
        assert rid == "req000000001" and cid == "cid00002"
    for line in _grep(logs, "工具调用"):
        assert "request_id=-" not in line and "call_id=-" not in line


def test_threadpool_without_copy_context_loses_ids(logs):
    """反证：去掉 copy_context 就会变成 '-'，提交线程池时不能省"""
    set_call_id("cid00003")
    results = _run_parallel(["t1"], use_ctx=False)
    assert results[0] == ("-", "-")


# d
@pytest.mark.parametrize("kwargs,expected", [
    ({"exc": ValueError("x")}, STATUS_ERROR),
    ({"exc": concurrent.futures.TimeoutError()}, STATUS_TIMEOUT),
    ({"exc": TimeoutError()}, STATUS_TIMEOUT),
    ({"timed_out": True}, STATUS_TIMEOUT),
    ({"result": {"error": "业务字段", "data": 1}}, STATUS_OK),
    ({"result": {"success": False}}, STATUS_ERROR),
    ({"result": {}, "failed": True}, STATUS_ERROR),
])
def test_tool_status(kwargs, expected):
    result = kwargs.pop("result", None)
    assert tool_status(result, **kwargs) == expected


def test_log_tool_end_error_records_type_only(logs):
    e = ValueError("含案号 123 的敏感文本")
    log_tool_end("read_file", "t1", tool_status(exc=e), 3, exc=e)
    line = _grep(logs, "工具调用结束")[0]
    assert "status=error" in line and "error=ValueError" in line
    assert "案号" not in line


# g
def _tu(i):
    return {"type": "tool_use", "id": i, "name": "search_code", "input": {}}


def _tr(i):
    return {"type": "tool_result", "tool_use_id": i, "content": "ok"}


def test_audit_reports_duplicate_tool_use_id():
    msgs = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": [_tu("toolu_D"), _tu("toolu_D")]},
        {"role": "user", "content": [_tr("toolu_D")]},
    ]
    issues = audit_api_messages(msgs)
    assert any("tool_use" in s and "多次" in s for s in issues), issues


def test_audit_reports_duplicate_tool_result():
    msgs = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": [_tu("toolu_D")]},
        {"role": "user", "content": [_tr("toolu_D"), _tr("toolu_D")]},
    ]
    issues = audit_api_messages(msgs)
    assert any("tool_result" in s and "多次" in s for s in issues), issues
