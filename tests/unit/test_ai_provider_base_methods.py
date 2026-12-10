"""
AIProvider 基类方法签名与返回值正确性测试

覆盖：
1. _call_relevance_subcall 签名必须接受 model 参数（call() 会传递）
2. classify_prompt_safety 返回值必须使用正确的 PromptSafetyResult 构造参数
"""

from typing import List
from ai_assistant.core.ai_provider import AIProvider
from ai_assistant.core.models import Message


class MinimalProvider(AIProvider):
    """最小子类：只实现必须的抽象方法，不覆盖被测的两个基类方法。"""

    def _send_with_context(self, messages: List[Message], doc_context: str, session_id=None) -> str:
        return "test"

    def check_health(self) -> bool:
        return True


def test_call_relevance_subcall_accepts_model_parameter():
    """
    基类 _call_relevance_subcall 必须接受 model 参数。

    call() 会传 model=getattr(self, 'secondary_model', None)，
    没有覆盖这个方法的 Provider 在历史关联时会因 TypeError 失败。
    """
    provider = MinimalProvider()
    result = provider._call_relevance_subcall(
        system_prompt="test",
        messages=[{"role": "user", "content": "test"}],
        model="test-model",  # call() 传这个参数，基类必须接受
    )
    # 基类返回空关联 JSON，不抛 TypeError 就通过
    assert '"related"' in result or result == '{"related": []}'


def test_classify_prompt_safety_uses_correct_constructor():
    """
    基类 classify_prompt_safety 返回的 PromptSafetyResult 必须用正确的构造参数。

    原实现用了 attack=（不存在），应该是 is_attack=。
    """
    provider = MinimalProvider()
    result = provider.classify_prompt_safety("test query")
    # 能访问 is_attack 字段就证明构造参数正确
    assert hasattr(result, "is_attack")
    assert result.is_attack is False  # 基类 fail-open
    assert result.attack_type == "none"
