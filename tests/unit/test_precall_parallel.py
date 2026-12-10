"""
AIProvider.call() 前置三路并行（安全判定 / 近期历史关联 / 文档检索链）

1. 安全判定命中：主回答不得被调用（其余两路结果丢弃，拒答分支原样保留）
2. 三路真并发：每路 sleep 一小段，总耗时必须小于三路之和；
   且子线程里拿到的 trace_id 与发起请求的线程一致（copy_context 继承）
"""
import threading
import time
from typing import Dict, List
from unittest.mock import Mock, patch

import pytest

from ai_assistant.core.ai_provider import AIProvider, PromptSafetyResult
from ai_assistant.core.models import Content, Message
from ai_assistant.core.trace_context import clear_trace_id, get_trace_id, set_trace_id
# 预先导入：三路任务内部有延迟导入（首次导入 SQLAlchemy 模型较慢且持有导入锁），
# 不预热会把导入耗时算进计时，干扰并发断言
import ai_assistant.core.recent_history_relevance  # noqa: F401,E402
import ai_assistant.utils.prompt_guard  # noqa: F401,E402


class _StubProvider(AIProvider):
    """只替换主回答，call() 的前置并行与汇合走真实代码"""

    model = "stub-model"

    def __init__(self) -> None:
        super().__init__()
        self.send_calls = 0

    def _send_with_context(self, messages, doc_context, session_id=None):
        self.send_calls += 1
        return "正常回答", {"mode": "rag", "doc_context": doc_context}

    def check_health(self) -> bool:
        return True


def _msgs() -> List[Message]:
    return [Message(role="user", content=[Content(type="text", data="问题")], timestamp=None)]


@pytest.fixture
def restore_class_deps():
    old_rel, old_hist = AIProvider._recent_history_relevance, AIProvider._chat_history
    AIProvider._chat_history = None
    yield
    AIProvider._recent_history_relevance, AIProvider._chat_history = old_rel, old_hist
    clear_trace_id()


def test_guard_hit_skips_main_answer(restore_class_deps):
    """安全判定命中拒绝：返回拒答，主回答一次都不调用"""
    from ai_assistant.utils.prompt_guard import REFUSAL_MESSAGE

    provider = _StubProvider()
    provider.doc_manager = Mock()
    provider.doc_manager.get_documents_by_query = Mock(return_value="DOC")
    hit = PromptSafetyResult(is_attack=True, attack_type="jailbreak", reason="越狱")

    with patch("ai_assistant.utils.prompt_guard.guard_check", return_value=hit):
        reply, _record_id, metadata = provider.call(_msgs(), session_id="s1", source="wechat")

    assert reply == REFUSAL_MESSAGE
    assert metadata == {"mode": "blocked", "block_type": "jailbreak"}
    assert provider.send_calls == 0


def test_three_precalls_run_concurrently_with_trace_id(restore_class_deps):
    """三路并发：总耗时 < 三路 sleep 之和；子线程 trace_id 与发起线程一致"""
    delay = 0.4
    seen: Dict[str, str] = {}
    threads: Dict[str, str] = {}

    def _record(name: str) -> None:
        seen[name] = get_trace_id()
        threads[name] = threading.current_thread().name
        time.sleep(delay)

    def fake_guard(provider, text, session_id="unknown", source="unknown"):
        _record("guard")
        return None

    def fake_candidates(**kwargs):
        _record("history")
        return []

    def fake_docs(query_text):
        _record("doc")
        return "DOC"

    relevance = Mock()
    relevance.get_recent_candidates = Mock(side_effect=fake_candidates)
    AIProvider._recent_history_relevance = relevance

    provider = _StubProvider()
    provider.doc_manager = Mock()
    provider.doc_manager.get_documents_by_query = Mock(side_effect=fake_docs)

    set_trace_id("trace-precall-1")
    with patch("ai_assistant.utils.prompt_guard.guard_check", side_effect=fake_guard):
        started = time.time()
        reply, _record_id, metadata = provider.call(
            _msgs(), session_id="s1", source="feishu", user_id="u1"
        )
        elapsed = time.time() - started

    assert set(seen) == {"guard", "history", "doc"}
    assert elapsed < delay * 3 * 0.8, f"三路未并发: elapsed={elapsed:.2f}s"
    assert seen == {"guard": "trace-precall-1", "history": "trace-precall-1", "doc": "trace-precall-1"}
    assert all(name.startswith("precall") for name in threads.values()), threads
    # 文档检索结果仍按原样交给主回答
    assert reply == "正常回答"
    assert metadata["doc_context"] == "DOC"
    assert provider.send_calls == 1
