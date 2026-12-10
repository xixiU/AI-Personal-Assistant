"""
主模型与二级模型互为回退（核心能力，各 1 条）：
1. 子调用：二级模型超时 → 用主模型重试一次成功
2. 主回答：主模型超时 → 用二级模型重试一次成功
两条都断言不修改共享的 self.client / self.model，且每次调用关闭 SDK 自动重试。
"""

import sys
import types
from unittest.mock import MagicMock

import pytest

try:
    import anthropic  # noqa: F401
except ImportError:
    sys.modules['anthropic'] = MagicMock()
    sys.modules['anthropic.types'] = MagicMock()

import ai_assistant.providers.anthropic_provider as ap
from ai_assistant.providers.anthropic_provider import AnthropicProvider


@pytest.fixture
def real_exc(monkeypatch: pytest.MonkeyPatch) -> types.SimpleNamespace:
    """桩环境下把 anthropic 异常补成真异常类（except 子句求值需要真类）。"""
    names = ("APITimeoutError", "APIConnectionError", "APIStatusError")
    for name in names:
        exc = getattr(ap.anthropic, name, None)
        if not (isinstance(exc, type) and issubclass(exc, BaseException)):
            monkeypatch.setattr(ap.anthropic, name, type(name, (Exception,), {}), raising=False)
    return types.SimpleNamespace(**{n: getattr(ap.anthropic, n) for n in names})


def _make_timeout(exc_cls: type) -> Exception:
    """构造超时异常：真 SDK 的 APITimeoutError 需要 request 参数，桩类不需要。"""
    try:
        return exc_cls(request=MagicMock())
    except TypeError:
        return exc_cls("timeout")


def _provider() -> AnthropicProvider:
    p = AnthropicProvider(
        model="primary-model",
        api_key="test-key",
        base_url="https://gateway.example",
        timeout=90,
        secondary_config={"model": "secondary-model", "base_url": "https://sec.example", "timeout": 30},
    )
    p.client = MagicMock(name="primary_client")
    p.secondary_client = MagicMock(name="secondary_client")
    return p


class _Text:
    def __init__(self, text: str) -> None:
        self.text = text


def test_subcall_secondary_fails_falls_back_to_primary(real_exc: types.SimpleNamespace) -> None:
    p = _provider()
    primary_client, secondary_client = p.client, p.secondary_client

    secondary_client.with_options.return_value.messages.create.side_effect = _make_timeout(real_exc.APITimeoutError)
    ok = MagicMock(content=[_Text('{"valid": true}')])
    primary_client.with_options.return_value.messages.create.return_value = ok

    text = p._call_subcall(
        system_prompt="s", messages=[{"role": "user", "content": "q"}],
        max_tokens=50, subcall="rag_answer_quality", model=p.secondary_model,
    )

    assert text == '{"valid": true}'
    # 先二级（短超时）、再主模型（主模型 timeout），都关闭 SDK 自动重试
    secondary_client.with_options.assert_called_once_with(timeout=p.subcall_timeout, max_retries=0)
    primary_client.with_options.assert_called_once_with(timeout=90.0, max_retries=0)
    assert primary_client.with_options.return_value.messages.create.call_args.kwargs["model"] == "primary-model"
    # 共享单例未被改动
    assert p.client is primary_client and p.model == "primary-model"


def test_main_answer_primary_fails_falls_back_to_secondary(
    real_exc: types.SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = _provider()
    primary_client, secondary_client = p.client, p.secondary_client
    monkeypatch.setattr(ap.time, "sleep", lambda _s: None)

    primary_client.messages.create.side_effect = _make_timeout(real_exc.APITimeoutError)
    ok = MagicMock(stop_reason="end_turn")
    secondary_client.with_options.return_value.messages.create.return_value = ok

    response, error = p._call_with_retry(
        mode="RAG", model=p.model, max_tokens=100, system="s",
        messages=[{"role": "user", "content": "q"}],
    )

    assert error is None and response is ok
    # 主模型只调 1 次（不再主模型自重试），二级只调 1 次，且用二级模型名
    assert primary_client.messages.create.call_count == 1
    sec_create = secondary_client.with_options.return_value.messages.create
    assert sec_create.call_count == 1
    assert sec_create.call_args.kwargs["model"] == "secondary-model"
    secondary_client.with_options.assert_called_once_with(timeout=30.0, max_retries=0)
    assert p.client is primary_client and p.model == "primary-model"
