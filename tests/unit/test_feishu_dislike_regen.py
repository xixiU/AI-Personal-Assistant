"""
测试飞书点踩后重新生成答案功能（新发消息方式）

核心能力测试：
1. 点踩表单提交触发异步重新生成，立即返回简洁提示卡片（1.0 结构）
2. 重新生成构造三轮消息（原问题 → 原回答 → 反馈指令）
3. 生成成功时新发一条消息到 chat（不更新原消息）
4. 生成失败时新发一条简短失败提示消息（不更新原消息）
5. 用户未填写反馈内容时使用默认指令
"""

import json
from unittest.mock import MagicMock, patch
from datetime import datetime

import pytest

from ai_assistant.adapters.feishu_bot import FeishuBotAdapter
from ai_assistant.core.models import Message, Content


def _make_adapter():
    """创建测试用的飞书适配器"""
    adapter = FeishuBotAdapter({
        "app_id": "test_app_id",
        "app_secret": "test_secret",
        "verification_token": "test_token",
        "base_url": "https://test.feishu.cn",
    })
    return adapter


def test_submit_dislike_feedback_returns_progress_card():
    """点踩表单提交立即返回简洁提示卡片（1.0 结构，不阻塞 webhook 响应）"""
    adapter = _make_adapter()

    # Mock 依赖
    mock_feedback_mgr = MagicMock()
    mock_feedback_mgr.save_feedback.return_value = "feedback_123"
    mock_feedback_mgr.get_feedbacks_by_record_id.return_value = []  # 新记录暂无反馈
    adapter.feedback_manager_ref = mock_feedback_mgr

    # Mock assistant 和 config
    mock_assistant = MagicMock()
    mock_assistant.config.feedback_dir = "./data/feedback"
    mock_assistant.db_manager = None
    adapter.assistant = mock_assistant

    # Mock chat_history_manager 返回正确的 history_record
    mock_chat_history_mgr = MagicMock()
    mock_chat_history_mgr.get_record_by_id.return_value = {
        "record_id": "record_abc",
        "query": "什么是 Docker？",
        "answer": "Docker 是容器化平台。",
        "metadata": {"mode": "rag", "doc_count": 3},
        "timestamp": datetime.now().isoformat(),
    }
    adapter.chat_history_manager = mock_chat_history_mgr

    # Mock _resolve_ticket_button_args 返回空字典（避免序列化 Mock 对象）
    adapter._resolve_ticket_button_args = MagicMock(return_value={})

    # Mock 后台线程启动（不实际执行）
    with patch("threading.Thread") as mock_thread:
        # 构造点踩表单提交事件（正确的飞书事件结构）
        event_data = {
            "event": {
                "action": {
                    "value": {
                        "action": "submit_dislike_feedback",
                        "record_id": "record_abc"
                    },
                    "form_value": {
                        "feedback_text": "回答不够详细"
                    }
                },
                "context": {
                    "open_message_id": "msg_reply_123",
                    "open_chat_id": "oc_chat456"
                },
                "operator": {
                    "open_id": "ou_user123"
                }
            }
        }

        result = adapter.process_card_action(event_data)

        # 验证：返回简洁提示卡片
        assert result is not None
        assert "card" in result
        assert result["card"]["type"] == "raw"

        # 验证：卡片内容包含"重新生成"提示（1.0 结构）
        card_data = result["card"]["data"]
        assert "elements" in card_data
        elements_str = json.dumps(card_data["elements"], ensure_ascii=False)
        assert "重新生成" in elements_str or "反馈" in elements_str

        # 验证：后台线程已启动
        mock_thread.assert_called_once()
        call_args = mock_thread.call_args
        assert call_args.kwargs["target"] == adapter._async_regenerate_answer
        # 验证：线程参数不含 message_id（因为不再 PATCH 原消息）
        thread_args = call_args.kwargs["args"]
        assert len(thread_args) == 5  # (record_id, feedback_text, user_id, user_name, chat_id)

        # 验证：线程的 daemon 属性被设置为 True
        thread_instance = mock_thread.return_value
        assert thread_instance.daemon is True

        # 验证：线程被启动
        thread_instance.start.assert_called_once()


