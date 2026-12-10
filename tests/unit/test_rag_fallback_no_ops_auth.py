"""
防回归：RAG 回答质量不足自动降级到代码排查时，不得被运维权限拦截。

=== 现场 bug（日志 fallback: denied）===
_fallback_to_operations 在降级前调用 ops_manager.is_authorized，不在运维白名单、
所在群也不在群组白名单的用户直接拿到 fallback=denied，降级对普通用户全部失效。
但降级实际走的是 _send_with_context_agentic，只有 git / switch_repo / log / doc
只读工具，没有任何机器/SSH 运维工具，根本不需要运维鉴权。
运维鉴权只属于用户主动进入的运维模式 _send_with_context_operations。

=== 复现步骤（修复前必现）===
1. 找一个不在运维白名单、所在群也不在群组白名单的用户
2. 提一个知识库能检索到文档、但 RAG 回答质量被判为不足的问题
3. 修复前：日志出现"无 Operations 权限，无法自动切换"，metadata 为 fallback=denied
   修复后：直接进入代码排查（agentic）

=== 顺带防住的循环 ===
agentic 无可用工具时原本会转回 _send_with_context_standard，标准模式再次质量评估
→ 降级 → agentic → standard ... 无限递归。降级调用 agentic 时传 from_rag_fallback=True，
无工具则返回 no_tools 标记，由 _fallback_to_operations 返回原 RAG 回答。

=== 回归关注点 ===
1. 不要在 _fallback_to_operations 里重新加运维鉴权
2. _send_with_context_operations 的鉴权门必须保留（无权限仍返回 unauthorized）
3. 降级路径下 agentic 无工具时不得转回标准模式
"""

import sys
import types
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest

try:
    import anthropic  # noqa: F401
except ImportError:
    sys.modules['anthropic'] = MagicMock()
    sys.modules['anthropic.types'] = MagicMock()

from ai_assistant.core.models import Content, Message
from ai_assistant.providers.anthropic_provider import AnthropicProvider

# 运维模式（机器/SSH）工具名：降级路径传给模型的工具里一个都不能出现
OPS_TOOL_NAMES = {
    "get_app_status", "get_app_version", "get_jar_info", "get_process_info",
    "get_port_info", "get_system_metrics", "get_logs",
}

RAG_ANSWER = "我无法确定，这只是推测，请提供相关代码片段。"
DOC_CONTEXT = "## 部署手册\n内容A"


@pytest.fixture(autouse=True)
def _paramiko_stub(monkeypatch):
    """
    降级路径会延迟导入 git_tools → tools/__init__ → operations_commands → paramiko。
    运行环境没装 paramiko 时用 monkeypatch 临时挂桩，用例结束自动撤掉。

    防回归：不要依赖其他测试文件在顶层留下的 paramiko 桩。曾因此出现
    "全量绿、单独跑本文件红（No module named 'paramiko'）"的假绿。
    """
    try:
        import paramiko  # noqa: F401
    except ImportError:
        stub = types.ModuleType("paramiko")
        stub.__getattr__ = lambda _attr: MagicMock()  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "paramiko", stub)
    yield


class _TextBlock:
    type = "text"

    def __init__(self, text: str) -> None:
        self.text = text


def _response(text: str) -> MagicMock:
    r = MagicMock()
    r.stop_reason = "end_turn"
    r.content = [_TextBlock(text)]
    r.usage.input_tokens = 10
    r.usage.output_tokens = 10
    return r


def _messages():
    """不在用户白名单、所在群也不在群组白名单的用户"""
    return [
        Message(
            role="user",
            content=[Content(type="text", data="cvts 由谁转换？")],
            timestamp=datetime.now(),
            metadata={
                "source": "feishu",
                "operator_id": "ou_not_whitelisted",
                "operator_name": "普通用户",
                "chat_id": "oc_not_authorized",
            },
        )
    ]


def _provider_without_ops_permission():
    provider = AnthropicProvider(
        model="claude-sonnet-5-5",
        api_key="test-key",
        base_url="https://api.anthropic.com",
    )
    ops_manager = MagicMock()
    ops_manager.machines = {"m1": MagicMock()}
    ops_manager.applications = {}
    ops_manager.is_authorized.return_value = False
    provider.operations_tools = MagicMock()
    provider.operations_tools.operations_manager = ops_manager
    provider.operations_enabled = True
    provider.doc_manager = None
    provider.repo_manager = None
    provider.branch_hint = ""
    provider.timeout_mode = "rounds"
    provider.max_rounds = 3
    return provider, ops_manager


