"""
请求消息规范化防回归测试

背景：
  2026-12-22 请求 35d880d9a36c，RAG 降级到 agentic 失败，原因是传入的 messages
  开头已有两条相邻 user。anthropic_provider.audit_api_messages 报角色必须交替，
  agentic 主循环对自检只打 WARNING 仍发送，主模型正常响应；主模型第 3 轮超时
  切二级时，_call_secondary_fallback 把同一自检当硬拦截，raise primary_error，
  二级模型从未被调用。

修复：
  1. 新增 normalize_api_messages 统一规范化函数：
     - 合并相邻同角色消息（拼接 content blocks）
     - 丢弃完全相同的连续 user 文本
     - tool_result 块前移到 user 消息开头
     - 在标准 RAG / agentic / operations 发送前以及二级回退前统一使用
  2. 二级回退门禁：对可自动修复的问题先规范化再发送；只对无法修复的真正
     致命问题（如 tool_use/tool_result 配对缺失）才拦截
  3. 被拦截时 secondary_error 记为 skipped(audit)，不读取主模型异常的 __cause__

复现步骤（原 bug）：
  1. 某处理路径（如 main.py 飞书 finally 补跑）导致同一 context_key 下两次
     add_message，ContextManager 不去重，messages 里出现相邻 user
  2. RAG 回答质量不足，降级到 agentic
  3. agentic 传入 [user, user, ...] 给主模型，主模型正常处理
  4. 主模型第 3 轮超时，切二级时自检发现 [user, user]，拦截，不调用二级模型
  5. 用户拿到超时错误，原 RAG 回答被丢弃

要求：
  - normalize_api_messages 合并相邻同角色后，audit 通过
  - 二级回退前规范化，[user, user] 被合并，二级模型正常调用
  - 被 audit 拦截时 metadata 里 secondary_error 明确为 skipped(audit)
"""

import sys
from unittest.mock import MagicMock

try:
    import anthropic  # noqa: F401
except ImportError:
    sys.modules['anthropic'] = MagicMock()
    sys.modules['anthropic.types'] = MagicMock()

from ai_assistant.providers.anthropic_provider import (
    normalize_api_messages,
    audit_api_messages,
)


class TestNormalizeApiMessages:
    """normalize_api_messages 核心场景覆盖"""

    def test_merge_adjacent_user_messages(self):
        """相邻 user 消息被合并，content blocks 拼接"""
        messages = [
            {"role": "user", "content": [{"type": "text", "text": "第一条"}]},
            {"role": "user", "content": [{"type": "text", "text": "第二条"}]},
        ]
        normalized = normalize_api_messages(messages)
        assert len(normalized) == 1
        assert normalized[0]["role"] == "user"
        assert len(normalized[0]["content"]) == 2
        assert normalized[0]["content"][0]["text"] == "第一条"
        assert normalized[0]["content"][1]["text"] == "第二条"

    def test_merge_adjacent_assistant_messages(self):
        """相邻 assistant 消息被合并"""
        messages = [
            {"role": "user", "content": "问题"},
            {"role": "assistant", "content": [{"type": "text", "text": "历史回复"}]},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "toolu_A", "name": "search", "input": {}}
            ]},
        ]
        normalized = normalize_api_messages(messages)
        assert len(normalized) == 2
        assert normalized[1]["role"] == "assistant"
        assert len(normalized[1]["content"]) == 2

    def test_drop_duplicate_plain_text_user(self):
        """完全相同的连续纯文本 user 消息只保留一条"""
        messages = [
            {"role": "user", "content": "重复问题"},
            {"role": "user", "content": "重复问题"},
        ]
        normalized = normalize_api_messages(messages)
        assert len(normalized) == 1
        assert normalized[0]["content"] == "重复问题"

    def test_keep_different_user_messages(self):
        """不同内容的 user 消息都保留（合并但不丢弃）"""
        messages = [
            {"role": "user", "content": "第一个问题"},
            {"role": "user", "content": "第二个问题"},
        ]
        normalized = normalize_api_messages(messages)
        assert len(normalized) == 1
        assert len(normalized[0]["content"]) == 2

    def test_tool_result_moves_to_front_of_user_message(self):
        """合并 user 消息时 tool_result 块前移到开头"""
        messages = [
            {"role": "user", "content": [
                {"type": "text", "text": "追问"},
                {"type": "tool_result", "tool_use_id": "toolu_A", "content": "结果"},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_B", "content": "结果2"},
                {"type": "text", "text": "继续追问"},
            ]},
        ]
        normalized = normalize_api_messages(messages)
        assert len(normalized) == 1
        content = normalized[0]["content"]
        # 前两个应该是 tool_result，后两个是 text
        assert content[0]["type"] == "tool_result"
        assert content[1]["type"] == "tool_result"
        assert content[2]["type"] == "text"
        assert content[3]["type"] == "text"

    def test_string_content_converted_to_text_block(self):
        """字符串 content 在合并时被转成 text block"""
        messages = [
            {"role": "user", "content": "纯文本"},
            {"role": "user", "content": [{"type": "text", "text": "块文本"}]},
        ]
        normalized = normalize_api_messages(messages)
        assert len(normalized) == 1
        assert len(normalized[0]["content"]) == 2
        assert normalized[0]["content"][0]["type"] == "text"
        assert normalized[0]["content"][0]["text"] == "纯文本"

    def test_non_dict_messages_kept_as_is(self):
        """非 dict 元素原样保留（交给 audit 判断）"""
        messages = [
            {"role": "user", "content": "正常"},
            None,
            "invalid",
        ]
        normalized = normalize_api_messages(messages)
        assert len(normalized) == 3
        assert normalized[1] is None
        assert normalized[2] == "invalid"

    def test_non_list_input_returned_as_is(self):
        """输入不是 list 时原样返回（交给 audit 判断）"""
        messages = {"not": "a list"}
        normalized = normalize_api_messages(messages)
        assert normalized == messages

    def test_no_merge_across_different_roles(self):
        """不同角色之间不合并"""
        messages = [
            {"role": "user", "content": "问题"},
            {"role": "assistant", "content": "回答"},
            {"role": "user", "content": "追问"},
        ]
        normalized = normalize_api_messages(messages)
        assert len(normalized) == 3

    def test_empty_messages_list(self):
        """空列表原样返回"""
        normalized = normalize_api_messages([])
        assert normalized == []


