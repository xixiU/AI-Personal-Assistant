"""
近期历史关联：走真实 AIProvider.call() 链路的测试

覆盖：
1. 判定相关 → 历史以 user/assistant 轮次注入（多段回答完整、无 system、严格交替）、
   回复带标注、入库的 answer 不带标注、不修改调用方传入的列表
2. 候选为空时不发判定子调用
3. Anthropic / OpenAI 两个 provider 的判定子调用参数
"""

import sys
from datetime import datetime
from typing import Any, Dict, List
from unittest.mock import MagicMock, Mock, patch

import pytest

from ai_assistant.core.ai_provider import AIProvider, Content, Message

MULTI_PARAGRAPH_ANSWER = "第一段：检查数据库连接。\n\n第二段：确认 Nginx 配置。\n\n第三段：重启服务。"


class FakeProvider(AIProvider):
    """只替换底层发送和判定子调用，call() 走真实代码"""

    def __init__(self, relevance_reply: str = '{"related": [1]}'):
        super().__init__()
        self.sent_messages: List[Message] = []
        self.subcall_args: List[Dict[str, Any]] = []
        self.relevance_reply = relevance_reply

    def send_message(self, messages, session_id=None):
        self.sent_messages = messages
        return "本次回答", {"mode": "rag"}

    def _send_with_context(self, messages, doc_context, session_id=None):
        return "unused"

    def check_health(self):
        return True

    def _call_relevance_subcall(self, system_prompt, messages, prefill):
        self.subcall_args.append({"system_prompt": system_prompt, "messages": messages, "prefill": prefill})
        return self.relevance_reply


def _text(msg: Message) -> str:
    return "".join(c.data for c in msg.content if c.type == "text")


@pytest.fixture
def wiring():
    """注入近期历史关联器和 chat_history mock，测试后还原类级依赖"""
    old_rel, old_hist = AIProvider._recent_history_relevance, AIProvider._chat_history
    relevance = Mock()
    relevance.time_window_minutes = 30
    relevance.max_inject_chars = 2000
    relevance.get_recent_candidates = Mock(return_value=[{
        "query": "智慧法庭部署后页面打不开",
        "answer": MULTI_PARAGRAPH_ANSWER,
        "timestamp": "2026-12-07 10:00:00",
        "context_key": "ctx_old",
        "chain_info": {"message_id": "m_old"},
    }])
    history = Mock()
    history.save = Mock(return_value="rec_1")
    AIProvider.set_recent_history_relevance(relevance)
    AIProvider.set_chat_history(history)
    yield relevance, history
    AIProvider._recent_history_relevance, AIProvider._chat_history = old_rel, old_hist


def _call(provider: FakeProvider, messages: List[Message]):
    with patch("ai_assistant.utils.prompt_guard.guard_check", return_value=None):
        return provider.call(
            messages, session_id="chat_1", source="feishu",
            user_id="u1", user_name="张三", context_key="ctx_new",
        )


def test_related_history_injected_and_labeled(wiring):
    _, history = wiring
    provider = FakeProvider()
    original = [Message(role="user", content=[Content(type="text", data="那个页面还是打不开")],
                        timestamp=datetime.now())]

    reply, _, _ = _call(provider, original)

    # 判定子调用确实发出，且带上了当前问题
    assert len(provider.subcall_args) == 1
    assert "那个页面还是打不开" in provider.subcall_args[0]["messages"][0]["content"]

    sent = provider.sent_messages
    roles = [m.role for m in sent]
    assert roles == ["user", "assistant", "user"]  # 严格交替，无 system
    assert "智慧法庭部署后页面打不开" in _text(sent[0])
    assert _text(sent[1]) == MULTI_PARAGRAPH_ANSWER  # 多段回答完整注入
    assert _text(sent[2]) == "那个页面还是打不开"  # 当前消息原样在最后
    assert len(original) == 1  # 不修改调用方的列表

    assert "📎 已关联您的历史提问" in reply and "10:00" in reply
    assert history.save.call_args.kwargs["answer"] == "本次回答"  # 入库不带标注


def test_unrelated_history_not_injected(wiring):
    _, history = wiring
    provider = FakeProvider(relevance_reply='{"related": []}')
    msgs = [Message(role="user", content=[Content(type="text", data="Redis 是什么")], timestamp=datetime.now())]

    reply, _, _ = _call(provider, msgs)

    assert [m.role for m in provider.sent_messages] == ["user"]
    assert "📎" not in reply


def test_no_subcall_when_no_candidates(wiring):
    relevance, _ = wiring
    relevance.get_recent_candidates.return_value = []
    provider = FakeProvider()
    msgs = [Message(role="user", content=[Content(type="text", data="你好")], timestamp=datetime.now())]

    _call(provider, msgs)

    assert provider.subcall_args == []


def test_anthropic_relevance_subcall_args():
    """Anthropic 复用 _call_subcall，必填参数齐全；本机未装 anthropic 时用 MagicMock 占位"""
    with patch.dict(sys.modules, {"anthropic": sys.modules.get("anthropic") or MagicMock()}):
        from ai_assistant.providers.anthropic_provider import AnthropicProvider

        provider = AnthropicProvider.__new__(AnthropicProvider)
        with patch.object(AnthropicProvider, "_call_subcall", autospec=True, return_value='{"related": [1]}') as sub:
            out = provider._call_relevance_subcall(system_prompt="sys", messages=[{"role": "user", "content": "x"}],
                                                   prefill='{"related":')
        assert out == '{"related": [1]}'
        kwargs = sub.call_args.kwargs
        assert kwargs["subcall"] == "recent_history_relevance"
        assert kwargs["max_tokens"] > 0
        assert kwargs["prefill"] == '{"related":'


def test_openai_relevance_subcall_drops_prefill_and_joins():
    """OpenAI 兼容接口不发 prefill，返回值拼回 prefill 后能被解析"""
    from ai_assistant.core.recent_history_relevance import RecentHistoryRelevance
    from ai_assistant.providers.openai_provider import OpenAIProvider

    provider = OpenAIProvider.__new__(OpenAIProvider)
    provider.api_key = "k"
    provider.model = "m"
    provider.base_url = "http://gateway.local"
    resp = Mock()
    resp.json.return_value = {"choices": [{"message": {"content": '{"related": [2]}'}}]}
    with patch("ai_assistant.providers.openai_provider.requests.post", return_value=resp) as post:
        out = provider._call_relevance_subcall(
            system_prompt="sys",
            messages=[{"role": "user", "content": "x"}, {"role": "assistant", "content": '{"related":'}],
            prefill='{"related":',
        )
    sent = post.call_args.kwargs["json"]["messages"]
    assert [m["role"] for m in sent] == ["system", "user"]
    assert post.call_args.args[0].startswith("http://gateway.local")
    assert RecentHistoryRelevance.parse_relevant_indices(out, max_index=3) == [2]
