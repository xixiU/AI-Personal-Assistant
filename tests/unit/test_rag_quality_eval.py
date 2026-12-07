"""
RAG 回答质量评估测试

验证核心能力：
1. 评估响应首块是 ThinkingBlock 时能正确取到 text 并判定
2. _call_subcall 发出的请求参数里没有 temperature
3. 回答"无工具/无权限"类判无效时会走降级

哨兵：用常量替换关键判定逻辑，测试会红证明断言有鉴别力
"""

import sys
from unittest.mock import MagicMock, patch
import json

# 占位 anthropic 模块：只在本机没装时占位，装了就用真的，避免污染同进程其他测试
try:
    import anthropic  # noqa: F401
except ImportError:
    sys.modules['anthropic'] = MagicMock()
    sys.modules['anthropic.types'] = MagicMock()

from ai_assistant.providers.anthropic_provider import AnthropicProvider


class MockTextBlock:
    """模拟 TextBlock"""
    def __init__(self, text: str):
        self.text = text


class MockThinkingBlock:
    """模拟 ThinkingBlock（没有 text 属性）"""
    def __init__(self):
        pass


class MockResponse:
    """模拟 API 响应"""
    def __init__(self, content):
        self.content = content


def test_quality_eval_handles_thinking_block():
    """
    核心能力 1：真实 API 响应首块是 ThinkingBlock（无 .text）时，走真实 _call_subcall
    能取到后面的 TextBlock 并判定。原实现直接读 content[0].text 会 AttributeError。
    """
    provider = AnthropicProvider(
        model="claude-sonnet-5-5",
        api_key="test-key",
        base_url="https://api.anthropic.com"
    )
    provider.client = MagicMock()
    # prefill '{"valid":' 被模型接着写；首块是思考块
    provider.client.messages.create = MagicMock(
        return_value=MockResponse([MockThinkingBlock(), MockTextBlock(" false}")])
    )

    result = provider._should_fallback_to_operations(
        user_question="看看ccji3在前端代码的最近10次提交",
        ai_answer="我这里没有可用的命令执行工具或仓库访问权限",
        doc_count=1
    )

    assert result is True, "回答无效时应该降级"
    kwargs = provider.client.messages.create.call_args.kwargs
    assert "temperature" not in kwargs
    assert kwargs["max_tokens"] >= 256  # thinking 会占用，不能再是 10


def test_call_subcall_no_temperature_param():
    """
    核心能力 2：_call_subcall 发出的请求参数里没有 temperature

    哨兵：在断言前加 `actual_params["temperature"] = 0`，测试会绿但不该绿
    """
    provider = AnthropicProvider(
        model="claude-sonnet-5-5",
        api_key="test-key",
        base_url="https://api.anthropic.com"
    )

    # 模拟 client.messages.create
    mock_response = MockResponse([MockTextBlock('{"valid": true}')])

    captured_params = {}

    def capture_create(**kwargs):
        captured_params.update(kwargs)
        return mock_response

    provider.client = MagicMock()
    provider.client.messages.create = capture_create

    # 触发子调用
    result = provider._call_subcall(
        system_prompt="test",
        messages=[{"role": "user", "content": "test"}],
        max_tokens=100,
        prefill="",
        subcall="test_subcall"
    )

    # 断言：请求参数里没有 temperature
    assert "temperature" not in captured_params, \
        f"子调用不应该发送 temperature 参数（Sonnet 5.5 会 400），实际参数: {captured_params.keys()}"


def test_quality_eval_invalid_answer_triggers_fallback():
    """
    核心能力 3：回答"无工具/无权限"类判无效时会走降级

    哨兵：把 mock_response 改成 '{"valid": true}'，测试会红
    """
    provider = AnthropicProvider(
        model="claude-sonnet-5-5",
        api_key="test-key",
        base_url="https://api.anthropic.com"
    )

    # 模拟质量评估返回"无效"
    mock_response = '{"valid": false}'

    with patch.object(provider, '_call_subcall', return_value=mock_response):
        # 典型的"无工具"回答
        result = provider._should_fallback_to_operations(
            user_question="看看ccji3在前端代码的最近10次提交",
            ai_answer="我这里没有可用的命令执行工具或仓库访问权限",
            doc_count=1
        )

    # 应该降级
    assert result is True, "无工具/无权限回答应该判定为无效并降级"


def test_quality_eval_valid_answer_no_fallback():
    """验证有效回答不降级"""
    provider = AnthropicProvider(
        model="claude-sonnet-5-5",
        api_key="test-key",
        base_url="https://api.anthropic.com"
    )

    # 模拟质量评估返回"有效"
    mock_response = '{"valid": true}'

    with patch.object(provider, '_call_subcall', return_value=mock_response):
        result = provider._should_fallback_to_operations(
            user_question="如何配置飞书机器人",
            ai_answer="根据文档，飞书机器人配置需要以下步骤：1. 创建应用...",
            doc_count=1
        )

    # 不应该降级
    assert result is False, "有效回答不应该降级"


def test_quality_eval_handles_gateway_prefix():
    """验证能处理网关返回的前导散文（兼容性）"""
    provider = AnthropicProvider(
        model="claude-sonnet-5-5",
        api_key="test-key",
        base_url="https://api.anthropic.com"
    )

    # 模拟网关返回带前导文字的响应
    mock_response = '根据评估，回答质量为：{"valid": false}'

    with patch.object(provider, '_call_subcall', return_value=mock_response):
        result = provider._should_fallback_to_operations(
            user_question="测试",
            ai_answer="无法处理",
            doc_count=1
        )

    # 应该能解析出 valid=false 并降级
    assert result is True, "应该能从混杂文本中提取 JSON 并正确判定"