class TestNormalizeFixesAuditIssues:
    """规范化后 audit 通过（消除相邻同角色）"""

    def test_adjacent_user_passes_audit_after_normalize(self):
        """相邻 user 规范化后通过 audit"""
        messages = [
            {"role": "user", "content": "第一条"},
            {"role": "user", "content": "第二条"},
        ]
        issues_before = audit_api_messages(messages)
        assert issues_before, "规范化前应该有 audit 问题"

        normalized = normalize_api_messages(messages)
        issues_after = audit_api_messages(normalized)
        assert issues_after == [], f"规范化后仍有问题: {issues_after}"

    def test_adjacent_assistant_passes_audit_after_normalize(self):
        """相邻 assistant 规范化后通过 audit"""
        messages = [
            {"role": "user", "content": "问题"},
            {"role": "assistant", "content": "历史回复"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "toolu_A", "name": "search", "input": {}}
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_A", "content": "ok"}
            ]},
        ]
        issues_before = audit_api_messages(messages)
        assert issues_before, "规范化前应该有相邻 assistant 问题"

        normalized = normalize_api_messages(messages)
        issues_after = audit_api_messages(normalized)
        assert issues_after == [], f"规范化后仍有问题: {issues_after}"


class TestSecondaryFallbackWithNormalization:
    """二级回退前规范化，[user, user] 等问题不再导致回退失败"""

    def test_secondary_fallback_normalizes_before_audit(self):
        """
        二级回退前规范化，相邻 user 被合并，二级模型正常调用。

        场景：主模型超时，messages 里有 [user, user]。
        旧逻辑：_call_secondary_fallback 自检发现 [user, user]，拦截，不调用二级。
        新逻辑：prepare_secondary_kwargs 规范化，[user, user] 合并，audit 通过，
               二级模型正常调用。
        """
        from unittest.mock import patch, MagicMock
        from ai_assistant.providers.anthropic_provider import AnthropicProvider

        p = AnthropicProvider(
            api_key="sk-test",
            model="claude-3-5-sonnet-20241022",
            timeout=30,
            secondary_config={
                "provider": "anthropic",
                "model": "claude-3-5-haiku-20241022",
            },
        )

        api_kwargs = {
            "model": p.model,
            "max_tokens": 100,
            "system": "test",
            "messages": [
                {"role": "user", "content": "第一条"},
                {"role": "user", "content": "第二条"},
            ],
        }

        primary_error = Exception("timeout")
        ok = MagicMock(stop_reason="end_turn", content=[])

        with patch.object(p.secondary_client, "with_options") as mock_with_options:
            mock_client = MagicMock()
            mock_with_options.return_value = mock_client
            mock_client.messages.create.return_value = ok

            response = p._call_secondary_fallback("RAG", primary_error, api_kwargs)

        assert response is ok
        # 二级模型被调用（没有被 audit 拦截）
        assert mock_client.messages.create.call_count == 1
        # 传给二级模型的 messages 应该是规范化后的（1 条而非 2 条）
        called_messages = mock_client.messages.create.call_args.kwargs["messages"]
        assert len(called_messages) == 1