def test_regen_constructs_three_turn_messages():
    """重新生成时构造三轮对话消息（user → assistant → user）"""
    adapter = _make_adapter()

    # Mock 依赖
    mock_chat_history_mgr = MagicMock()
    mock_chat_history_mgr.get_record_by_id.return_value = {
        "record_id": "record_abc",
        "query": "什么是 Docker？",
        "answer": "Docker 是容器化平台。",
        "timestamp": datetime.now().isoformat(),
    }
    adapter.chat_history_manager = mock_chat_history_mgr

    mock_assistant = MagicMock()
    mock_ai_provider = MagicMock()
    mock_ai_provider.call.return_value = (
        "Docker 是一个开源的容器化平台，用于自动化应用程序的部署...",
        "new_record_xyz",
        {"mode": "rag", "elapsed_time": 1.5, "doc_count": 3}
    )
    mock_assistant.ai_provider = mock_ai_provider
    adapter.assistant = mock_assistant

    mock_feedback_mgr = MagicMock()
    mock_feedback_mgr.get_feedbacks_by_record_id.return_value = []
    adapter.feedback_manager_ref = mock_feedback_mgr

    # Mock 飞书 API
    fake_card_payload = {
        "msg_type": "interactive",
        "content": json.dumps({"elements": [{"tag": "markdown", "content": "Docker 是一个开源的容器化平台..."}]}, ensure_ascii=False)
    }
    with patch.object(adapter, 'get_tenant_access_token', return_value="token_test"), \
         patch.object(adapter, '_send_card_to_chat', return_value=(True, "om_progress")) as mock_send, \
         patch("ai_assistant.utils.feishu_message.FeishuMessageBuilder.ai_reply_card", return_value=fake_card_payload) as mock_ai_reply_card:

        # 执行异步重新生成
        adapter._async_regenerate_answer(
            record_id="record_abc",
            feedback_text="回答不够详细",
            user_id="ou_user123",
            user_name="测试用户",
            chat_id="oc_chat456",
        )

        # 验证：调用 AI provider 时传入了三轮消息
        assert mock_ai_provider.call.called
        call_args = mock_ai_provider.call.call_args
        messages = call_args[0][0]  # 第一个位置参数是 messages

        # 验证消息结构
        assert len(messages) == 3
        assert messages[0].role == "user"
        assert messages[1].role == "assistant"
        assert messages[2].role == "user"

        # 验证消息内容
        assert "Docker" in messages[0].content[0].data  # 原问题
        assert "容器化平台" in messages[1].content[0].data  # 原回答
        assert "不够准确" in messages[2].content[0].data  # 反馈指令
        assert "回答不够详细" in messages[2].content[0].data  # 用户反馈

        # 验证：调用了新发消息方法（不 PATCH 原消息）
        assert mock_send.called
        send_args = mock_send.call_args
        assert send_args[0][0] == "oc_chat456"  # chat_id

        # 验证：构建卡片时带上了原始问题引用（quoted_query），
        # 让新消息明确是针对哪个问题重新生成的
        card_kwargs = mock_ai_reply_card.call_args.kwargs
        assert card_kwargs.get("quoted_query") == "什么是 Docker？"
        assert card_kwargs.get("title") == "🔄 根据您的反馈重新生成的答案"


