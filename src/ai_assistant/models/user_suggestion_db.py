"""
用户建议数据库模型

存储用户主动提交或定期邀请收集的建议
支持管理员处理和跟踪
"""

from datetime import datetime
from sqlalchemy import Column, String, Text, DateTime, Enum, Index
from sqlalchemy.orm import validates
import enum

from ai_assistant.core.database import Base


class SuggestionSource(enum.Enum):
    """建议来源枚举"""
    MANUAL = "manual"        # 用户主动提交
    SCHEDULED = "scheduled"  # 定期邀请收集


class SuggestionStatus(enum.Enum):
    """建议处理状态枚举"""
    PENDING = "pending"      # 待处理
    PROCESSED = "processed"  # 已处理
    CLOSED = "closed"        # 已关闭


class UserSuggestionDB(Base):
    """用户建议表"""

    __tablename__ = "user_suggestions"

    # 主键
    suggestion_id = Column(String(64), primary_key=True, comment="建议记录唯一标识（UUID）")

    # 用户信息
    user_id = Column(String(128), nullable=False, index=True, comment="用户 ID（飞书 open_id 等）")
    user_name = Column(String(255), nullable=True, comment="用户昵称")

    # 建议内容
    content = Column(Text, nullable=False, comment="建议内容")

    # 来源和状态
    source = Column(
        Enum(SuggestionSource),
        nullable=False,
        index=True,
        comment="建议来源（manual / scheduled）"
    )
    status = Column(
        Enum(SuggestionStatus),
        nullable=False,
        default=SuggestionStatus.PENDING,
        index=True,
        comment="处理状态（pending / processed / closed）"
    )

    # 时间信息
    created_at = Column(DateTime, nullable=False, default=datetime.now, index=True, comment="创建时间")
    processed_at = Column(DateTime, nullable=True, comment="处理时间")

    # 管理员备注
    admin_note = Column(Text, nullable=True, comment="管理员处理备注")

    # 元数据（JSON 存储扩展信息）
    extra_data = Column(Text, nullable=True, comment="元数据（JSON 格式）")

    # 复合索引
    __table_args__ = (
        Index("idx_user_suggestion_user_created", "user_id", "created_at"),
    )

    @validates("suggestion_id")
    def validate_suggestion_id(self, key, value):
        """验证 suggestion_id 格式"""
        if not value:
            raise ValueError("suggestion_id 不能为空")
        return value

    @validates("user_id")
    def validate_user_id(self, key, value):
        """验证 user_id 格式"""
        if not value:
            raise ValueError("user_id 不能为空")
        return value

    @validates("content")
    def validate_content(self, key, value):
        """验证 content 格式"""
        if not value or not value.strip():
            raise ValueError("content 不能为空")
        return value

    def __repr__(self):
        return (
            f"<UserSuggestionDB(suggestion_id={self.suggestion_id}, {self.user_id}, "
            f"source={self.source.value}, status={self.status.value})>"
        )

    def to_dict(self) -> dict:
        """转换为字典"""
        return {
            "suggestion_id": self.suggestion_id,
            "user_id": self.user_id,
            "user_name": self.user_name or "",
            "content": self.content,
            "source": self.source.value,
            "status": self.status.value,
            "created_at": self.created_at.strftime("%Y-%m-%d %H:%M:%S") if self.created_at else None,
            "processed_at": self.processed_at.strftime("%Y-%m-%d %H:%M:%S") if self.processed_at else None,
            "admin_note": self.admin_note or "",
            "extra_data": self.extra_data or "",
        }
