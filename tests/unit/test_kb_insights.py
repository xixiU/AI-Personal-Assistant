"""
知识库引用洞察统计（KBInsightsQuery）核心能力测试

覆盖：
1. 点踩率对比按 (record_id, user_id) 去重：同一条记录同一用户多条点踩只算一次
2. RAG 降级比例/原因、零文档盲区、失败原因分布、文档引用排行与从未被引用、点踩关联文档

全部在临时 SQLite 库上运行，可反复执行。
"""
from datetime import datetime, timedelta

import pytest

from ai_assistant.core.database import DatabaseManager
from ai_assistant.core.kb_insights import KBInsightsQuery
from ai_assistant.models.chat_history_db import ChatHistoryDB
from ai_assistant.models.feedback_db import FeedbackDB, FeedbackType


@pytest.fixture
def db_manager(tmp_path):
    db_path = str(tmp_path / "insights.db")
    mgr = DatabaseManager(db_type="sqlite", db_path=db_path, echo=False)
    mgr.create_tables()
    return mgr


def _add_history(mgr, record_id, metadata, query="问题", user_name="张三", minutes_ago=1):
    ts = datetime.now() - timedelta(minutes=minutes_ago)
    with mgr.get_session() as session:
        session.add(ChatHistoryDB(
            record_id=record_id,
            timestamp=ts,
            session_id="s1",
            source="feishu",
            query=query,
            answer="回答",
            user_id="u1",
            user_name=user_name,
            extra_data=metadata,
        ))


def _add_feedback(mgr, feedback_id, record_id, feedback_type, user_id="u1", seconds_ago=60):
    ts = datetime.now() - timedelta(seconds=seconds_ago)
    with mgr.get_session() as session:
        session.add(FeedbackDB(
            feedback_id=feedback_id,
            record_id=record_id,
            timestamp=ts,
            session_id="s1",
            source="feishu",
            feedback_type=feedback_type,
            feedback_text="",
            user_id=user_id,
            user_name="张三",
        ))


def test_mode_feedback_dedupes_by_record_and_user(db_manager):
    """同一 record_id 同一用户多条点踩只计一次；点赞/点踩按模式归属"""
    # RAG：1 条记录，被同一用户重复点了 3 次踩 + 1 条点赞记录
    _add_history(db_manager, "rag-1", {"mode": "rag", "doc_count": 1}, minutes_ago=10)
    _add_history(db_manager, "rag-2", {"mode": "rag", "doc_count": 1}, minutes_ago=9)
    _add_feedback(db_manager, "fb-1", "rag-1", FeedbackType.DISLIKE, user_id="u1", seconds_ago=50)
    _add_feedback(db_manager, "fb-2", "rag-1", FeedbackType.DISLIKE, user_id="u1", seconds_ago=40)
    _add_feedback(db_manager, "fb-3", "rag-1", FeedbackType.DISLIKE, user_id="u1", seconds_ago=30)
    _add_feedback(db_manager, "fb-4", "rag-2", FeedbackType.LIKE, user_id="u1", seconds_ago=20)

    # 代码排查（agentic）：1 条记录，1 次点踩
    _add_history(db_manager, "agentic-1", {"mode": "agentic"}, minutes_ago=8)
    _add_feedback(db_manager, "fb-5", "agentic-1", FeedbackType.DISLIKE, user_id="u2", seconds_ago=10)

    q = KBInsightsQuery(db_manager)
    records = q._load_records(datetime.now() - timedelta(days=1))
    feedbacks = q._load_feedbacks(datetime.now() - timedelta(days=1))
    result = q.get_mode_feedback_comparison(records, feedbacks)

    rag = result["modes"]["rag"]
    assert rag["unique_dislikes"] == 1, f"重复点踩未去重: {rag}"
    assert rag["raw_dislikes"] == 3
    assert rag["unique_likes"] == 1
    assert rag["dislike_rate"] == 0.5  # 1 踩 / (1 赞 + 1 踩)

    agentic = result["modes"]["agentic"]
    assert agentic["unique_dislikes"] == 1
    assert agentic["dislike_rate"] == 1.0

    assert result["raw_feedback_count"] == 5
    assert result["deduped_feedback_count"] == 3