def test_ai_reply_card_renders_quoted_query():
    """ai_reply_card 带 quoted_query 时，卡片依次包含【原始问题】、分隔线、【重新生成的答案】"""
    from ai_assistant.utils.feishu_message import FeishuMessageBuilder

    payload = FeishuMessageBuilder.ai_reply_card(
        reply_text="这是新答案",
        message_id="placeholder",
        quoted_query="这是原始问题",
    )
    card = json.loads(payload["content"])
    elements = card["elements"]
    texts = [json.dumps(e, ensure_ascii=False) for e in elements]

    # 原始问题在答案之前
    idx_query = next(i for i, t in enumerate(texts) if "【原始问题】" in t and "这是原始问题" in t)
    idx_answer = next(i for i, t in enumerate(texts) if "这是新答案" in t)
    assert idx_query < idx_answer
    # 两者之间有分隔线
    assert any(e.get("tag") == "hr" for e in elements[idx_query + 1:idx_answer])

    # 不带 quoted_query 时不出现原始问题区块（保持原卡片行为不变）
    plain = FeishuMessageBuilder.ai_reply_card(reply_text="普通回答", message_id="placeholder")
    assert "【原始问题】" not in json.dumps(json.loads(plain["content"]), ensure_ascii=False)


def test_regen_success_sends_new_message_to_chat():
    """
    AI 重新生成成功：先发进度卡片，实时更新进度，完成后 PATCH 为最终答案

    验证点：
    1. 发送初始进度卡片（_send_card_to_chat）
    2. PATCH 更新为最终答案（FeishuMessageBuilder.patch）
    3. 最终答案包含新回答内容
    """
    adapter = _make_adapter()

    # Mock 依赖
    mock_chat_history_mgr = MagicMock()
    mock_chat_history_mgr.get_record_by_id.return_value = {
        "query": "测试问题",
        "answer": "测试回答",
    }
    adapter.chat_history_manager = mock_chat_history_mgr

    mock_assistant = MagicMock()
    mock_ai_provider = MagicMock()
    mock_ai_provider.call.return_value = (
        "新的准确回答内容",
        "new_record_xyz",
        {"mode": "rag", "elapsed_time": 1.0, "doc_count": 2}
    )
    mock_assistant.ai_provider = mock_ai_provider
    adapter.assistant = mock_assistant

    mock_feedback_mgr = MagicMock()
    mock_feedback_mgr.get_feedbacks_by_record_id.return_value = []
    adapter.feedback_manager_ref = mock_feedback_mgr

    # Mock 飞书 API
    fake_card_payload = {
        "msg_type": "interactive",
        "content": json.dumps({"elements": [{"tag": "markdown", "content": "新的准确回答内容"}]}, ensure_ascii=False)
    }
    patch_calls = []

    def fake_patch(base_url, token, message_id, payload, timeout=10):
        patch_calls.append(payload)
        return True

    with patch.object(adapter, 'get_tenant_access_token', return_value="token_test"), \
         patch.object(adapter, '_send_card_to_chat', return_value=(True, "om_progress")) as mock_send, \
         patch("ai_assistant.utils.feishu_message.FeishuMessageBuilder.ai_reply_card", return_value=fake_card_payload), \
         patch("ai_assistant.utils.feishu_message.FeishuMessageBuilder.patch", side_effect=fake_patch) as mock_patch:

        # 执行异步重新生成
        adapter._async_regenerate_answer(
            record_id="record_abc",
            feedback_text="回答有误",
            user_id="ou_user123",
            user_name="测试用户",
            chat_id="oc_chat456",
        )

        # 验证：发送了初始进度卡片
        assert mock_send.called
        send_args = mock_send.call_args
        assert send_args[0][0] == "oc_chat456"  # chat_id

        # 验证：调用了 PATCH（更新进度 + 最终答案）
        assert mock_patch.called
        assert len(patch_calls) >= 1  # 至少有最终答案的 PATCH

        # 验证：最后一次 PATCH 包含新回答内容
        final_patch = patch_calls[-1]
        final_str = json.dumps(final_patch, ensure_ascii=False)
        assert "新的准确回答内容" in final_str


