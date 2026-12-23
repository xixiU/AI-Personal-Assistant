"""
相邻 user 消息去重测试（防止 provider 侧"角色必须交替"报错）

背景：
2026-12-22 请求 35d880d9a36c，RAG 降级到 agentic 后传给 anthropic_provider 的
messages 开头有两条相邻 user（各 24 字符）。audit_api_messages 报 msg[1] 与
msg[0] 同为 user，角色必须交替。主模型正常响应，但切二级时该自检被当硬拦截，
raise primary_error，二级从未被调用。

相邻 user 来源：
1. 飞书忙碌暂存+补跑：本条写 context 后又被 deferred，补跑时再写一次（已修复）
2. _rebuild_context_from_chain：历史 answer 为空时产生相邻 user（已修复）
3. Web 路径同 session 重发：上一轮失败未写 assistant，重发时追加（已修复）
4. Session.add_message 兜底：末条同文本 user 跳过（已修复）

本测试只验证底层去重逻辑（models.py、context_manager.py、webhook_server.py），
不拉起整个 AIAssistant（避免 psutil 等依赖）。
"""
from datetime import datetime

from ai_assistant.core.models import Content, Message, Session, message_plain_text
from ai_assistant.core.context_manager import ContextManager


def test_session_skips_duplicate_consecutive_user_with_same_text():
    """Session.add_message 末条同文本 user 时跳过（兜底去重）"""
    session = Session(session_id="s1", max_messages=10)
    msg1 = Message(
        role="user",
        content=[Content(type="text", data="请分析这个日志")],
        timestamp=datetime.now(),
    )
    msg2 = Message(
        role="user",
        content=[Content(type="text", data="请分析这个日志")],  # 同文本
        timestamp=datetime.now(),
    )
    session.add_message(msg1)
    session.add_message(msg2)
    assert len(session.messages) == 1, "相同文本的连续 user 应被跳过"


def test_session_keeps_different_text_consecutive_user():
    """文本不同的连续 user 保留（由 provider 层合并）"""
    session = Session(session_id="s1", max_messages=10)
    msg1 = Message(
        role="user",
        content=[Content(type="text", data="第一个问题")],
        timestamp=datetime.now(),
    )
    msg2 = Message(
        role="user",
        content=[Content(type="text", data="第二个问题")],
        timestamp=datetime.now(),
    )
    session.add_message(msg1)
    session.add_message(msg2)
    assert len(session.messages) == 2, "文本不同的连续 user 不应在本层丢弃"


def test_session_dedup_ignores_empty_text():
    """纯图片消息（无文本）不做去重判定，避免误伤"""
    session = Session(session_id="s1", max_messages=10)
    img1 = Message(
        role="user",
        content=[Content(type="image", data={"data": "aaa", "media_type": "image/png"})],
        timestamp=datetime.now(),
    )
    img2 = Message(
        role="user",
        content=[Content(type="image", data={"data": "bbb", "media_type": "image/png"})],
        timestamp=datetime.now(),
    )
    session.add_message(img1)
    session.add_message(img2)
    assert len(session.messages) == 2, "无文本的连续 user 不应被去重"


def test_session_dedup_compares_concatenated_text():
    """多文本块按拼接后比较"""
    session = Session(session_id="s1", max_messages=10)
    msg1 = Message(
        role="user",
        content=[
            Content(type="text", data="请分析"),
            Content(type="text", data="这个日志"),
        ],
        timestamp=datetime.now(),
    )
    msg2 = Message(
        role="user",
        content=[Content(type="text", data="请分析这个日志")],
        timestamp=datetime.now(),
    )
    session.add_message(msg1)
    session.add_message(msg2)
    assert len(session.messages) == 1, "拼接后文本相同应去重"


def test_context_manager_add_message_calls_session_dedup():
    """ContextManager.add_message 透传到 Session，兜底去重生效"""
    mgr = ContextManager(max_messages=10)
    msg = Message(
        role="user",
        content=[Content(type="text", data="重复的问题")],
        timestamp=datetime.now(),
    )
    mgr.add_message("s1", msg)
    mgr.add_message("s1", msg)
    ctx = mgr.get_context("s1")
    assert len(ctx) == 1, "ContextManager 应透传 Session 的去重逻辑"


def test_context_manager_replace_last_message_success():
    """replace_last_message 正常替换末条"""
    mgr = ContextManager(max_messages=10)
    msg1 = Message(
        role="user",
        content=[Content(type="text", data="原始消息")],
        timestamp=datetime.now(),
    )
    mgr.add_message("s1", msg1)

    msg2 = Message(
        role="user",
        content=[Content(type="text", data="替换后的消息")],
        timestamp=datetime.now(),
    )
    result = mgr.replace_last_message("s1", msg2, expected_last=msg1)

    assert result is True
    ctx = mgr.get_context("s1")
    assert len(ctx) == 1
    assert message_plain_text(ctx[0]) == "替换后的消息"


def test_context_manager_replace_last_message_fails_on_concurrent_change():
    """replace_last_message 在并发下末条已变化时返回 False"""
    mgr = ContextManager(max_messages=10)
    msg1 = Message(
        role="user",
        content=[Content(type="text", data="用户消息")],
        timestamp=datetime.now(),
    )
    mgr.add_message("s1", msg1)

    # 模拟另一请求补写了 assistant
    msg_assistant = Message(
        role="assistant",
        content=[Content(type="text", data="AI 回答")],
        timestamp=datetime.now(),
    )
    mgr.add_message("s1", msg_assistant)

    # 本请求尝试替换 msg1，但末条已是 assistant
    msg2 = Message(
        role="user",
        content=[Content(type="text", data="合并消息")],
        timestamp=datetime.now(),
    )
    result = mgr.replace_last_message("s1", msg2, expected_last=msg1)

    assert result is False, "末条已变化应拒绝替换"
    ctx = mgr.get_context("s1")
    assert len(ctx) == 2
    assert ctx[-1].role == "assistant"


def test_context_manager_replace_last_message_empty_session():
    """replace_last_message 在会话为空时返回 False"""
    mgr = ContextManager(max_messages=10)
    msg = Message(
        role="user",
        content=[Content(type="text", data="消息")],
        timestamp=datetime.now(),
    )
    result = mgr.replace_last_message("s1", msg)
    assert result is False, "空会话应拒绝替换"


def test_message_plain_text_extraction():
    """message_plain_text 只提取 text 块，忽略图片等"""
    msg = Message(
        role="user",
        content=[
            Content(type="image", data={"data": "deadbeef", "media_type": "image/png"}),
            Content(type="text", data="第一段文字"),
            Content(type="log_file", data={"name": "app.log", "text": "ERROR", "path": "", "note": ""}),
            Content(type="text", data="第二段文字"),
        ],
        timestamp=datetime.now(),
    )
    text = message_plain_text(msg)
    assert text == "第一段文字第二段文字", "只提取 text 块且按顺序拼接"


def test_message_plain_text_empty_for_non_text():
    """message_plain_text 对纯图片消息返回空字符串"""
    msg = Message(
        role="user",
        content=[Content(type="image", data={"data": "aaa", "media_type": "image/png"})],
        timestamp=datetime.now(),
    )
    text = message_plain_text(msg)
    assert text == ""
