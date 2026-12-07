"""
测试用户近期历史关联功能

核心能力测试：
1. 候选查询的用户/会话/时间过滤与排除当前消息
2. 判定解析与 fail-open
3. 注入与长度上限
4. 候选为空时不发子调用（通过集成测试验证，这里不做）
"""

import pytest
from datetime import datetime
from unittest.mock import Mock

from ai_assistant.core.recent_history_relevance import RecentHistoryRelevance


class TestRecentHistoryRelevance:
    """近期历史关联器测试"""

    def test_query_candidates_with_filters_and_exclusions(self):
        """测试候选查询：用户/会话/时间过滤、排除当前消息与引用链"""
        # 模拟数据库返回 3 条记录
        mock_db_query = Mock()
        mock_db_query.query = Mock(return_value=[
            {
                "record_id": "rec1",
                "query": "如何部署智慧法庭",
                "answer": "需要先配置数据库连接",
                "timestamp": "2024-01-01T10:00:00",
                "context_key": "ctx1",
                "chain_info": {"message_id": "msg1"},
            },
            {
                "record_id": "rec2",
                "query": "数据库配置文件在哪里",
                "answer": "在 config/database.yml",
                "timestamp": "2024-01-01T10:05:00",
                "context_key": "ctx_ref",  # 应该被排除（引用链去重）
                "chain_info": {"message_id": "msg2"},
            },
            {
                "record_id": "rec3",
                "query": "当前这条消息",
                "answer": "这是当前消息",
                "timestamp": "2024-01-01T10:10:00",
                "context_key": "ctx3",
                "chain_info": {"message_id": "msg_current"},
            },
        ])

        relevance = RecentHistoryRelevance(
            db_query=mock_db_query,
            enabled=True,
            time_window_minutes=30,
            max_candidates=10,
        )

        # 查询候选，排除当前消息和引用链
        candidates = relevance.get_recent_candidates(
            user_id="user123",
            session_id="chat456",
            source="feishu",
            current_message_id="msg_current",  # 应排除 rec3
            exclude_context_key="ctx_ref",  # 应排除 rec2
        )

        # 验证查询参数传递正确
        assert mock_db_query.query.called
        call_kwargs = mock_db_query.query.call_args.kwargs
        assert call_kwargs["user_id"] == "user123"
        assert call_kwargs["session_id"] == "chat456"
        assert call_kwargs["source"] == "feishu"
        assert call_kwargs["limit"] == 10

        # 验证过滤结果：只剩 rec1（rec2 被 context_key 排除，rec3 被 message_id 排除）
        assert len(candidates) == 1
        assert candidates[0]["record_id"] == "rec1"

    def test_parse_relevant_indices_array_format(self):
        """测试解析相关编号：数组格式、越界过滤"""
        # 正常数组
        indices = RecentHistoryRelevance.parse_relevant_indices(
            '{"related": [1, 3]}',
            max_index=5
        )
        assert indices == [1, 3]

        # 包含越界编号（10 超出范围）
        indices = RecentHistoryRelevance.parse_relevant_indices(
            '{"related": [1, 10, 3]}',
            max_index=5
        )
        assert indices == [1, 3]  # 10 被过滤

    def test_parse_relevant_indices_fail_open(self):
        """测试解析相关编号：各种异常情况 fail-open"""
        # 无关（空数组）
        indices = RecentHistoryRelevance.parse_relevant_indices(
            '{"related": []}',
            max_index=5
        )
        assert indices == []

        # JSON 解析失败
        indices = RecentHistoryRelevance.parse_relevant_indices(
            'invalid json',
            max_index=5
        )
        assert indices == []

        # 缺少 related 字段
        indices = RecentHistoryRelevance.parse_relevant_indices(
            '{"other": [1, 2]}',
            max_index=5
        )
        assert indices == []

    def test_inject_relevant_history_with_length_limit(self):
        """测试注入相关历史：长度上限截断"""
        # 构造两条历史，每条约 100 字符
        candidates = [
            {
                "query": "如何部署智慧法庭V4.0系统",
                "answer": "需要先配置数据库连接和Nginx反向代理，详细步骤请参考部署文档",
                "timestamp": "2024-01-01T10:00:00",
            },
            {
                "query": "数据库配置文件在哪里修改",
                "answer": "在 config/database.yml 文件中，需要修改 host、port、username、password 等字段",
                "timestamp": "2024-01-01T10:05:00",
            },
        ]

        # 设置很小的字符上限，只能容纳第一条
        turns, label_text = RecentHistoryRelevance.inject_relevant_history(
            candidates=candidates,
            relevant_indices=[2, 1],  # 乱序传入，注入按时间升序
            max_inject_chars=60,  # 只够容纳第一条（约 45 字符）
        )

        assert len(turns) == 1
        assert turns[0]["query"] == "如何部署智慧法庭V4.0系统"
        assert turns[0]["answer"] == candidates[0]["answer"]  # 回答完整，不截断
        assert "10:00" in label_text
        assert "10:05" not in label_text

    def test_web_filters_by_user_only(self):
        """web 只按用户过滤（不传 session），飞书按用户+会话"""
        mock_db_query = Mock()
        mock_db_query.query = Mock(return_value=[])
        relevance = RecentHistoryRelevance(db_query=mock_db_query)

        relevance.get_recent_candidates(user_id="u1", session_id="web-uuid-1", source="web")
        assert mock_db_query.query.call_args.kwargs["session_id"] is None

        relevance.get_recent_candidates(user_id="u1", session_id="chat1", source="feishu")
        assert mock_db_query.query.call_args.kwargs["session_id"] == "chat1"

        # 飞书缺会话直接跳过，不查库（防止私聊内容进群）
        mock_db_query.query.reset_mock()
        assert relevance.get_recent_candidates(user_id="u1", session_id=None, source="feishu") == []
        assert not mock_db_query.query.called

    def test_format_candidates_truncation(self):
        """测试候选格式化：超长文本截断"""
        candidates = [
            {
                "query": "这是一个很长的问题" * 20,  # 超过 150 字符
                "answer": "这是一个很长的回答" * 20,  # 超过 150 字符
                "timestamp": "2024-01-01T10:00:00",
            },
        ]

        text = RecentHistoryRelevance.format_candidates_for_prompt(candidates)

        # 验证截断：每个字段应该有 "..." 省略号
        assert "..." in text
        assert "1." in text


