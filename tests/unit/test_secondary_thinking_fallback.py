"""
二级模型回退请求 thinking 适配防回归（核心能力）。

复现步骤（现场 2026-12-21 15:50:58, request_id=c0c41ec5b475）：
  1. Agentic 模式（请求带 tools）主模型 claude-sonnet-5-5 超时（APITimeoutError）
  2. 回退 deepseek-flash（https://api.deepseek.com/anthropic）
  3. DeepSeek Anthropic 兼容端点默认开启 thinking；带 tools 时要求历史 assistant 的
     thinking 块原样回传，主模型历史里没有这些块 → 立即 400：
     "The `content[].thinking` in the thinking mode must be passed back to the API."
  4. 重试仍 400，最终以主模型超时错误结束，用户拿到失败结果
要求：
  - 带 tools 的回退请求（含熔断期直连二级）必须显式 thinking={"type": "disabled"}
  - 主模型请求保持原样（不注入 thinking 参数），原始 api_kwargs 不被修改
  - disable_thinking=false 时按配置不做注入
"""

import copy
import sys
import time
import types
from unittest.mock import MagicMock

import pytest

try:
    import anthropic  # noqa: F401
except ImportError:
    sys.modules['anthropic'] = MagicMock()
    sys.modules['anthropic.types'] = MagicMock()

import ai_assistant.providers.anthropic_provider as ap  # noqa: E402
from ai_assistant.providers.anthropic_provider import AnthropicProvider  # noqa: E402

_DEEPSEEK_THINKING_ERROR = (
    "Error code: 400 - {'error': {'type': 'invalid_request_error', "
    "'message': 'The `content[].thinking` in the thinking mode must be passed back to the API.'}}"
)
_TOOLS = [{
    "name": "search_code",
    "description": "search",
    "input_schema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
}]


@pytest.fixture
def real_exc(monkeypatch: pytest.MonkeyPatch) -> types.SimpleNamespace:
    names = ("APITimeoutError", "APIConnectionError", "APIStatusError")
    for name in names:
        exc = getattr(ap.anthropic, name, None)
        if not (isinstance(exc, type) and issubclass(exc, BaseException)):
            monkeypatch.setattr(ap.anthropic, name, type(name, (Exception,), {}), raising=False)
    return types.SimpleNamespace(**{n: getattr(ap.anthropic, n) for n in names})


def _make_timeout(exc_cls: type) -> Exception:
    try:
        return exc_cls(request=MagicMock())
    except TypeError:
        return exc_cls("timeout")


def _make_status_error(exc_cls: type, message: str, status_code: int) -> Exception:
    try:
        err = exc_cls(message, response=MagicMock(), body={})
    except TypeError:
        err = exc_cls(message)
    err.status_code = status_code
    return err


def _provider(**secondary_overrides) -> AnthropicProvider:
    secondary_config = {
        "model": "deepseek-flash",
        "base_url": "https://api.deepseek.com/anthropic",
        "timeout": 30,
    }
    secondary_config.update(secondary_overrides)
    p = AnthropicProvider(
        model="claude-sonnet-5-5",
        api_key="test-key",
        base_url="https://gateway.example",
        timeout=90,
        secondary_config=secondary_config,
    )
    p.client = MagicMock(name="primary_client")
    p.secondary_client = MagicMock(name="secondary_client")
    return p


def _tool_history_messages():
    """主模型已完成一轮工具调用后的历史：assistant(tool_use) 无 thinking 块。"""
    return [
        {"role": "user", "content": [{"type": "text", "text": "帮我看下这个报错"}]},
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "toolu_01", "name": "search_code", "input": {"query": "NPE"}},
        ]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_01", "content": "搜索结果"},
        ]},
    ]


