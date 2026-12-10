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
    provider.client.with_options.return_value = provider.client  # _subcall_once 经 with_options 取局部 client
    # 首块是思考块（无 .text），第二块才是判定 JSON
    provider.client.messages.create = MagicMock(
        return_value=MockResponse([MockThinkingBlock(), MockTextBlock('{"valid": false}')])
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
    provider.client.with_options.return_value = provider.client  # _subcall_once 经 with_options 取局部 client
    provider.client.messages.create = capture_create

    # 触发子调用
    result = provider._call_subcall(
        system_prompt="test",
        messages=[{"role": "user", "content": "test"}],
        max_tokens=100,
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


# 现场回答原文（request_id=fd20928aa6f6，2026-12-10 13:41）：LLM 评估误判 valid=True
_FIELD_UNCERTAIN_ANSWER = (
    "我无法确定。我不了解'一张网'里 cvts 是什么组件，也没有它的公开资料。"
    "从命名看，cvts 可能是一个文档转换服务，生成 doc 和 PDF 可能分别由它和 LibreOffice 完成，"
    "但这只是推测，需要在你们的环境里核实。\n"
    "建议：\n1. 在代码和配置里搜索 cvts、soffice、libreoffice 等关键字；\n"
    "2. 查看开庭笔录回传相关服务的日志，确认转换调用链。\n"
    "如果你能提供相关代码片段、配置或日志，我可以帮你判断具体由哪个组件完成转换。"
)


def test_quality_eval_uncertain_answer_falls_back_even_if_llm_says_valid():
    """
    防回归（fd20928aa6f6）：回答以"无法确定/只是推测/需在环境核实/请提供代码片段"为主，
    即使 LLM 评估返回 valid=true，也必须判定为质量不足并降级。

    红灯：修复前规则预判不存在、提示词漏判，返回 False。
    """
    provider = AnthropicProvider(
        model="claude-sonnet-5-5",
        api_key="test-key",
        base_url="https://api.anthropic.com"
    )

    # 复现现场：LLM 评估误判为有效
    with patch.object(provider, '_call_subcall', return_value='{"valid": true}'):
        result = provider._should_fallback_to_operations(
            user_question="开庭笔录回传到一张网，会生成doc文档和PDF文档。那么这个文档是由cvts和libreoffice完成完成转换吗？",
            ai_answer=_FIELD_UNCERTAIN_ANSWER,
            doc_count=1
        )

    assert result is True, "无法确定/推测/请提供代码类回答必须降级到代码排查"


def test_quality_eval_complete_answer_with_contact_tail_not_misjudged():
    """
    防误伤：回答完整给出了方案，只在末尾附一句"如有疑问请联系"，不应被规则预判命中。
    """
    provider = AnthropicProvider(
        model="claude-sonnet-5-5",
        api_key="test-key",
        base_url="https://api.anthropic.com"
    )

    complete_answer = (
        "根据《庭审系统部署手册》，开庭笔录回传一张网时，doc 文档由笔录服务直接生成，"
        "PDF 由转换服务调用 LibreOffice（soffice --headless --convert-to pdf）完成。\n"
        "配置项位于 application.yml 的 convert.office.path，需指向 soffice 可执行文件。\n"
        "验证方法：查看转换服务日志中的 convert success 记录。\n"
        "如有疑问请联系实施负责人。"
    )

    with patch.object(provider, '_call_subcall', return_value='{"valid": true}'):
        result = provider._should_fallback_to_operations(
            user_question="开庭笔录回传一张网的 PDF 是谁转换的？",
            ai_answer=complete_answer,
            doc_count=1
        )

    assert result is False, "完整回答末尾附联系方式不应被判为质量不足"