class TestSecondaryErrorMetadata:
    """被 audit 拦截时 metadata 明确记录 skipped(audit)"""

    def test_audit_blocked_records_skipped_audit_not_cause(self):
        """
        二级回退被 audit 拦截时，secondary_error 记为 skipped(audit)，
        不读取主模型异常的 __cause__（通常是 httpx.ReadTimeout，误导排查）。
        """
        from unittest.mock import MagicMock
        from ai_assistant.providers.anthropic_provider import AnthropicProvider
        import anthropic

        # 确保 anthropic 异常类是真正的异常类（桩环境下可能是 MagicMock）
        if not isinstance(anthropic.APITimeoutError, type):
            anthropic.APITimeoutError = type("APITimeoutError", (Exception,), {})

        # 构造主模型超时异常，__cause__ 是 httpx.ReadTimeout
        class FakeReadTimeout(Exception):
            pass

        def make_timeout_with_cause(*a, **k):
            exc = anthropic.APITimeoutError("timeout")
            exc.__cause__ = FakeReadTimeout("Read timed out")
            raise exc

        p = AnthropicProvider(
            api_key="sk-test",
            model="claude-3-5-sonnet-20241022",
            timeout=30,
            secondary_config={
                "provider": "anthropic",
                "model": "claude-3-5-haiku-20241022",
            },
        )

        # 构造一个无法自动修复的请求体（tool_use 缺失对应的 tool_result）
        messages = [
            {"role": "user", "content": "问题"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "toolu_A", "name": "search", "input": {}}
            ]},
            # 缺少 tool_result，末条不是 user
        ]

        # patch 主模型让它超时
        p.client.messages.create.side_effect = make_timeout_with_cause

        response, error_result = p._call_with_retry(
            mode="RAG",
            model=p.model,
            max_tokens=100,
            system="test",
            messages=messages,
        )

        assert response is None
        assert error_result is not None
        text, metadata = error_result
        assert "timeout" in metadata.get("error", "")
        # 关键断言：secondary_error 应该是 skipped(audit)，而不是 FakeReadTimeout
        secondary_error = metadata.get("secondary_error", "")
        assert "skipped(audit)" in secondary_error or "skipped" in secondary_error
        assert "FakeReadTimeout" not in secondary_error
        assert "ReadTimeout" not in secondary_error


class TestFallbackToOperationsErrorHandling:
    """_fallback_to_operations 在 agentic 失败时返回原 RAG 回答"""

    def test_fallback_failed_returns_original_rag_answer(self):
        """
        agentic 降级失败时，如原 RAG 回答非空，应返回原回答（不丢弃），
        metadata 里标记 fallback=failed 和原因。

        场景：
          1. RAG 返回了回答，但质量不足
          2. 降级到 agentic（代码排查）
          3. agentic 调用失败（超时 / 连接 / 异常）
          4. 应返回原 RAG 回答，不能丢弃
        """
        from unittest.mock import MagicMock, patch
        from ai_assistant.providers.anthropic_provider import AnthropicProvider
        from ai_assistant.core.models import Message, Content
        from datetime import datetime

        p = AnthropicProvider(
            api_key="sk-test",
            model="claude-3-5-sonnet-20241022",
            timeout=30,
        )

        original_rag_answer = "原始 RAG 回答：根据文档内容，这里有一些信息..."
        messages = [Message(
            role="user",
            content=[Content(type="text", data="如何排查这个问题？")],
            timestamp=datetime.now(),
        )]

        # mock _send_with_context_agentic 返回超时错误
        agentic_error_result = (
            "⏱️ AI 服务响应超时，请稍后重试",
            {
                "mode": "agentic",
                "error": "timeout",
                "error_detail": "APITimeoutError: timeout",
            }
        )

        with patch.object(p, "_send_with_context_agentic", return_value=agentic_error_result):
            reply, metadata = p._fallback_to_operations(
                messages=messages,
                user_message="如何排查这个问题？",
                reason="answer_quality_insufficient",
                original_rag_answer=original_rag_answer,
                doc_context="",
            )

        # 断言：返回原 RAG 回答，不丢弃
        assert reply == original_rag_answer
        assert metadata.get("fallback") == "failed"
        assert metadata.get("reason") == "answer_quality_insufficient"
        assert metadata.get("mode") == "rag"
        assert "error" in metadata

    def test_fallback_failed_no_original_returns_agentic_partial(self):
        """
        agentic 降级失败且无原 RAG 回答时，返回 agentic 的部分结果。

        场景：直接进入 agentic（如用户上传日志文件），agentic 失败。
        """
        from unittest.mock import MagicMock, patch
        from ai_assistant.providers.anthropic_provider import AnthropicProvider
        from ai_assistant.core.models import Message, Content
        from datetime import datetime

        p = AnthropicProvider(
            api_key="sk-test",
            model="claude-3-5-sonnet-20241022",
            timeout=30,
        )

        messages = [Message(
            role="user",
            content=[Content(type="text", data="排查日志")],
            timestamp=datetime.now(),
        )]

        # mock _send_with_context_agentic 返回超时错误
        agentic_error_result = (
            "⏱️ AI 服务响应超时，请稍后重试",
            {
                "mode": "agentic",
                "error": "timeout",
            }
        )

        with patch.object(p, "_send_with_context_agentic", return_value=agentic_error_result):
            reply, metadata = p._fallback_to_operations(
                messages=messages,
                user_message="排查日志",
                reason="direct_troubleshoot",
                original_rag_answer="",  # 空
                doc_context="",
            )

        # 返回 agentic 的错误提示（而不是原 RAG 回答）
        assert reply != ""
        assert metadata.get("fallback") == "failed"
        assert "error" in metadata


if __name__ == "__main__":
    import pytest
    pytest.main([__file__, "-v"])
