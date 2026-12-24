"""
反馈邀请记录数据库模型

记录已向哪些用户发起过反馈邀请，按用户最近邀请时间滚动判断是否再次邀请
"""

from datetime import datetime
from sqlalchemy import Column, String, DateTime
from sqlalchemy.orm import validates

from ai_assistant.core.database import Base


class FeedbackInvitationDB(Base):
    """反馈邀请记录表"""

    __tablename__ = "feedback_invitations"

    # 主键
    invitation_id = Column(String(64), primary_key=True, comment="邀请记录唯一标识（UUID）")

    # 用户
    user_id = Column(String(128), nullable=False, index=True, comment="用户 ID（飞书 open_id 等）")

    # 时间
    invited_at = Column(DateTime, nullable=False, default=datetime.now, comment="邀请时间")

    @validates("invitation_id")
    def validate_invitation_id(self, key, value):
        """验证 invitation_id 格式"""
        if not value:
            raise ValueError("invitation_id 不能为空")
        return value

    @validates("user_id")
    def validate_user_id(self, key, value):
        """验证 user_id 格式"""
        if not value:
            raise ValueError("user_id 不能为空")
        return value

    def __repr__(self):
        return (
            f"<FeedbackInvitationDB(invitation_id={self.invitation_id}, "
            f"user_id={self.user_id}, invited_at={self.invited_at})>"
        )

    def to_dict(self) -> dict:
        """转换为字典"""
        return {
            "invitation_id": self.invitation_id,
            "user_id": self.user_id,
            "invited_at": self.invited_at.strftime("%Y-%m-%d %H:%M:%S") if self.invited_at else None,
        }
