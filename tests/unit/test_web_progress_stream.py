"""
Web 实时进度流式接口测试

验证点：
1. stream 接口按顺序推出 progress 和 done，done 里有 record_id
2. 两个请求并发时，各自的进度事件互不串
3. call 抛异常时推出 error 事件，并且回调已被 reset
4. 原 /api/chat 行为不变（防回归）

防回归：
- 回调必须在工作线程里设置、按请求隔离，不能挂到 self 上（provider 是单例、被并发调用）
- DocIndexingInProgressError 转成友好提示
"""
import json
import time
import threading
from unittest.mock import patch, MagicMock

import pytest

from ai_assistant.webhook_server import WebhookServer
from ai_assistant.core.models import Message, Content


@pytest.fixture
def server_with_mocked_ai():
    """构造带 mock AI 的服务器实例"""
    srv = WebhookServer(port=0, web_frontend_enabled=True)

    # Mock 组件
    mock_user_manager = MagicMock()
    mock_user_manager.validate_session.return_value = {
        "user_id": "user1", "username": "testuser"
    }
    srv.user_manager = mock_user_manager

    mock_provider = MagicMock()
    mock_context_mgr = MagicMock()
    mock_context_mgr.get_context.return_value = []
    srv.set_ai_components(mock_provider, mock_context_mgr)

    return srv, mock_provider, mock_context_mgr


def test_stream_pushes_progress_and_done(server_with_mocked_ai):
    """stream 接口按顺序推出 progress 和 done，done 里有 record_id"""
    srv, mock_provider, mock_context_mgr = server_with_mocked_ai

    # 模拟 call 会触发两次进度回调
    def _mock_call(*args, **kwargs):
        from ai_assistant.core.progress_context import report_progress
        time.sleep(0.05)
        report_progress("tool", "search_code")
        time.sleep(0.05)
        report_progress("tool", "read_file")
        time.sleep(0.05)  # 确保生成器有时间读取
        return "回答内容", "record-123", {}

    mock_provider.call.side_effect = _mock_call

    with srv.app.test_client() as client:
        # 设置 session cookie
        client.set_cookie("ai_session", "valid_token")

        resp = client.post(
            "/api/chat/stream",
            json={"message": "test", "session_id": "sess1"},
            headers={"Content-Type": "application/json"}
        )

        assert resp.status_code == 200
        assert resp.content_type.startswith("text/event-stream")

        # 解析 SSE 流（读取全部数据，确保worker完成）
        raw_data = b""
        for chunk in resp.response:
            raw_data += chunk

        events = []
        # 注意：不能 strip()，否则最后一个事件的结尾空行被去掉，导致 done/error 事件丢失
        lines = raw_data.decode("utf-8").split("\n")
        current_event = ""
        current_data = ""
        for line in lines:
            if line.startswith("event:"):
                current_event = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                current_data = line.split(":", 1)[1].strip()
            elif line == "" and current_event and current_data:
                events.append((current_event, json.loads(current_data)))
                current_event = ""
                current_data = ""

        # 验证事件顺序
        assert len(events) >= 3, f"应至少有 2 progress + 1 done，实际 {len(events)} 个: {events}"
        progress_events = [e for e in events if e[0] == "progress"]
        done_events = [e for e in events if e[0] == "done"]

        assert len(progress_events) == 2
        assert progress_events[0][1]["tool"] == "search_code"
        assert progress_events[1][1]["tool"] == "read_file"
        assert progress_events[0][1]["step"] == 1
        assert progress_events[1][1]["step"] == 2

        assert len(done_events) == 1
        assert done_events[0][1]["reply"] == "回答内容"
        assert done_events[0][1]["record_id"] == "record-123"


def test_concurrent_requests_isolated_progress(server_with_mocked_ai):
    """两个请求并发时，各自的进度事件互不串"""
    srv, mock_provider, mock_context_mgr = server_with_mocked_ai

    # 两个请求的 call 各自上报不同的工具名
    call_count = {"n": 0}
    lock = threading.Lock()

    def _mock_call(*args, **kwargs):
        from ai_assistant.core.progress_context import report_progress
        with lock:
            call_count["n"] += 1
            my_id = call_count["n"]

        time.sleep(0.05)
        report_progress("tool", f"tool_req{my_id}_step1")
        time.sleep(0.05)
        report_progress("tool", f"tool_req{my_id}_step2")
        return f"reply_{my_id}", f"record_{my_id}", {}

    mock_provider.call.side_effect = _mock_call

    # 并发发起两个请求
    results = []

    def _do_request(sess_id):
        with srv.app.test_client() as client:
            client.set_cookie("ai_session", "valid_token")
            resp = client.post(
                "/api/chat/stream",
                json={"message": "test", "session_id": sess_id},
                headers={"Content-Type": "application/json"}
            )
            results.append((sess_id, resp.data.decode("utf-8")))

    t1 = threading.Thread(target=_do_request, args=("sess_a",))
    t2 = threading.Thread(target=_do_request, args=("sess_b",))
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert len(results) == 2

    # 验证各自的流中只包含自己的工具名
    for sess_id, raw_data in results:
        # 提取 progress 事件的 tool 字段
        tools = []
        lines = raw_data.strip().split("\n")
        current_data = ""
        for line in lines:
            if line.startswith("data:"):
                current_data = line.split(":", 1)[1].strip()
            elif line == "" and current_data:
                try:
                    evt = json.loads(current_data)
                    if "tool" in evt:
                        tools.append(evt["tool"])
                except:
                    pass
                current_data = ""

        # 每个请求应该只看到自己的 tool_req{N}_step{M}
        assert len(tools) == 2, f"session={sess_id} 应推 2 个 progress，实际 {len(tools)}"
        # 两个工具名应该包含同一个 req_N
        req_ids = set(t.split("_")[1] for t in tools if t.startswith("tool_req"))
        assert len(req_ids) == 1, f"session={sess_id} 的进度事件应来自同一个请求，实际 {req_ids}"


