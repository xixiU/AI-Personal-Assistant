"""
工单插件基类

定义工单系统的抽象接口，支持扩展多种工单系统（飞书多维表格、Jira、禅道等）
"""
from abc import ABC, abstractmethod
from typing import Dict, Any, Tuple, Optional, List


class TicketPluginBase(ABC):
    """工单插件抽象基类"""

    @abstractmethod
    def get_name(self) -> str:
        """
        获取插件名称

        Returns:
            插件名称，如 "feishu_bitable"
        """
        pass

    @abstractmethod
    def get_button_config(self) -> Dict[str, Any]:
        """
        获取"转工单"按钮的配置

        Returns:
            按钮配置字典，格式:
            {
                "text": "📋 转工单",
                "type": "primary",
                "value": {"action": "create_ticket", "record_id": "{record_id}"}
            }
        """
        pass

    @abstractmethod
    def create_ticket(
        self,
        user_question: str,
        chat_name: Optional[str],
        user_name: str,
        user_id: str,
        images: Optional[List[str]] = None,
        log_files: Optional[List[str]] = None,
        ai_provider=None,
    ) -> Tuple[bool, str]:
        """
        创建工单

        Args:
            user_question: 用户问题
            chat_name: 群名（可选，私聊时为 None）
            user_name: 用户名
            user_id: 用户 ID（飞书为 open_id，用于人员字段）
            images: 图片文件路径列表
            log_files: 日志文件路径列表
            ai_provider: AI Provider 实例（用于字段提取）

        Returns:
            (成功标志, 工单链接或错误信息)
            - 成功: (True, "https://...")
            - 失败: (False, "错误信息")
        """
        pass
