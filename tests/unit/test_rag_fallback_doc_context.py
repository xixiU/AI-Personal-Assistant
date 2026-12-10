"""
防回归：质量评估判"需降级"后，_fallback_to_operations 必须真正进入 Agentic。

现场 bug：_fallback_to_operations 读取未定义的 doc_context → NameError，
被函数内 except Exception 吞掉，返回原 RAG 回答，降级必定失效。
"""

import sys
from datetime import datetime
from unittest.mock import MagicMock, patch

try:
    import anthropic  # noqa: F401
except ImportError:
    sys.modules['anthropic'] = MagicMock()
    sys.modules['anthropic.types'] = MagicMock()

from ai_assistant.core.models import Content, Message
from ai_assistant.providers.anthropic_provider import AnthropicProvider


class _TextBlock:
    def __init__(self, text: str) -> None:
        self.text = text


def test_quality_fallback_enters_agentic_with_doc_context() -> None:
    """
    走真实 _send_with_context_standard：RAG 回答被判无效 → 降级到 Agentic，
    Agentic 收到 RAG 的 doc_context，最终返回的不是原 RAG 回答。

    红灯（修复前）：NameError 被吞，返回原 RAG 回答，agentic 未被调用。
    """
    provider = AnthropicProvider(
        model="claude-sonnet-5-5",
        api_key="test-key",
        base_url="https://api.anthropic.com",
    )

    # 有权限的运维工具
    ops_manager = MagicMock()
    ops_manager.machines = {"m1": MagicMock()}
    ops_manager.is_authorized.return_value = True
    provider.operations_tools = MagicMock()
    provider.operations_tools.operations_manager = ops_manager

    rag_answer = "我无法确定，这只是推测，请提供相关代码片段。"
    rag_response = MagicMock()
    rag_response.stop_reason = "end_turn"
    rag_response.content = [_TextBlock(rag_answer)]
    rag_response.usage.input_tokens = 10
    rag_response.usage.output_tokens = 10

    doc_context = "## 部署手册\n内容A"
    agentic = MagicMock(return_value=("Agentic 排查结论", {"mode": "agentic"}))

    messages = [
        Message(
            role="user",
            content=[Content(type="text", data="cvts 由谁转换？")],
            timestamp=datetime.now(),
            metadata={"source": "feishu", "operator_id": "u1", "chat_id": "c1"},
        )
    ]

    with patch.object(provider, "_call_with_retry", return_value=(rag_response, None)), \
            patch.object(provider, "_should_fallback_to_operations", return_value=True), \
            patch.object(provider, "_build_feedback_prompt", return_value=""), \
            patch.object(provider, "_send_with_context_agentic", agentic):
        reply, metadata = provider._send_with_context_standard(
            messages=messages, doc_context=doc_context
        )

    assert "error" not in metadata, f"降级不应失败，metadata={metadata}"
    assert reply != rag_answer, "降级失效：返回了原 RAG 回答"
    agentic.assert_called_once()
    assert agentic.call_args.kwargs["doc_context"] == doc_context
    assert "Agentic 排查结论" in reply