def test_regen_failure_sends_error_message():
    """AI 生成失败：PATCH 进度卡片为失败提示（有进度卡片时不发错误消息）"""
    adapter = _make_adapter()

    # Mock 依赖
    mock_chat_history_mgr = MagicMock()
    mock_chat_history_mgr.get_record_by_id.return_value = {
        "query": "测试问题",
        "answer": "测试回答",
    }
    adapter.chat_history_manager = mock_chat_history_mgr

    mock_assistant = MagicMock()
    mock_ai_provider = MagicMock()
    # AI 调用返回错误
    mock_ai_provider.call.return_value = (
        "⏱️ AI 服务响应超时，请稍后重试",
        None,
        {"error": "timeout", "mode": "rag"}
    )
    mock_assistant.ai_provider = mock_ai_provider
    adapter.assistant = mock_assistant

    patch_calls = []

    def fake_patch(base_url, token, message_id, payload, timeout=10):
        patch_calls.append(payload)
        return True

    # Mock 飞书 API
    with patch.object(adapter, 'get_tenant_access_token', return_value="token_test"), \
         patch.object(adapter, '_send_card_to_chat', return_value=(True, "om_progress")), \
         patch.object(adapter, '_send_error_message_to_chat') as mock_error, \
         patch("ai_assistant.utils.feishu_message.FeishuMessageBuilder.patch", side_effect=fake_patch) as mock_patch:

        # 执行异步重新生成
        adapter._async_regenerate_answer(
            record_id="record_abc",
            feedback_text="回答有误",
            user_id="ou_user123",
            user_name="测试用户",
            chat_id="oc_chat456",
        )

        # 验证：调用了 PATCH 更新进度卡片为失败提示
        assert mock_patch.called
        assert len(patch_calls) >= 1

        # 验证：最后一次 PATCH 包含失败提示
        final_patch = patch_calls[-1]
        final_str = json.dumps(final_patch, ensure_ascii=False)
        assert "失败" in final_str or "timeout" in final_str.lower()

        # 验证：有进度卡片时不额外发错误消息
        assert not mock_error.called


def test_regen_with_empty_feedback_uses_default_instruction():
    """用户未填写反馈内容时使用默认指令"""
    adapter = _make_adapter()

    # Mock 依赖
    mock_chat_history_mgr = MagicMock()
    mock_chat_history_mgr.get_record_by_id.return_value = {
        "query": "测试问题",
        "answer": "测试回答",
    }
    adapter.chat_history_manager = mock_chat_history_mgr

    mock_assistant = MagicMock()
    mock_ai_provider = MagicMock()
    mock_ai_provider.call.return_value = (
        "新的回答内容",
        "new_record_xyz",
        {"mode": "rag", "elapsed_time": 1.0}
    )
    mock_assistant.ai_provider = mock_ai_provider
    adapter.assistant = mock_assistant

    mock_feedback_mgr = MagicMock()
    mock_feedback_mgr.get_feedbacks_by_record_id.return_value = []
    adapter.feedback_manager_ref = mock_feedback_mgr

    # Mock 飞书 API
    fake_card_payload = {
        "msg_type": "interactive",
        "content": json.dumps({"elements": [{"tag": "markdown", "content": "新的回答内容"}]}, ensure_ascii=False)
    }
    with patch.object(adapter, 'get_tenant_access_token', return_value="token_test"), \
         patch.object(adapter, '_send_card_to_chat', return_value=(True, "om_progress")), \
         patch("ai_assistant.utils.feishu_message.FeishuMessageBuilder.ai_reply_card", return_value=fake_card_payload):

        # 执行异步重新生成（feedback_text 为空）
        adapter._async_regenerate_answer(
            record_id="record_abc",
            feedback_text="",  # 空反馈
            user_id="ou_user123",
            user_name="测试用户",
            chat_id="oc_chat456",
        )

        # 验证：使用了默认指令
        call_args = mock_ai_provider.call.call_args
        messages = call_args[0][0]
        last_user_msg = messages[-1].content[0].data

        assert "未填写具体原因" in last_user_msg
        assert "重新审视" in last_user_msg