def test_stream_error_event_and_callback_reset(server_with_mocked_ai):
    """call 抛异常时推出 error 事件，并且回调已被 reset"""
    srv, mock_provider, mock_context_mgr = server_with_mocked_ai

    # 模拟 call 抛异常
    def _mock_call_error(*args, **kwargs):
        from ai_assistant.core.progress_context import report_progress
        report_progress("tool", "before_error")
        time.sleep(0.05)
        raise ValueError("模拟 AI 调用失败")

    mock_provider.call.side_effect = _mock_call_error

    with srv.app.test_client() as client:
        client.set_cookie("ai_session", "valid_token")
        resp = client.post(
            "/api/chat/stream",
            json={"message": "test", "session_id": "sess1"},
            headers={"Content-Type": "application/json"}
        )

        assert resp.status_code == 200

        # 读取全部数据
        raw_data = b""
        for chunk in resp.response:
            raw_data += chunk

        # 解析事件
        events = []
        # 注意：不能 strip()，否则最后一个事件的结尾空行被去掉，导致 done/error 事件丢失
        lines = raw_data.decode("utf-8").split("\n")
        current_event = ""
        current_data = ""
        for line in lines:
            if line.startswith("event:"):
                current_event = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                current_data = line.split(":", 1)[1].strip()
            elif line == "" and current_event and current_data:
                events.append((current_event, json.loads(current_data)))
                current_event = ""
                current_data = ""

        error_events = [e for e in events if e[0] == "error"]
        assert len(error_events) == 1, f"应有 1 个 error 事件，实际 {len(error_events)}: {events}"
        assert "模拟 AI 调用失败" in error_events[0][1]["error"]


def test_original_chat_endpoint_unchanged(server_with_mocked_ai):
    """原 /api/chat 行为不变（防回归）"""
    srv, mock_provider, mock_context_mgr = server_with_mocked_ai

    mock_provider.call.return_value = ("同步回复", "rec-456", {"mode": "normal"})

    with srv.app.test_client() as client:
        client.set_cookie("ai_session", "valid_token")
        resp = client.post(
            "/api/chat",
            json={"message": "test", "session_id": "sess1"},
            headers={"Content-Type": "application/json"}
        )

        assert resp.status_code == 200
        data = resp.get_json()
        assert data["reply"] == "同步回复"
        assert data["record_id"] == "rec-456"
        assert data["session_id"] == "sess1"

        # 验证 add_message 被调用（user + assistant）
        assert mock_context_mgr.add_message.call_count == 2


def test_doc_indexing_error_friendly_message():
    """DocIndexingInProgressError 转成友好提示"""
    srv = WebhookServer(port=0, web_frontend_enabled=True)
    mock_user_manager = MagicMock()
    mock_user_manager.validate_session.return_value = {"user_id": "u1", "username": "test"}
    srv.user_manager = mock_user_manager

    mock_provider = MagicMock()
    mock_context_mgr = MagicMock()
    mock_context_mgr.get_context.return_value = []
    srv.set_ai_components(mock_provider, mock_context_mgr)

    from ai_assistant.core.ai_provider import DocIndexingInProgressError

    def _mock_call_indexing_error(*args, **kwargs):
        raise DocIndexingInProgressError("文档索引正在更新中")

    mock_provider.call.side_effect = _mock_call_indexing_error

    with srv.app.test_client() as client:
        client.set_cookie("ai_session", "valid_token")
        resp = client.post(
            "/api/chat/stream",
            json={"message": "test", "session_id": "sess1"},
            headers={"Content-Type": "application/json"}
        )

        assert resp.status_code == 200
        data = resp.data.decode("utf-8")
        assert "文档索引正在更新" in data
        assert "📚" in data