def test_quality_fallback_without_ops_permission_enters_agentic():
    """
    a) 无运维权限用户、RAG 质量不足 → 进入 agentic，metadata 带 fallback_from=rag，
       传给模型的工具里没有运维工具，且降级全程不做运维鉴权。
    红灯（修复前）：返回原 RAG 回答 + fallback=denied，agentic 未被调用。
    """
    provider, ops_manager = _provider_without_ops_permission()
    provider.git_tools_enabled = True
    provider.git_tools = MagicMock()

    call = MagicMock(side_effect=[
        (_response(RAG_ANSWER), None),        # RAG
        (_response("代码排查结论"), None),     # Agentic 第 1 轮直接 end_turn
    ])
    agentic_spy = MagicMock(wraps=provider._send_with_context_agentic)

    with patch.object(provider, "_call_with_retry", call), \
            patch.object(provider, "_should_fallback_to_operations", return_value=True), \
            patch.object(provider, "_build_feedback_prompt", return_value=""), \
            patch.object(provider, "_send_with_context_agentic", agentic_spy):
        reply, metadata = provider._send_with_context_standard(
            messages=_messages(), doc_context=DOC_CONTEXT
        )

    assert metadata.get("fallback") != "denied", f"降级被运维权限拦截: {metadata}"
    assert metadata.get("fallback_from") == "rag", metadata
    assert "代码排查结论" in reply
    agentic_spy.assert_called_once()
    assert agentic_spy.call_args.kwargs["doc_context"] == DOC_CONTEXT
    ops_manager.is_authorized.assert_not_called()

    assert call.call_count == 2
    agentic_kwargs = call.call_args_list[1].kwargs
    assert agentic_kwargs["mode"] == "Agentic"
    tool_names = {t["name"] for t in agentic_kwargs["tools"]}
    assert tool_names, "降级路径应带只读工具"
    assert not (tool_names & OPS_TOOL_NAMES), f"降级路径混入运维工具: {tool_names & OPS_TOOL_NAMES}"


def test_operations_mode_still_denies_unauthorized_user():
    """b) 运维鉴权门保持不变：无权限用户直接进运维模式仍返回 unauthorized，不调模型。"""
    provider, ops_manager = _provider_without_ops_permission()
    provider.client = MagicMock()

    reply, metadata = provider._send_with_context_operations(_messages(), "", "session-1")

    assert metadata == {"mode": "operations", "error": "unauthorized"}
    assert "没有运维查询权限" in reply
    ops_manager.is_authorized.assert_called_once()
    provider.client.messages.create.assert_not_called()


def test_quality_fallback_with_no_tools_does_not_loop():
    """
    c) 降级时 agentic 无可用工具：返回原 RAG 回答（fallback=no_tools），
       不转回标准模式，不再次质量评估/降级。
    红灯（修复前去掉鉴权后）：standard → 降级 → agentic(无工具) → standard ... 递归。
    """
    provider, _ops = _provider_without_ops_permission()
    provider.git_tools_enabled = False
    provider.git_tools = None

    call = MagicMock(return_value=(_response(RAG_ANSWER), None))
    should_fallback = MagicMock(return_value=True)
    standard_spy = MagicMock(wraps=provider._send_with_context_standard)

    with patch.object(provider, "_call_with_retry", call), \
            patch.object(provider, "_should_fallback_to_operations", should_fallback), \
            patch.object(provider, "_build_feedback_prompt", return_value=""), \
            patch.object(provider, "_send_with_context_standard", standard_spy):
        reply, metadata = provider._send_with_context_standard(
            messages=_messages(), doc_context=DOC_CONTEXT
        )

    assert reply == RAG_ANSWER
    assert metadata.get("fallback") == "no_tools", metadata
    assert metadata.get("reason") == "answer_quality_insufficient"
    assert standard_spy.call_count == 1, "降级后又转回了标准模式（循环）"
    assert should_fallback.call_count == 1
    assert call.call_count == 1, "只应有 RAG 那一次模型调用"
