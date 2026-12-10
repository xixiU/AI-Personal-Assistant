"""
图片兜底（模型/网关因图片返回 400 → 占位文本重试一次）回归测试

背景：原读图开关已删除，图片一律照常发送；只有上游明确因图片拒绝（400 /
invalid_request 且错误信息含 image 等关键字）时，_call_with_retry 才把图片
换成 IMAGE_UNSUPPORTED_PLACEHOLDER 重试一次。

复现步骤（兜底失效时的现象）：
  1. 接一个不支持读图的模型/网关
  2. 用户发一张截图 + 文字
  3. 兜底失效：上游返回 400 "image input not supported"，整条回复失败
     兜底生效：图片换成占位文本重试一次，正常回复
回归约束：
  a) 模型正常时图片必须照常发送（不能回退成默认不读图）
  b) 图片相关 400 → 替换占位文本，只重试 1 次
  c) 其他 400 不重试，原错误原样抛出
  d) 替换后仍失败只重试一次，不循环

用例直接调 _call_with_retry，mock client，不依赖网络。
"""
import copy
import sys
import types
from unittest.mock import Mock

import pytest

try:
    import anthropic  # noqa: F401
except ImportError:
    sys.modules.setdefault("anthropic", types.ModuleType("anthropic"))

from ai_assistant.providers import anthropic_provider as ap  # noqa: E402
from ai_assistant.providers.anthropic_provider import (  # noqa: E402
    IMAGE_UNSUPPORTED_PLACEHOLDER,
    AnthropicProvider,
    is_image_rejection_error,
)


@pytest.fixture(autouse=True)
def _isolate_sdk(monkeypatch):
    """
    各测试文件给 anthropic 挂的桩不一致（有的 APITimeoutError 与 APIStatusError
    同基类，有的是 MagicMock），会让 400 被超时分支误捕获。这里临时换成互相
    独立的异常类，用例结束自动撤掉；paramiko 同理只在缺失时临时挂桩。
    """
    A = ap.anthropic
    # 防回归：未安装 SDK 时空桩没有 Anthropic，provider 构造会直接 AttributeError；
    # 不能依赖其他测试文件留下的桩（否则"全量绿、单独跑红"）
    if not callable(getattr(A, "Anthropic", None)):
        monkeypatch.setattr(A, "Anthropic", Mock(), raising=False)
    if not isinstance(getattr(A, "APIStatusError", None), type):
        monkeypatch.setattr(A, "APIStatusError", type("APIStatusError", (Exception,), {}), raising=False)
    for name in ("APITimeoutError", "APIConnectionError"):
        cls = getattr(A, name, None)
        if not isinstance(cls, type) or issubclass(A.APIStatusError, cls):
            monkeypatch.setattr(A, name, type(name, (Exception,), {}), raising=False)
    try:
        import paramiko  # noqa: F401
    except ImportError:
        stub = types.ModuleType("paramiko")
        stub.__getattr__ = lambda _attr: Mock()  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "paramiko", stub)
    yield


def _status_error(message, status_code=400):
    """构造 APIStatusError 子类实例，兼容真实 SDK 与桩（绕开 SDK 构造参数）"""
    base = ap.anthropic.APIStatusError

    class _Err(base):  # type: ignore[misc, valid-type]
        def __init__(self):
            Exception.__init__(self, message)
            self.message = message
            self.status_code = status_code
            self.body = None

    return _Err()


def _ok_response():
    r = Mock()
    r.stop_reason = "end_turn"
    return r


@pytest.fixture
def provider():
    p = AnthropicProvider(api_key="k", base_url="http://fake", model="m")
    p.secondary_model = None
    p.secondary_client = None
    p.client = Mock()
    return p


def _image_messages():
    return [{"role": "user", "content": [
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "B64"}},
        {"type": "text", "text": "看下这个报错"},
    ]}]


def _recording(provider, effects):
    """让 create 依次产出 effects，并记录每次调用时 messages 的快照（因为是就地替换）"""
    seen = []
    it = iter(effects)

    def _create(**kw):
        seen.append(copy.deepcopy(kw.get("messages")))
        e = next(it)
        if isinstance(e, BaseException):
            raise e
        return e

    provider.client.messages.create.side_effect = _create
    return seen


def _types(msgs):
    return [b["type"] for b in msgs[0]["content"]]


def _call(provider, messages):
    return provider._call_with_retry("agentic", None, model="m", max_tokens=10, messages=messages)


# a) 模型正常：图片照常发送
def test_image_sent_when_model_ok(provider):
    resp = _ok_response()
    seen = _recording(provider, [resp])
    result = _call(provider, _image_messages())
    assert result == (resp, None)
    assert len(seen) == 1
    assert "image" in _types(seen[0])


# b) 图片相关 400 → 占位文本重试一次成功
def test_image_400_replaced_and_retried_once(provider):
    resp = _ok_response()
    err = _status_error("invalid_request_error: image input is not supported")
    assert is_image_rejection_error(err)
    seen = _recording(provider, [err, resp])
    result = _call(provider, _image_messages())
    assert result == (resp, None)
    assert len(seen) == 2
    assert "image" in _types(seen[0])
    assert "image" not in _types(seen[1])
    assert {"type": "text", "text": IMAGE_UNSUPPORTED_PLACEHOLDER} in seen[1][0]["content"]


# c) 其他 400 不重试，原错误原样抛出
def test_other_400_not_retried(provider):
    err = _status_error("invalid_request_error: max_tokens must be positive")
    assert not is_image_rejection_error(err)
    seen = _recording(provider, [err, _ok_response()])
    with pytest.raises(ap.anthropic.APIStatusError) as ei:
        _call(provider, _image_messages())
    assert ei.value is err
    assert len(seen) == 1


# d) 替换后仍失败：只重试一次，不循环
def test_still_failing_after_replace_no_loop(provider):
    err1 = _status_error("image input is not supported")
    err2 = _status_error("image input is not supported (again)")
    seen = _recording(provider, [err1, err2, _ok_response(), _ok_response()])
    with pytest.raises(ap.anthropic.APIStatusError) as ei:
        _call(provider, _image_messages())
    assert ei.value is err2
    assert len(seen) == 2


# 补充：图片类 400 但消息里没有图片可替换 → 原样抛出，不重试
def test_image_400_without_images_raises(provider):
    err = _status_error("image input is not supported")
    seen = _recording(provider, [err, _ok_response()])
    msgs = [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]
    with pytest.raises(ap.anthropic.APIStatusError) as ei:
        _call(provider, msgs)
    assert ei.value is err
    assert len(seen) == 1