def test_fallback_and_zero_doc_and_errors(db_manager):
    """降级比例/原因、零文档盲区、失败原因分布"""
    _add_history(db_manager, "r-ok", {"mode": "rag", "doc_count": 2}, query="部署步骤", minutes_ago=30)
    _add_history(
        db_manager, "r-zero", {"mode": "agentic", "fallback_from": "rag",
                               "reason": "no_docs_retrieved", "doc_count": 0},
        query="怎么配置水印", minutes_ago=20,
    )
    _add_history(
        db_manager, "r-zero-2", {"mode": "agentic", "fallback_from": "rag",
                                 "reason": "no_docs_retrieved", "doc_count": 0},
        query="怎么配置水印", minutes_ago=15,
    )
    _add_history(
        db_manager, "r-fail", {"mode": "rag", "fallback_from": "rag", "fallback": "failed",
                               "reason": "answer_quality_insufficient", "doc_count": 1,
                               "error": "timeout"},
        query="接口超时", minutes_ago=10,
    )
    _add_history(db_manager, "r-err", {"mode": "rag", "doc_count": 1, "error": "refusal"},
                 query="帮我写诗", minutes_ago=5)
    # no_tools 失败分支只写 mode=rag + fallback=no_tools，没有 fallback_from
    _add_history(db_manager, "r-notools", {"mode": "rag", "fallback": "no_tools",
                                           "reason": "answer_quality_insufficient", "doc_count": 1},
                 query="查日志", minutes_ago=3)

    q = KBInsightsQuery(db_manager)
    records = q._load_records(datetime.now() - timedelta(days=1))

    fb = q.get_fallback_stats(records)
    # rag 请求 = rag 记录(4) + 降级记录(4)，其中 r-fail/r-notools 既是 rag 又带降级标记
    assert fb["rag_requests"] == 6
    assert fb["fallback_attempted"] == 4
    assert fb["fallback_success"] == 2
    assert fb["outcomes"]["failed"] == 1
    assert fb["outcomes"]["no_tools"] == 1
    reasons = {r["reason"]: r["count"] for r in fb["reasons"]}
    assert reasons == {"no_docs_retrieved": 2, "answer_quality_insufficient": 2}

    zero = q.get_zero_doc_queries(records)
    assert zero["total_records"] == 2
    assert zero["distinct_queries"] == 1
    assert zero["queries"][0]["query"] == "怎么配置水印"
    assert zero["queries"][0]["count"] == 2

    errors = q.get_error_distribution(records)
    dist = {e["error"]: e["count"] for e in errors["distribution"]}
    assert dist == {"timeout": 1, "refusal": 1}


def test_doc_references_and_disliked_docs(db_manager):
    """文档引用排行、从未被引用、点踩关联文档"""
    docs_a = [{"token": "t1", "title": "部署手册", "url": "https://x/wiki/t1", "score": 0.9}]
    docs_ab = docs_a + [{"token": "t2", "title": "配置说明", "url": "https://x/wiki/t2", "score": 0.5}]
    _add_history(db_manager, "rec-1", {"mode": "rag", "doc_count": 1, "retrieved_docs": docs_a}, minutes_ago=10)
    _add_history(db_manager, "rec-2", {"mode": "rag", "doc_count": 2, "retrieved_docs": docs_ab}, minutes_ago=8)
    _add_feedback(db_manager, "fb-d1", "rec-2", FeedbackType.DISLIKE, user_id="u1")

    catalog = [
        {"token": "t1", "title": "部署手册", "url": "https://x/wiki/t1"},
        {"token": "t2", "title": "配置说明", "url": "https://x/wiki/t2"},
        {"token": "t3", "title": "从未用到的文档", "url": "https://x/wiki/t3"},
    ]
    q = KBInsightsQuery(db_manager)
    records = q._load_records(datetime.now() - timedelta(days=1))
    feedbacks = q._load_feedbacks(datetime.now() - timedelta(days=1))

    refs = q.get_doc_reference_stats(records, catalog=catalog)
    top = {d["token"]: d["count"] for d in refs["top"]}
    assert top == {"t1": 2, "t2": 1}
    assert refs["total_references"] == 3
    assert refs["catalog_size"] == 3
    assert refs["never_referenced_count"] == 1
    assert refs["never_referenced"][0]["token"] == "t3"

    disliked = q.get_disliked_docs(records, feedbacks)
    assert disliked["disliked_records"] == 1
    ddocs = {d["token"]: d for d in disliked["docs"]}
    assert set(ddocs) == {"t1", "t2"}
    assert ddocs["t2"]["dislike_records"] == 1
    assert ddocs["t2"]["retrieved_records"] == 1
    assert ddocs["t2"]["dislike_rate"] == 1.0
    assert ddocs["t1"]["retrieved_records"] == 2
    assert ddocs["t1"]["dislike_rate"] == 0.5
    assert disliked["recent"][0]["record_id"] == "rec-2"


def test_get_overview_returns_six_sections(db_manager):
    """汇总入口返回 6 项统计且不因无数据报错"""
    q = KBInsightsQuery(db_manager)
    overview = q.get_overview(days=7, catalog=[])
    for key in ("fallback", "zero_doc", "mode_feedback", "errors", "doc_references", "disliked_docs"):
        assert key in overview, f"缺少统计项: {key}"
    assert overview["total_records"] == 0
    assert overview["doc_references"]["catalog_available"] is True