def _deepseek_400_if_thinking_required(kwargs: dict, exc_cls: type) -> None:
    """模拟 DeepSeek Anthropic 端点：带 tools + 历史 assistant 无 thinking 且未关闭 thinking → 400。"""
    if not kwargs.get("tools"):
        return
    thinking = kwargs.get("thinking")
    if isinstance(thinking, dict) and thinking.get("type") == "disabled":
        return
    for msg in kwargs.get("messages") or []:
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        blocks = [b for b in (msg.get("content") or []) if isinstance(b, dict)]
        has_tool_use = any(b.get("type") == "tool_use" for b in blocks)
        has_thinking = any(b.get("type") == "thinking" for b in blocks)
        if has_tool_use and not has_thinking:
            raise _make_status_error(exc_cls, _DEEPSEEK_THINKING_ERROR, 400)


def test_fallback_to_deepseek_disables_thinking_for_tool_request(
    real_exc: types.SimpleNamespace,
) -> None:
    """主模型超时回退 deepseek-flash：回退请求关闭 thinking 后不再 400，主模型请求不变。"""
    p = _provider()
    primary_client, secondary_client = p.client, p.secondary_client
    primary_client.messages.create.side_effect = _make_timeout(real_exc.APITimeoutError)

    messages = _tool_history_messages()
    snapshot = copy.deepcopy(messages)
    ok = MagicMock(stop_reason="end_turn", content=[])
    sec_create = secondary_client.with_options.return_value.messages.create

    def _sec_create(**kwargs):
        _deepseek_400_if_thinking_required(kwargs, real_exc.APIStatusError)
        return ok

    sec_create.side_effect = _sec_create

    response, error = p._call_with_retry(
        mode="Agentic", model=p.model, max_tokens=4096, system="s",
        messages=messages, tools=_TOOLS,
    )

    assert error is None and response is ok
    assert primary_client.messages.create.call_count == 1
    assert "thinking" not in primary_client.messages.create.call_args.kwargs, (
        "主模型请求不应被注入 thinking 参数"
    )
    # 回退请求：关闭 thinking 且携带 tools，DeepSeek 模拟端点不再 400
    assert sec_create.call_count == 1
    sec_kwargs = sec_create.call_args.kwargs
    assert sec_kwargs["model"] == "deepseek-flash"
    assert sec_kwargs["thinking"] == {"type": "disabled"}
    assert sec_kwargs["tools"] == _TOOLS
    # 回退清理不得改动主模型后续轮次还要用的 messages
    assert messages == snapshot


def test_circuit_open_direct_secondary_disables_thinking(
    real_exc: types.SimpleNamespace,
) -> None:
    """熔断期直连二级模型同样走 thinking 适配（否则熔断后每条 tool 请求都会 400）。"""
    p = _provider()
    p._cb_failures = p._cb_threshold
    p._cb_open_until = time.time() + 60
    ok = MagicMock(stop_reason="end_turn", content=[])
    sec_create = p.secondary_client.with_options.return_value.messages.create
    sec_create.side_effect = lambda **kwargs: (
        _deepseek_400_if_thinking_required(kwargs, real_exc.APIStatusError) or ok
    )

    response, error = p._call_with_retry(
        mode="Agentic", model=p.model, max_tokens=4096, system="s",
        messages=_tool_history_messages(), tools=_TOOLS,
    )

    assert error is None and response is ok
    assert p.client.messages.create.call_count == 0
    assert sec_create.call_args.kwargs["thinking"] == {"type": "disabled"}


def test_disable_thinking_false_honored_from_config(
    real_exc: types.SimpleNamespace,
) -> None:
    """配置 disable_thinking=false 时不做注入（给不支持 thinking 参数的兼容端点用）。"""
    p = _provider(disable_thinking=False)
    p.client.messages.create.side_effect = _make_timeout(real_exc.APITimeoutError)
    ok = MagicMock(stop_reason="end_turn", content=[])
    sec_create = p.secondary_client.with_options.return_value.messages.create
    sec_create.return_value = ok

    response, error = p._call_with_retry(
        mode="Agentic", model=p.model, max_tokens=4096, system="s",
        messages=_tool_history_messages(), tools=_TOOLS,
    )

    assert error is None and response is ok
    assert "thinking" not in sec_create.call_args.kwargs
