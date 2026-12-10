"""
sanitize_for_secondary 防回归。

背景：主模型失败回退二级模型（DeepSeek 等兼容端点）时，曾原样转发 api_kwargs，
带 image / thinking 块的请求被二级模型以 BadRequest 拒绝。

复现步骤：
  1. 用户发送带截图的消息，主模型超时（APITimeoutError）重试耗尽
  2. 回退二级模型，请求含 image 块 → 二级 400 → 整条回复失败
要求：回退请求中不得出现 image/thinking 块，且不能修改原 api_kwargs（主模型重试仍要用）。
"""
import copy
import sys
from unittest.mock import MagicMock

# 防回归：本文件必须能单独运行，不能依赖其他测试先给 anthropic 打桩。
# 用 setdefault：已有真实模块或其他文件的桩时不覆盖，避免影响其他测试。
try:
    import anthropic  # noqa: F401
except ImportError:
    sys.modules.setdefault('anthropic', MagicMock())
    sys.modules.setdefault('anthropic.types', MagicMock())

from ai_assistant.providers.anthropic_provider import (  # noqa: E402
    _SECONDARY_IMAGE_PLACEHOLDER,
    sanitize_for_secondary,
)

_IMG = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "B64"}}


def _types(blocks):
    return [b.get("type") for b in blocks if isinstance(b, dict)]


def test_image_replaced_with_placeholder():
    kwargs = {"model": "m", "messages": [
        {"role": "user", "content": [_IMG, {"type": "text", "text": "看下这个"}]},
    ]}
    out, stats = sanitize_for_secondary(kwargs)
    content = out["messages"][0]["content"]
    assert "image" not in _types(content)
    assert content[0] == {"type": "text", "text": _SECONDARY_IMAGE_PLACEHOLDER}
    assert stats == {"image": 1, "thinking": 0}


def test_thinking_dropped_tool_use_kept():
    kwargs = {"messages": [
        {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "...", "signature": "s"},
            {"type": "redacted_thinking", "data": "x"},
            {"type": "tool_use", "id": "t1", "name": "search_code", "input": {}},
        ]},
    ]}
    out, stats = sanitize_for_secondary(kwargs)
    assert _types(out["messages"][0]["content"]) == ["tool_use"]
    assert stats["thinking"] == 2


def test_image_inside_tool_result_replaced():
    kwargs = {"messages": [
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": [_IMG]},
        ]},
    ]}
    out, stats = sanitize_for_secondary(kwargs)
    tr = out["messages"][0]["content"][0]
    assert tr["tool_use_id"] == "t1"
    assert _types(tr["content"]) == ["text"]
    assert stats["image"] == 1


def test_empty_after_clean_gets_placeholder():
    kwargs = {"messages": [
        {"role": "assistant", "content": [{"type": "thinking", "thinking": "x"}]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "thinking", "thinking": "y"}]},
        ]},
    ]}
    out, _ = sanitize_for_secondary(kwargs)
    assert out["messages"][0]["content"], "清理后空 content 必须补占位，否则上游 400"
    assert out["messages"][1]["content"][0]["content"], "tool_result 清空后必须补占位"


def test_input_not_mutated():
    kwargs = {"model": "primary", "messages": [
        {"role": "user", "content": [_IMG, {"type": "text", "text": "hi"}]},
    ]}
    snapshot = copy.deepcopy(kwargs)
    out, _ = sanitize_for_secondary(kwargs)
    out["model"] = "secondary"
    assert kwargs == snapshot, "入参被修改：主模型后续重试会丢图片"


def test_string_content_untouched():
    kwargs = {"messages": [{"role": "user", "content": "纯文本"}]}
    out, stats = sanitize_for_secondary(kwargs)
    assert out["messages"][0]["content"] == "纯文本"
    assert stats == {"image": 0, "thinking": 0}