def test_config_loading_from_context_section():
    """测试从 context 段加载 recent_history 配置"""
    import tempfile
    import yaml
    from pathlib import Path
    from ai_assistant.core.config import Config

    # 创建临时 YAML 文件
    with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml', delete=False, encoding='utf-8') as f:
        yaml.dump({
            "context": {
                "mode": "short",
                "recent_history": {
                    "enabled": True,
                    "time_window_minutes": 20,
                    "max_candidates": 5,
                    "max_inject_chars": 1000,
                }
            }
        }, f, allow_unicode=True)
        temp_path = f.name

    try:
        # 加载配置
        config = Config.load(temp_path)

        # 验证 (a)：context.recent_history 子块能读到 config.context_recent_history
        assert config.context_recent_history is not None
        assert config.context_recent_history["enabled"] is True
        assert config.context_recent_history["time_window_minutes"] == 20
        assert config.context_recent_history["max_candidates"] == 5
        assert config.context_recent_history["max_inject_chars"] == 1000

        # 验证 (b)：不写 recent_history 时，config.context_recent_history 为 None
        with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml', delete=False, encoding='utf-8') as f2:
            yaml.dump({
                "context": {
                    "mode": "short"
                }
            }, f2, allow_unicode=True)
            temp_path2 = f2.name

        config2 = Config.load(temp_path2)
        # main.py 用了 `getattr(config, 'context_recent_history', None) or {}`
        # 这里验证字段为 None，main.py 的 `or {}` 会得到空字典
        assert config2.context_recent_history is None

        Path(temp_path2).unlink()
    finally:
        Path(temp_path).unlink()
