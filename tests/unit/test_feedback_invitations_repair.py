"""
feedback_invitations 表结构修复回归测试

复现原始 Bug：
  旧库 feedback_invitations 表含 period_key VARCHAR NOT NULL 列及唯一索引
  uq_feedback_invitation_user_period；模型已删除 period_key 字段，插入
  FeedbackInvitationDB(invitation_id, user_id, invited_at) 时报错：
  NOT NULL constraint failed: feedback_invitations.period_key

验证：
1. 旧表启动后被修复：period_key 列及旧索引消失，保留既有数据
2. 修复后可正常插入新的邀请记录（原 Bug 场景）
3. 重复启动幂等（不报错、表结构稳定）
4. 新库首次启动不受影响
"""

import sqlite3
import sys
import uuid
from datetime import datetime
from pathlib import Path

import pytest


def _find_src() -> Path:
    candidates = []
    here = Path(__file__).resolve()
    if len(here.parents) > 2:
        candidates.append(here.parents[2] / "src")
    candidates.append(Path("/app/src"))
    for c in candidates:
        if (c / "ai_assistant" / "core" / "database.py").exists():
            return c
    raise RuntimeError(f"找不到 src 目录，已尝试: {candidates}")


SRC = _find_src()
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


def _build_legacy_db(db_path: Path) -> None:
    """构造旧结构的 feedback_invitations 表（含 period_key NOT NULL + 唯一索引）。"""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE feedback_invitations (
                invitation_id VARCHAR(64) NOT NULL,
                user_id VARCHAR(128) NOT NULL,
                period_key VARCHAR(32) NOT NULL,
                invited_at DATETIME NOT NULL,
                PRIMARY KEY (invitation_id)
            );
            CREATE UNIQUE INDEX uq_feedback_invitation_user_period
                ON feedback_invitations (user_id, period_key);
            CREATE INDEX ix_feedback_invitations_user_id
                ON feedback_invitations (user_id);
            INSERT INTO feedback_invitations
                VALUES ('inv-1', 'ou_abc', '2026-12', '2026-12-20 10:00:00.000000');
            """
        )
        conn.commit()
    finally:
        conn.close()


def _table_columns(db_path: Path) -> list:
    conn = sqlite3.connect(str(db_path))
    try:
        return [r[1] for r in conn.execute("PRAGMA table_info(feedback_invitations)")]
    finally:
        conn.close()


def _table_indexes(db_path: Path) -> list:
    conn = sqlite3.connect(str(db_path))
    try:
        return [r[1] for r in conn.execute("PRAGMA index_list(feedback_invitations)")]
    finally:
        conn.close()


def _table_rows(db_path: Path) -> list:
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(
            "SELECT invitation_id, user_id, invited_at FROM feedback_invitations"
        ).fetchall()
    finally:
        conn.close()


@pytest.fixture
def legacy_db(tmp_path) -> Path:
    db = tmp_path / "ai_assistant.db"
    _build_legacy_db(db)
    return db


def _make_manager(db_path: Path):
    from ai_assistant.core.database import DatabaseManager
    import ai_assistant.models  # noqa: F401 确保模型注册到 Base.metadata

    return DatabaseManager(db_type="sqlite", db_path=str(db_path), echo=False)


def test_legacy_table_repaired_and_insertable(legacy_db):
    """原 Bug 复现场景：旧表启动修复后，插入邀请记录不再报 NOT NULL 错误。"""
    from ai_assistant.models.feedback_invitation_db import FeedbackInvitationDB

    mgr = _make_manager(legacy_db)
    try:
        mgr.create_tables()

        assert "period_key" not in _table_columns(legacy_db)
        assert "uq_feedback_invitation_user_period" not in _table_indexes(legacy_db)
        assert _table_rows(legacy_db) == [
            ("inv-1", "ou_abc", "2026-12-20 10:00:00.000000")
        ]

        with mgr.get_session() as session:
            session.add(
                FeedbackInvitationDB(
                    invitation_id=str(uuid.uuid4()),
                    user_id="ou_new",
                    invited_at=datetime.now(),
                )
            )
            session.commit()

        with mgr.get_session() as session:
            assert session.query(FeedbackInvitationDB).count() == 2
    finally:
        mgr.close()


def test_repair_idempotent(legacy_db):
    """重复启动不报错，表结构稳定。"""
    mgr = _make_manager(legacy_db)
    try:
        mgr.create_tables()
        first_cols = _table_columns(legacy_db)
        first_idx = _table_indexes(legacy_db)
        mgr.create_tables()
        assert _table_columns(legacy_db) == first_cols
        assert _table_indexes(legacy_db) == first_idx
        assert _table_rows(legacy_db) == [
            ("inv-1", "ou_abc", "2026-12-20 10:00:00.000000")
        ]
    finally:
        mgr.close()


def test_fresh_db_unaffected(tmp_path):
    """新库首次启动正常，无 period_key 列。"""
    from ai_assistant.models.feedback_invitation_db import FeedbackInvitationDB

    db = tmp_path / "fresh.db"
    mgr = _make_manager(db)
    try:
        mgr.create_tables()
        assert "period_key" not in _table_columns(db)
        with mgr.get_session() as session:
            session.add(
                FeedbackInvitationDB(
                    invitation_id=str(uuid.uuid4()),
                    user_id="ou_fresh",
                    invited_at=datetime.now(),
                )
            )
            session.commit()
    finally:
        mgr.close()
