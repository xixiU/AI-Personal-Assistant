"""
飞书消息构建器

支持纯文本消息和消息卡片（Interactive Card），统一飞书消息的构建和发送。
"""

import json
import re
import requests
from datetime import datetime
from typing import Optional, Dict, Any, List
from loguru import logger


class FeishuMessageBuilder:
    """飞书消息构建器，支持纯文本和消息卡片两种模式"""

    # 卡片头部颜色模板
    TEMPLATE_BLUE = "blue"
    TEMPLATE_GREEN = "green"
    TEMPLATE_RED = "red"
    TEMPLATE_ORANGE = "orange"
    TEMPLATE_PURPLE = "purple"

    def __init__(self, title: str = "🤖 AI 助手回复", template: str = "blue"):
        """
        Args:
            title: 卡片标题
            template: 卡片头部颜色模板
        """
        self._title = title
        self._template = template
        self._elements = []

    def add_markdown(self, content: str) -> "FeishuMessageBuilder":
        """添加 Markdown 内容块"""
        self._elements.append({"tag": "markdown", "content": content})
        return self

    def add_text(self, content: str) -> "FeishuMessageBuilder":
        """添加纯文本内容块"""
        self._elements.append({
            "tag": "div",
            "text": {"tag": "plain_text", "content": content}
        })
        return self

    def add_hr(self) -> "FeishuMessageBuilder":
        """添加分隔线"""
        self._elements.append({"tag": "hr"})
        return self

    def add_note(self, text: str) -> "FeishuMessageBuilder":
        """添加底部备注"""
        self._elements.append({
            "tag": "note",
            "elements": [{"tag": "plain_text", "content": text}]
        })
        return self

    def add_feedback_buttons(self, message_id: str = None, record_id: str = None, ticket_button_config: Optional[Dict[str, Any]] = None) -> "FeishuMessageBuilder":
        """
        添加反馈按钮（赞同/不准确/转工单/配置的工单URL按钮）

        Args:
            message_id: 消息 ID（已废弃，保留参数向后兼容）
            record_id: 对话历史记录 ID（用于转工单）
            ticket_button_config: 工单按钮配置（enabled, text, url），用于添加跳转URL按钮

        Returns:
            self，支持链式调用
        """
        actions = [
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": "👍 赞同"},
                "type": "default",
                "value": {"feedback_type": "like"}
            },
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": "👎 不准确"},
                "type": "default",
                "value": {"feedback_type": "dislike"}
            }
        ]

        # 配置的工单按钮（URL跳转，点击后在新窗口打开）
        if ticket_button_config and ticket_button_config.get("enabled") and ticket_button_config.get("url"):
            actions.append({
                "tag": "button",
                "text": {"tag": "plain_text", "content": ticket_button_config.get("text", "📋 提交工单")},
                "type": "default",
                "url": ticket_button_config["url"]
            })

        # 如果提供了 record_id，添加"转工单"按钮
        if record_id:
            actions.append({
                "tag": "button",
                "text": {"tag": "plain_text", "content": "📋 转工单"},
                "type": "primary",
                "value": {"action": "create_ticket", "record_id": record_id}
            })

        self._elements.append({
            "tag": "action",
            "actions": actions
        })
        return self

    def build_card(self) -> dict:
        """构建消息卡片 payload"""
        card = {
            "config": {
                "wide_screen_mode": True,
                "enable_forward": True,
                # 允许后续通过 PATCH 更新卡片内容（进度卡片 -> 最终回复）
                "update_multi": True,
            },
            "header": {
                "template": self._template,
                "title": {"content": self._title, "tag": "plain_text"},
            },
            "elements": self._elements,
        }
        return {"msg_type": "interactive", "content": json.dumps(card)}

    @staticmethod
    def build_text(text: str) -> dict:
        """构建纯文本消息 payload"""
        return {"msg_type": "text", "content": json.dumps({"text": text})}

    @staticmethod
    def _convert_markdown_for_feishu(text: str) -> str:
        """
        转换 Markdown 为飞书消息卡片支持的格式

        飞书消息卡片的 Markdown 限制：
        - 支持：加粗(**), 斜体(*), 删除线(~~), 链接([]()), @提及
        - 不支持：标题(##), 表格, 代码块(```), 引用(>), 分隔线(---)

        转换策略：
        1. 标题（## / ###） → 加粗 + 换行
        2. 代码块（```） → 保留内容，去除反引号-飞书可以支持
        3. 表格 → 转为列表格式
        4. 引用块（>） → 添加缩进
        """
        lines = text.split("\n")
        converted = []
        in_code_block = False
        in_table = False
        table_buffer = []

        for line in lines:
            # 代码块直接保留（飞书卡片支持 ``` 代码块渲染）
            if line.strip().startswith("```"):
                in_code_block = not in_code_block
                converted.append(line)
                continue

            if in_code_block:
                converted.append(line)
                continue

            # 检测表格（Markdown 表格以 | 开头）
            if "|" in line and (line.strip().startswith("|") or "|" in line[:10]):
                if not in_table:
                    in_table = True
                    table_buffer = []
                table_buffer.append(line)
                continue
            else:
                # 表格结束，转换为列表
                if in_table:
                    converted.extend(FeishuMessageBuilder._convert_table_to_list(table_buffer))
                    table_buffer = []
                    in_table = False

            # 处理标题（## 或 ### 等）
            if line.strip().startswith("#"):
                level = len(line) - len(line.lstrip("#"))
                content = line.lstrip("#").strip()
                converted.append(f"\n**{content}**")
                continue

            # 处理引用块（> 开头）
            if line.strip().startswith(">"):
                content = line.lstrip(">").strip()
                converted.append(f"  {content}")
                continue

            # 普通行直接保留
            converted.append(line)

        # 处理末尾的表格
        if in_table and table_buffer:
            converted.extend(FeishuMessageBuilder._convert_table_to_list(table_buffer))

        return "\n".join(converted)

    @staticmethod
    def _convert_table_to_list(table_lines: list) -> list:
        """
        将 Markdown 表格转换为列表格式

        输入示例：
        | 字段名 | 类型 | 长度 | 说明 |
        |-------|------|------|------|
        | flag | string | 4 | 标识 |

        输出示例：
        • 字段名: flag  |  类型: string  |  长度: 4  |  说明: 标识
        """
        if not table_lines:
            return []

        result = []
        header = None

        for line in table_lines:
            line = line.strip()
            if not line or not "|" in line:
                continue

            # 分隔符行（|-----|）跳过
            if re.match(r"^\|[\s\-|]+\|$", line):
                continue

            # 分割单元格
            cells = [cell.strip() for cell in line.split("|") if cell.strip()]

            if header is None:
                # 第一行作为表头
                header = cells
            else:
                # 数据行转为列表项
                if len(cells) == len(header):
                    parts = [f"{header[i]}: {cells[i]}" for i in range(len(cells))]
                    result.append(f"• {' | '.join(parts)}")

        return result

    @classmethod
    def ai_reply_card(
        cls,
        reply_text: str,
        title: str = "🤖 AI 助手回复",
        template: str = "blue",
        message_id: Optional[str] = None,
        record_id: Optional[str] = None,
        elapsed_time: Optional[float] = None,
        tool_rounds: Optional[int] = None,
        doc_count: Optional[int] = None,
        mode: Optional[str] = None,
        feedbacks: Optional[List[Dict[str, Any]]] = None,
        ticket_button_config: Optional[Dict[str, Any]] = None,
        quoted_query: Optional[str] = None,
    ) -> dict:
        """
        快捷方法：构建标准 AI 回复卡片

        Args:
            reply_text: AI 回复内容（支持 Markdown）
            title: 卡片标题
            template: 卡片头部颜色
            message_id: 消息 ID，如果提供则自动添加反馈按钮
            record_id: 对话历史记录 ID（用于转工单）
            elapsed_time: 回复耗时（秒）
            tool_rounds: 工具调用轮数（Agentic 模式）
            doc_count: 阅读文档数量（RAG 模式）
            mode: 处理模式（"agentic" / "rag" / "standard"）
            feedbacks: 已有的反馈记录列表（每项包含 feedback_type、feedback_text、timestamp）
            ticket_button_config: 工单按钮配置（enabled, text, url），用于添加跳转URL按钮
            quoted_query: 可选，原始问题内容；提供时在答案前展示"【原始问题】"区块
                （用于点踩后重新生成的答案，让用户知道针对哪个问题重新生成）

        Returns:
            可直接用于飞书 API 的 payload dict
        """
        # 转换 Markdown 为飞书支持的格式
        converted_text = cls._convert_markdown_for_feishu(reply_text)

        builder = cls(title=title, template=template)

        # 原始问题引用区块：放在重新生成的答案之前，便于用户对比
        if quoted_query:
            quoted = cls._convert_markdown_for_feishu(quoted_query.strip())
            builder.add_markdown(f"**【原始问题】**\n{quoted}")
            builder.add_hr()
            builder.add_markdown("**【重新生成的答案】**")

        builder.add_markdown(converted_text)

        # 如果有用户反馈，添加反馈展示区域
        if feedbacks:
            builder.add_hr()
            builder.add_text("📝 用户反馈：")
            for fb in feedbacks:
                fb_type = fb.get("feedback_type", "unknown")
                fb_text = fb.get("feedback_text", "")
                fb_time = fb.get("timestamp", "")
                fb_user = fb.get("user_name", "")  # 反馈人昵称（飞书通讯录 API 获取，可能为空）

                # 构建反馈条目
                if fb_type == "like":
                    fb_icon = "👍"
                    fb_label = "准确"
                else:
                    fb_icon = "👎"
                    fb_label = "不准确"

                # 反馈人昵称前缀：有昵称则展示"昵称 👍 准确"，无昵称降级为"👍 准确"
                fb_content = f"**{fb_user}** " if fb_user else ""
                fb_content += f"{fb_icon} {fb_label}"
                if fb_text:
                    fb_content += f"：{fb_text}"
                fb_content += f" ({fb_time})"

                # 用 markdown 以支持昵称加粗展示
                builder.add_markdown(fb_content)

        builder.add_hr()

        # 添加反馈按钮（如果提供了 message_id）
        if message_id:
            builder.add_feedback_buttons(message_id, record_id, ticket_button_config)

        # 构建底部信息
        note_parts = [f"⏱️ 生成时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"]

        if elapsed_time is not None:
            note_parts.append(f"⚡ 耗时: {elapsed_time:.1f}秒")

        # 根据 mode 添加模式标识
        if mode == "agentic":
            note_parts.append(f"🔍 代码排查模式")
            if tool_rounds is not None and tool_rounds > 0:
                note_parts.append(f"🔧 工具调用: {tool_rounds}轮")
        elif mode == "operations":
            # 必须单列：早期只判断 agentic，运维回复落进 else 被标成"知识库模式"，
            # 与实际执行的模式不符，用户无法从卡片确认是否真进了运维模式。
            note_parts.append(f"🛠️ 运维模式")
            if tool_rounds is not None and tool_rounds > 0:
                note_parts.append(f"🔧 工具调用: {tool_rounds}轮")
        else:
            # 统一为知识库模式（包括 rag 和 standard）
            note_parts.append(f"📚 知识库模式")
            if doc_count is not None and doc_count > 0:
                note_parts.append(f"📖 阅读文档: {doc_count}篇")
            else:
                note_parts.append(f"📖 未检索到相关文档")

        builder.add_note(" | ".join(note_parts))
        return builder.build_card()

    @staticmethod
    def send(
        base_url: str,
        token: str,
        message_id: str,
        payload: dict,
        timeout: int = 10,
    ) -> tuple[bool, Optional[str]]:
        """
        发送消息（reply 接口）

        Args:
            base_url: 飞书 API 地址
            token: tenant_access_token
            message_id: 要回复的消息 ID
            payload: 消息 payload（由 build_card / build_text / ai_reply_card 生成）
            timeout: 请求超时

        Returns:
            (是否发送成功, 新消息的 message_id)
        """
        url = f"{base_url}/open-apis/im/v1/messages/{message_id}/reply"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }

        try:
            response = requests.post(url, headers=headers, json=payload, timeout=timeout)
            response.raise_for_status()
            result = response.json()

            if result.get("code") == 0:
                new_message_id = result.get("data", {}).get("message_id")
                logger.info(f"Reply sent successfully to message {message_id}, new_message_id={new_message_id}")
                return True, new_message_id
            else:
                logger.error(f"Failed to send reply: code={result.get('code')}, msg={result.get('msg')}")
                return False, None
        except Exception as e:
            logger.error(f"Error sending feishu reply: {e}")
            return False, None

    @staticmethod
    def patch(
        base_url: str,
        token: str,
        message_id: str,
        payload: dict,
        timeout: int = 10,
    ) -> bool:
        """
        更新已发送的消息卡片（PATCH 接口）

        - 仅支持 interactive 卡片，且原卡片 config 必须带 update_multi=True（build_card 已统一加上）
        - 请求体只有 content（即 payload['content'] 的卡片 JSON 字符串），不带 msg_type

        Args:
            base_url: 飞书 API 地址
            token: tenant_access_token
            message_id: 要更新的卡片消息 ID（reply 接口返回的新 message_id）
            payload: 由 build_card / ai_reply_card / progress_card 生成的 payload
            timeout: 请求超时

        Returns:
            是否更新成功
        """
        if payload.get("msg_type") != "interactive":
            logger.error(f"PATCH 仅支持卡片消息，msg_type={payload.get('msg_type')}")
            return False

        url = f"{base_url}/open-apis/im/v1/messages/{message_id}"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }

        try:
            response = requests.patch(url, headers=headers, json={"content": payload.get("content")}, timeout=timeout)
            # 不先 raise_for_status：飞书业务错误（如未开启 update_multi）也可能是 4xx，需读出 code/msg 排查
            try:
                result = response.json()
            except ValueError:
                logger.error(f"Failed to patch card {message_id}: http={response.status_code}")
                return False

            if result.get("code") == 0:
                logger.info(f"Card patched successfully: message_id={message_id}")
                return True
            logger.error(f"Failed to patch card {message_id}: code={result.get('code')}, msg={result.get('msg')}")
            return False
        except Exception as e:
            logger.error(f"Error patching feishu card: {e}")
            return False

    @classmethod
    def progress_card(
        cls,
        stage_text: str,
        title: str = "🤖 AI 助手回复",
        status: str = "⏳ 处理中",
        quoted_query: Optional[str] = None,
    ) -> dict:
        """
        构建“处理中”进度卡片（经 build_card，自带 update_multi，可被后续 PATCH 替换为最终回复）

        Args:
            stage_text: 当前阶段描述（只放工具名等非敏感信息，不放用户输入/工具参数）
            title: 卡片标题（与最终回复卡片一致，替换时标题不跳变）
            status: 底部状态文本，默认“处理中”，失败时传“处理失败”避免仍显示处理中
            quoted_query: 可选，原始问题内容；提供时在阶段描述前展示【原始问题】区块，
                与 ai_reply_card 的 quoted_query 展示保持一致（用于点踩后重新生成）
        """
        builder = cls(title=title, template="wathet")
        if quoted_query:
            quoted = cls._convert_markdown_for_feishu(quoted_query.strip())
            builder.add_markdown(f"**【原始问题】**\n{quoted}")
            builder.add_hr()
        builder.add_markdown(stage_text)
        builder.add_note(f"{status} | 更新时间: {datetime.now().strftime('%H:%M:%S')}")
        return builder.build_card()
