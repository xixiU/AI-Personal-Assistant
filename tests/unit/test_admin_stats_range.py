"""
管理后台数据统计 /api/admin/stats 时间范围筛选回归测试

覆盖现场两个问题：
1. 副标题显示 "undefined ~ undefined"：前端读取 d.range.start_date / d.range.end_date，
   后端必须返回 range 对象（而非字符串 "7d"）。
2. 近 7/30/90 天点击不生效：前端传 ?days=N，后端必须按 days 过滤统计。

全部在临时 SQLite 库上运行，可反复执行。
"""
from datetime import datetime, timedelta

import pytest
from flask import Flask

from ai_assistant.api import admin as admin_api
from ai_assistant.api import data as data_api
from ai_assistant.core.chat_history_db import ChatHistoryDBQuery
from ai_assistant.core.database import DatabaseManager
from ai_assistant.core.feedback_db_query import FeedbackDBQuery
from ai_assistant.models.chat_history_db import ChatHistoryDB
from ai_assistant.models.feedback_db import FeedbackDB, FeedbackType


class _FakeUserManager:
    """最小管理员替身：通过鉴权并返回注册用户数"""

    def validate_session(self, token):
        return {"user_id": "admin-1", "username": "admin", "role": "admin"}

    def count_users(self):
        return 3


@pytest.fixture
def stats_env(tmp_path):
    db_path = str(tmp_path / "stats.db")
    mgr = DatabaseManager(db_type="sqlite", db_path=db_path, echo=False)
    mgr.create_tables()

    now = datetime.now()

    # 近期（2 天前）：2 条问答、2 个不同会话、1 赞 1 踩
    with mgr.get_session() as s:
        s.add(ChatHistoryDB(
            record_id="r-recent-1", timestamp=now - timedelta(days=2),
            session_id="sess-a", source="feishu", query="近期问题A", answer="答",
            user_id="u1", user_name="张三", extra_data={"mode": "rag"},
        ))
        s.add(ChatHistoryDB(
            record_id="r-recent-2", timestamp=now - timedelta(days=1),
            session_id="sess-b", source="web", query="近期问题B", answer="答",
            user_id="u2", user_name="李四", extra_data={"mode": "normal"},
        ))
    # 远期（40 天前）：1 条问答、1 个会话、1 踩
    with mgr.get_session() as s:
        s.add(ChatHistoryDB(
            record_id="r-old-1", timestamp=now - timedelta(days=40),
            session_id="sess-c", source="feishu", query="远期问题", answer="答",
            user_id="u3", user_name="王五", extra_data={"mode": "rag"},
        ))
    with mgr.get_session() as s:
        s.add(FeedbackDB(
            feedback_id="fb-like-recent", record_id="r-recent-1",
            timestamp=now - timedelta(days=2), session_id="sess-a", source="feishu",
            feedback_type=FeedbackType.LIKE, user_id="u1", user_name="张三",
        ))
        s.add(FeedbackDB(
            feedback_id="fb-dislike-recent", record_id="r-recent-2",
            timestamp=now - timedelta(days=1), session_id="sess-b", source="web",
            feedback_type=FeedbackType.DISLIKE, user_id="u2", user_name="李四",
        ))
        s.add(FeedbackDB(
            feedback_id="fb-dislike-old", record_id="r-old-1",
            timestamp=now - timedelta(days=40), session_id="sess-c", source="feishu",
            feedback_type=FeedbackType.DISLIKE, user_id="u3", user_name="王五",
        ))

    chat_db = ChatHistoryDBQuery(mgr)
    feedback_db = FeedbackDBQuery(mgr)
    data_api.init_data(chat_db, feedback_db, _FakeUserManager())
    admin_api.init_admin(_FakeUserManager())

    app = Flask(__name__)
    app.register_blueprint(admin_api.admin_bp)
    client = app.test_client()
    client.set_cookie("ai_session", "token")
    return client, {"chat_db": chat_db, "feedback_db": feedback_db}


def _get_stats(client, days):
    resp = client.get(f"/api/admin/stats?days={days}")
    assert resp.status_code == 200, resp.get_data(as_text=True)
    return resp.get_json()["data"]


def test_range_is_object_with_dates(stats_env):
    """副标题依赖 range.start_date / range.end_date，不能是字符串或缺失"""
    client, _ = stats_env
    data = _get_stats(client, 7)
    rng = data["range"]
    assert isinstance(rng, dict), f"range 应为对象，实际 {rng!r}"
    assert rng["start_date"] and "undefined" not in rng["start_date"]
    assert rng["end_date"] and "undefined" not in rng["end_date"]
    # YYYY-MM-DD
    datetime.strptime(rng["start_date"], "%Y-%m-%d")
    datetime.strptime(rng["end_date"], "%Y-%m-%d")


def test_days_filter_changes_results(stats_env):
    """days=7 与 days=90 返回的统计数字必须不同（远期 40 天前的数据只计入 90 天）"""
    client, _ = stats_env

    d7 = _get_stats(client, 7)
    d90 = _get_stats(client, 90)

    assert d7["summary"]["total_questions"] == 2
    assert d90["summary"]["total_questions"] == 3
    assert d7["summary"]["total_sessions"] == 2
    assert d90["summary"]["total_sessions"] == 3
    assert d7["summary"]["active_users"] == 2
    assert d90["summary"]["active_users"] == 3
    assert d7["summary"]["dislike_count"] == 1
    assert d90["summary"]["dislike_count"] == 2
    assert d7["summary"]["total_users"] == 3


def test_invalid_days_rejected(stats_env):
    client, _ = stats_env
    resp = client.get("/api/admin/stats?days=0")
    assert resp.status_code == 400
