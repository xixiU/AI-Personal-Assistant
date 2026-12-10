"""
运维链 + 日志附件 路由回归测试

原 bug：没有运维权限的用户引用一条运维对话，再带日志附件追问（不写 /运维），
会被引用链继承进 Operations 模式，返回 unauthorized，日志排查失效。
复现步骤：
  1. 有运维权限的用户发 "/运维 查服务状态"，机器人回复（metadata.mode=operations）
  2. 无运维权限的用户引用该回复，上传 app.log，文字写"看下这个日志"
  3. 修复前：进入 Operations → unauthorized；修复后：进入 Agentic 读日志
约束（防回归）：
  - 只有当前消息显式 /运维 可以排在 agentic 判定之前
  - 引用链继承运维必须排在 agentic 判定之后
  - 无附件、无触发词的运维链追问仍继承 Operations（不能把继承改没了）

注意：本文件直接调用 _send_with_context 并给三个分支方法打桩，
不要改成复刻判定顺序的写法，否则源码顺序被改错时用例发现不了。
"""
import sys
import types
from unittest.mock import Mock

import pytest

if "anthropic" not in sys.modules:
    _stub = types.ModuleType("anthropic")

    class _APIError(Exception):
        pass

    class _APIStatusError(_APIError):
        def __init__(self, message, status_code=500, response=None):
            super().__init__(message)
            self.message = message
            self.status_code = status_code
            self.response = response

    _stub.APIError = _APIError
    _stub.APITimeoutError = _APIError
    _stub.APIConnectionError = _APIError
    _stub.APIStatusError = _APIStatusError
    _stub.Anthropic = lambda **kw: Mock(base_url=kw.get("base_url"), messages=Mock())
    sys.modules["anthropic"] = _stub

from ai_assistant.core.models import Content, Message  # noqa: E402
from ai_assistant.providers.anthropic_provider import AnthropicProvider  # noqa: E402


@pytest.fixture
def provider(monkeypatch):
    p = AnthropicProvider(api_key="k", base_url="http://fake", model="m")
    p.git_tools = Mock()
    p.git_tools_enabled = True
    p.operations_tools = Mock()
    p.operations_enabled = True
    monkeypatch.setattr(p, "_send_with_context_operations", lambda *a, **kw: ("", {"route": "operations"}))
    monkeypatch.setattr(p, "_send_with_context_agentic", lambda *a, **kw: ("", {"route": "agentic"}))
    monkeypatch.setattr(p, "_send_with_context_standard", lambda *a, **kw: ("", {"route": "rag"}))
    return p


def _route(provider, messages):
    _, meta = provider._send_with_context(messages, "", session_id="chat1")
    return meta["route"]


def _user(text):
    return Message(role="user", content=[Content(type="text", data=text)], timestamp=None)


def _user_with_log(text):
    return Message(role="user", content=[
        Content(type="log_file", data={"name": "app.log", "path": "/tmp/app.log", "text": "ERROR x", "note": ""}),
        Content(type="text", data=text),
    ], timestamp=None)


def _ops_chain():
    return [
        _user("/运维 查服务状态"),
        Message(role="assistant", content=[Content(type="text", data="服务正常")],
                timestamp=None, metadata={"mode": "operations"}),
    ]


def test_ops_chain_with_log_attachment_goes_agentic(provider):
    """回归核心：运维链 + 日志附件 + 无 /运维 → Agentic，不能被继承进运维"""
    assert _route(provider, _ops_chain() + [_user_with_log("看下这个日志")]) == "agentic"


def test_ops_chain_with_log_and_explicit_ops_goes_operations(provider):
    """当前消息显式 /运维 仍优先于附件触发"""
    assert _route(provider, _ops_chain() + [_user_with_log("/运维 看下这个日志")]) == "operations"


def test_ops_chain_plain_followup_still_inherits(provider):
    """无附件无触发词的运维链追问 → 仍继承 Operations"""
    assert _route(provider, _ops_chain() + [_user("那内存占用呢")]) == "operations"


def test_plain_message_goes_rag(provider):
    """无引用无触发词 → RAG"""
    assert _route(provider, [_user("你好")]) == "rag"
