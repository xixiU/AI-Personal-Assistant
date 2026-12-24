"""
用户反馈邀请工具

提供发送反馈邀请卡片的方法，供管理员手动调用
"""

import json
import uuid
from datetime import datetime
from typing import Any, Dict, Optional

import requests
from loguru import logger

from ai_assistant.models.feedback_invitation_db import FeedbackInvitationDB


class FeedbackSurveyScheduler:
    """反馈邀请工具类（已简化为纯工具，不再自动调度）"""

    # 批量发送时单条间隔（秒），避免触发飞书频控
    SEND_INTERVAL_SECONDS = 0.5

    def __init__(
        self,
        config: Any,
        db_manager: Any,
        feishu_adapter: Optional[Any] = None,
    ):
        """
        初始化工具类

        Args:
            config: 配置对象（Config 实例）
            db_manager: 数据库管理器
            feishu_adapter: 飞书适配器（用于发送私信卡片，可在初始化后注入）
        """
        self.config = config
        self.db_manager = db_manager
        self.feishu_adapter = feishu_adapter

        logger.info("反馈邀请工具初始化完成（默认启用）")

    def set_feishu_adapter(self, adapter: Any) -> None:
        """注入飞书适配器（main.py 初始化适配器后调用）"""
        self.feishu_adapter = adapter

    def _send_private_card(self, user: Dict[str, Any]) -> bool:
        """
        通过飞书 API 向单个用户发送反馈邀请私信卡片

        调用 /open-apis/im/v1/messages，receive_id_type=open_id。
        卡片优先复用飞书适配器已有的反馈收集卡片（与 /反馈 命令一致），
        适配器无该方法时回退到内置的极简邀请卡片。

        Args:
            user: 用户信息（含 user_id / user_name / count）

        Returns:
            是否发送成功
        """
        try:
            adapter = self.feishu_adapter
            if not adapter:
                logger.error("飞书适配器未设置，无法发送反馈邀请")
                return False

            token = adapter.get_tenant_access_token()
            if not token:
                logger.error("无法获取飞书 tenant_access_token")
                return False

            card_payload = self._build_card_payload(user)
            url = f"{adapter.base_url}/open-apis/im/v1/messages"
            params = {"receive_id_type": "open_id"}
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            }
            payload = {
                "receive_id": user["user_id"],
                "msg_type": card_payload["msg_type"],
                "content": card_payload["content"],
            }

            response = requests.post(url, headers=headers, params=params, json=payload, timeout=10)
            response.raise_for_status()
            result = response.json()
            if result.get("code") == 0:
                return True

            logger.error(f"发送反馈邀请卡片失败: {result}")
            return False

        except Exception as e:
            logger.error(f"发送反馈邀请卡片异常: {e}", exc_info=True)
            return False

    def _build_card_payload(self, user: Dict[str, Any]) -> Dict[str, str]:
        """
        构建反馈邀请卡片 payload

        优先复用飞书适配器的 _build_feedback_survey_card（含输入框与提交按钮，
        提交走 submit_suggestion 分支，source=scheduled），保证与 /反馈 命令一致。

        Args:
            user: 用户信息

        Returns:
            {"msg_type": "interactive", "content": "<json>"}
        """
        adapter = self.feishu_adapter
        builder = getattr(adapter, "_build_feedback_survey_card", None)
        if callable(builder):
            try:
                return builder(source="scheduled")
            except Exception as e:
                logger.warning(f"复用适配器反馈卡片构造失败，回退内置卡片: {e}")

        user_name = user.get("user_name") or "你好"
        card = {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": "blue",
                "title": {"tag": "plain_text", "content": "📝 邀请您分享使用体验"},
            },
            "elements": [
                {
                    "tag": "markdown",
                    "content": (
                        f"Hi {user_name}，感谢您对 AI 助手的支持！\n\n"
                        "欢迎直接回复或发送 `/反馈 您的意见或建议`，"
                        "告诉我们您的使用体验与改进建议。"
                    ),
                },
            ],
        }
        return {
            "msg_type": "interactive",
            "content": json.dumps(card, ensure_ascii=False),
        }

    def _record_invitation(self, user_id: str) -> bool:
        """
        记录一次反馈邀请

        Args:
            user_id: 用户 ID

        Returns:
            是否记录成功
        """
        try:
            with self.db_manager.get_session() as session:
                record = FeedbackInvitationDB(
                    invitation_id=str(uuid.uuid4()),
                    user_id=user_id,
                    invited_at=datetime.now(),
                )
                session.add(record)
                session.commit()
            return True
        except Exception as e:
            logger.warning(
                f"记录邀请状态失败: user_id={user_id}, {e}"
            )
            return False
