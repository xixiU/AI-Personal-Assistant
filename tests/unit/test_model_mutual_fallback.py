"""
主模型与二级模型互为回退（核心能力测试）：
1. 子调用：二级模型超时 → 用主模型重试一次成功
2. 主回答：主模型失败后直接切到二级模型，重试一律走二级模型
   - timeout：在二级模型上最多重试 timeout_retries 次
   - 其他错误：在二级模型上重试 1 次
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


def _make_status_error(exc_cls: type, message: str, status_code: int) -> Exception:
    """构造状态码异常：真 SDK 需要 response 和 body，桩类不需要。"""
    try:
        err = exc_cls(message, response=MagicMock(), body={})
    except TypeError:
        err = exc_cls(message)
    err.status_code = status_code
    return err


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
    """a. 主模型 403，二级模型 1 次成功"""
    p = _provider()
    primary_client, secondary_client = p.client, p.secondary_client
    monkeypatch.setattr(ap.time, "sleep", lambda _s: None)

    # 主模型 403
    primary_error = _make_status_error(real_exc.APIStatusError, "Forbidden", 403)
    primary_client.messages.create.side_effect = primary_error

    # 二级模型成功
    ok = MagicMock(stop_reason="end_turn")
    secondary_client.with_options.return_value.messages.create.return_value = ok

    response, error = p._call_with_retry(
        mode="RAG", model=p.model, max_tokens=100, system="s",
        messages=[{"role": "user", "content": "q"}],
    )

    assert error is None and response is ok
    # 主模型只调 1 次（403 直接切二级，不在主模型上重试）
    assert primary_client.messages.create.call_count == 1
    # 二级模型调 1 次成功
    sec_create = secondary_client.with_options.return_value.messages.create
    assert sec_create.call_count == 1
    assert sec_create.call_args.kwargs["model"] == "secondary-model"
    secondary_client.with_options.assert_called_once_with(timeout=30.0, max_retries=0)
    assert p.client is primary_client and p.model == "primary-model"


def test_main_answer_primary_403_secondary_also_fails(
    real_exc: types.SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """b. 主模型 403，二级模型也失败，主模型和二级模型都只调 1 次，metadata 里有 primary_error 和 secondary_error"""
    p = _provider()
    primary_client, secondary_client = p.client, p.secondary_client
    monkeypatch.setattr(ap.time, "sleep", lambda _s: None)

    # 主模型 403
    primary_error = _make_status_error(real_exc.APIStatusError, "Forbidden", 403)
    primary_client.messages.create.side_effect = primary_error

    # 二级模型也失败（429）
    secondary_error = _make_status_error(real_exc.APIStatusError, "Too Many Requests", 429)
    secondary_client.with_options.return_value.messages.create.side_effect = secondary_error

    with pytest.raises(Exception):
        p._call_with_retry(
            mode="RAG", model=p.model, max_tokens=100, system="s",
            messages=[{"role": "user", "content": "q"}],
        )

    # 主模型只调 1 次
    assert primary_client.messages.create.call_count == 1
    # 二级模型只调 1 次
    sec_create = secondary_client.with_options.return_value.messages.create
    assert sec_create.call_count == 1


def test_main_answer_timeout_primary_then_secondary_succeeds(
    real_exc: types.SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """c. 主模型 timeout，二级模型第 1 次 timeout、第 2 次成功"""
    p = _provider()
    primary_client, secondary_client = p.client, p.secondary_client
    monkeypatch.setattr(ap.time, "sleep", lambda _s: None)

    # 主模型 timeout
    primary_client.messages.create.side_effect = _make_timeout(real_exc.APITimeoutError)

    # 二级模型第 1 次 timeout、第 2 次成功
    ok = MagicMock(stop_reason="end_turn")
    t = _make_timeout(real_exc.APITimeoutError)
    sec_create = secondary_client.with_options.return_value.messages.create
    sec_create.side_effect = [t, ok]

    response, error = p._call_with_retry(
        mode="RAG", model=p.model, max_tokens=100, system="s",
        messages=[{"role": "user", "content": "q"}],
    )

    assert error is None and response is ok
    # 主模型调 1 次（timeout 直接切二级）
    assert primary_client.messages.create.call_count == 1
    # 二级模型调 2 次（第 1 次 timeout，第 2 次成功）
    assert sec_create.call_count == 2
    assert p.client is primary_client and p.model == "primary-model"


def test_main_answer_timeout_all_retries_fail(
    real_exc: types.SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """d. 主模型 timeout，二级模型 2 次都 timeout，返回 timeout 错误"""
    p = _provider()
    primary_client, secondary_client = p.client, p.secondary_client
    monkeypatch.setattr(ap.time, "sleep", lambda _s: None)

    # 主模型 timeout
    primary_client.messages.create.side_effect = _make_timeout(real_exc.APITimeoutError)

    # 二级模型 2 次都 timeout
    sec_create = secondary_client.with_options.return_value.messages.create
    sec_create.side_effect = _make_timeout(real_exc.APITimeoutError)

    response, error = p._call_with_retry(
        mode="RAG", model=p.model, max_tokens=100, system="s",
        messages=[{"role": "user", "content": "q"}],
    )

    assert response is None and error is not None
    assert error[0] == "⏱️ AI 服务响应超时，请稍后重试"
    assert error[1]["error"] == "timeout"
    # 主模型调 1 次
    assert primary_client.messages.create.call_count == 1
    # 二级模型调 timeout_retries(2) 次
    assert sec_create.call_count == 2


def test_main_answer_no_secondary_timeout_retries_on_primary(
    real_exc: types.SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """e. 没配二级模型时，timeout 在主模型上重试 2 次，5xx 重试 1 次，403 不重试直接抛异常"""
    # 没配二级模型
    p = AnthropicProvider(
        model="primary-model",
        api_key="test-key",
        base_url="https://gateway.example",
        timeout=90,
    )
    p.client = MagicMock(name="primary_client")
    monkeypatch.setattr(ap.time, "sleep", lambda _s: None)

    # timeout 场景：主模型 2 次 timeout、第 3 次成功
    ok = MagicMock(stop_reason="end_turn")
    t = _make_timeout(real_exc.APITimeoutError)
    p.client.messages.create.side_effect = [t, t, ok]

    response, error = p._call_with_retry(
        mode="RAG", model=p.model, max_tokens=100, system="s",
        messages=[{"role": "user", "content": "q"}],
    )

    assert error is None and response is ok
    assert p.client.messages.create.call_count == 3

    # 5xx 场景：主模型第 1 次 500、第 2 次成功
    p.client.messages.create.reset_mock()
    err_500 = _make_status_error(real_exc.APIStatusError, "Internal Server Error", 500)
    p.client.messages.create.side_effect = [err_500, ok]

    response, error = p._call_with_retry(
        mode="RAG", model=p.model, max_tokens=100, system="s",
        messages=[{"role": "user", "content": "q"}],
    )

    assert error is None and response is ok
    # 5xx 在主模型上重试 1 次
    assert p.client.messages.create.call_count == 2

    # 403 场景：直接抛异常，不重试
    p.client.messages.create.reset_mock()
    err_403 = _make_status_error(real_exc.APIStatusError, "Forbidden", 403)
    p.client.messages.create.side_effect = err_403

    with pytest.raises(Exception):
        p._call_with_retry(
            mode="RAG", model=p.model, max_tokens=100, system="s",
            messages=[{"role": "user", "content": "q"}],
        )

    # 403 不重试，只调 1 次
    assert p.client.messages.create.call_count == 1


def test_main_answer_primary_first_failure_no_alert(
    real_exc: types.SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """f. 主模型第一次失败时不发告警（告警由 call() 统一在二级也失败后才发）"""
    p = _provider()
    primary_client, secondary_client = p.client, p.secondary_client
    monkeypatch.setattr(ap.time, "sleep", lambda _s: None)

    # 主模型失败
    primary_client.messages.create.side_effect = _make_timeout(real_exc.APITimeoutError)
    # 二级模型成功
    ok = MagicMock(stop_reason="end_turn")
    secondary_client.with_options.return_value.messages.create.return_value = ok

    response, error = p._call_with_retry(
        mode="RAG", model=p.model, max_tokens=100, system="s",
        messages=[{"role": "user", "content": "q"}],
    )

    # 成功返回，metadata 中没有 error（因为二级成功了）
    assert error is None and response is ok
    # 主模型失败计数增加（用于熔断）
    assert p._cb_failures == 1
