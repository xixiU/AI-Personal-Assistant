"""
工单插件加载器

根据配置加载对应的工单插件实例
"""
from typing import Optional, Dict, Any
from loguru import logger

from ai_assistant.plugins.ticket_plugin_base import TicketPluginBase


class TicketPluginLoader:
    """工单插件加载器"""

    @staticmethod
    def load_plugin(config: Dict[str, Any]) -> Optional[TicketPluginBase]:
        """
        根据配置加载工单插件

        Args:
            config: 插件配置字典，格式:
            {
                "enabled": true,
                "plugin_type": "feishu_bitable",
                "feishu_bitable": {
                    "app_id": "...",
                    "app_secret": "...",
                    ...
                }
            }

        Returns:
            插件实例，失败返回 None
        """
        try:
            # 检查是否启用
            if not config.get("enabled", False):
                logger.info("工单插件未启用")
                return None

            plugin_type = config.get("plugin_type")
            if not plugin_type:
                logger.error("工单插件配置缺少 plugin_type")
                return None

            # 根据类型加载插件
            if plugin_type == "feishu_bitable":
                from ai_assistant.plugins.feishu_bitable_ticket_plugin import (
                    FeishuBitableTicketPlugin,
                )

                plugin_config = config.get("feishu_bitable", {})
                if not plugin_config:
                    logger.error("工单插件配置缺少 feishu_bitable 配置段")
                    return None

                plugin = FeishuBitableTicketPlugin(plugin_config)
                logger.debug(f"工单插件加载成功: {plugin.get_name()}")
                return plugin

            else:
                logger.error(f"未知的工单插件类型: {plugin_type}")
                return None

        except Exception as e:
            logger.error(f"加载工单插件失败: {e}", exc_info=True)
            return None
