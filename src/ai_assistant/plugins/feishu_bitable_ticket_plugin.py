"""
飞书多维表格工单插件

实现基于飞书多维表格的工单系统，支持字段提取、附件上传和记录链接生成
"""
import json
import requests
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple
from loguru import logger

from ai_assistant.plugins.ticket_plugin_base import TicketPluginBase


class FeishuBitableTicketPlugin(TicketPluginBase):
    """飞书多维表格工单插件"""

    def __init__(self, config: Dict[str, Any]):
        """
        初始化飞书多维表格工单插件

        Args:
            config: 插件配置，包含:
                - app_id: 飞书应用 App ID
                - app_secret: 飞书应用 App Secret
                - base_url: 飞书 API 地址
                - domain: 飞书多维表格网页访问域名
                - base_id: 多维表格 base_id
                - table_id: 多维表格 table_id
                - view_id: 多维表格默认视图 view_id
                - field_mapping: 字段映射配置
        """
        self.app_id = config.get("app_id")
        self.app_secret = config.get("app_secret")
        self.base_url = config.get("base_url")
        self.domain = config.get("domain")
        self.base_id = config.get("base_id")
        self.table_id = config.get("table_id")
        self.view_id = config.get("view_id")
        self.field_mapping = config.get("field_mapping", {})

        self.access_token: Optional[str] = None
        self.token_expires_at: float = 0

        # 创建 Session，禁用代理
        self.session = requests.Session()
        self.session.trust_env = False

    def get_name(self) -> str:
        """获取插件名称"""
        return "feishu_bitable"

    def get_button_config(self) -> Dict[str, Any]:
        """获取"转工单"按钮配置"""
        return {
            "text": "📋 转工单",
            "type": "primary",
        }

    def _get_tenant_access_token(self) -> Optional[str]:
        """获取飞书 tenant_access_token"""
        import time

        # 检查 token 是否有效（提前 5 分钟刷新）
        if self.access_token and time.time() < self.token_expires_at - 300:
            return self.access_token

        try:
            url = f"{self.base_url}/open-apis/auth/v3/tenant_access_token/internal"
            payload = {"app_id": self.app_id, "app_secret": self.app_secret}

            response = self.session.post(
                url, json=payload, proxies={"http": None, "https": None}, timeout=10
            )
            response.raise_for_status()
            result = response.json()

            if result.get("code") == 0:
                self.access_token = result.get("tenant_access_token")
                # 飞书 token 有效期为 2 小时（7200 秒）
                self.token_expires_at = time.time() + 7200
                logger.debug("飞书 token 获取成功")
                return self.access_token
            else:
                logger.error(f"获取飞书 token 失败: {result}")
                return None
        except Exception as e:
            logger.error(f"获取飞书 token 异常: {e}")
            return None

    def _extract_ticket_fields_by_ai(
        self,
        user_question: str,
        chat_name: Optional[str],
        user_name: str,
        ai_provider,
    ) -> Optional[Dict[str, Any]]:
        """
        使用大模型从用户问题中提取工单字段

        Args:
            user_question: 用户问题
            chat_name: 群名（可选）
            user_name: 用户名
            ai_provider: AI Provider 实例

        Returns:
            提取的字段字典，失败返回 None
        """
        try:
            # 检查是否有 _call_subcall 方法（Anthropic Provider）
            if not hasattr(ai_provider, '_call_subcall'):
                logger.info("AI Provider 不支持子调用，跳过字段提取")
                return None

            system_prompt = """你是飞书工单字段提取专家。请从用户问题中提取以下字段：

1. 所在区域：用户所在的法院、地区或组织名称
2. 案号或时间段或关键词：案件编号、时间范围、或问题关键词
3. 问题详细描述：用户遇到的具体问题
4. 系统版本：提到的系统版本号（如"4.3.6"）

如果某个字段无法从问题中提取，输出 null。

输出 JSON 格式：
{
  "area": "所在区域或null",
  "case_or_keyword": "案号/时间段/关键词或null",
  "description": "问题详细描述",
  "version": "系统版本或null"
}"""

            user_content = f"""群名: {chat_name or "无（私聊）"}
用户名: {user_name}
用户问题: {user_question}

请提取工单字段（JSON 格式）："""

            # 构建消息（不再使用 prefill）
            messages = [
                {"role": "user", "content": user_content},
            ]

            # 调用 AI Provider 的子调用方法（走二级模型，这是简单的结构化提取任务）
            text = ai_provider._call_subcall(
                system_prompt=system_prompt,
                messages=messages,
                # 4096 而非 500：Compatibility 端点（如 DeepSeek）的 thinking tokens 也计入 max_tokens
                max_tokens=4096,
                subcall="ticket_field_extraction",
                model=getattr(ai_provider, 'secondary_model', None),
            )

            # 解析 JSON（剥离可能的代码块）
            from ai_assistant.core.ai_provider import extract_first_json_object
            json_str = extract_first_json_object(text)
            fields = json.loads(json_str)
            logger.info(f"AI 提取工单字段成功: {fields}")
            return fields

        except Exception as e:
            logger.warning(f"AI 提取工单字段失败: {e}")
            return None

    def _build_ticket_fields(
        self,
        user_question: str,
        chat_name: Optional[str],
        user_name: str,
        user_id: str,
        ai_fields: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """
        构建工单字段（AI 提取 + 降级规则）

        Args:
            user_question: 用户问题
            chat_name: 群名（可选）
            user_name: 用户名
            user_id: 用户 open_id（用于人员字段）
            ai_fields: AI 提取的字段（可能为 None）

        Returns:
            多维表格字段字典
        """
        # 降级规则
        area = chat_name if chat_name else user_name
        case_or_keyword = user_question
        description = user_question
        version = "无"

        # AI 提取成功时覆盖（只覆盖非 null 的字段）
        if ai_fields:
            if ai_fields.get("area"):
                area = ai_fields["area"]
            if ai_fields.get("case_or_keyword"):
                case_or_keyword = ai_fields["case_or_keyword"]
            if ai_fields.get("description"):
                description = ai_fields["description"]
            if ai_fields.get("version"):
                version = ai_fields["version"]

        # 构建字段字典
        fields = {
            self.field_mapping.get("area", "所在区域"): area,
            self.field_mapping.get("case_or_keyword", "案号或时间段或关键词"): case_or_keyword,
            self.field_mapping.get("description", "问题详细描述"): description,
            self.field_mapping.get("version", "系统版本"): version,
        }

        # 人员字段使用飞书格式（对象数组）
        contact_person_field = self.field_mapping.get("contact_person", "联系人")
        fields[contact_person_field] = [
            {"id": user_id, "type": "openId"}
        ]

        return fields

    def _upload_file(self, file_path: str) -> Optional[str]:
        """
        上传单个文件到飞书，获取 file_token

        参考：D:\source\awesome-script\feishu\multi-table\testMultiTableAccess.py

        Args:
            file_path: 本地文件路径

        Returns:
            file_token，失败返回 None
        """
        try:
            token = self._get_tenant_access_token()
            if not token:
                logger.error("无法获取 access token，上传文件失败")
                return None

            path = Path(file_path)
            if not path.exists():
                logger.error(f"文件不存在: {file_path}")
                return None

            file_size = path.stat().st_size

            # 使用自定义飞书环境的 API 地址
            url = f"{self.base_url}/open-apis/drive/v1/medias/upload_all"

            with open(path, "rb") as f:
                response = self.session.post(
                    url,
                    headers={"Authorization": f"Bearer {token}"},
                    data={
                        "file_name": path.name,
                        "parent_type": "bitable_file",
                        "parent_node": self.base_id,
                        "size": str(file_size),
                    },
                    files={"file": (path.name, f)},
                    timeout=30,
                )

            response.raise_for_status()
            result = response.json()

            if result.get("code") == 0:
                file_token = result["data"]["file_token"]
                logger.info(f"文件上传成功: {path.name} -> {file_token}")
                return file_token
            else:
                logger.error(f"文件上传失败: {result}")
                return None

        except Exception as e:
            logger.error(f"上传文件异常: {file_path}, {e}", exc_info=True)
            return None

    def _upload_attachments(
        self, images: List[str], log_files: List[str]
    ) -> List[Dict[str, str]]:
        """
        上传附件到飞书，返回 file_token 列表

        参考：D:\source\awesome-script\feishu\multi-table\testMultiTableAccess.py
        附件字段格式：[{"file_token": "xxx"}, {"file_token": "yyy"}]

        Args:
            images: 图片文件路径列表
            log_files: 日志文件路径列表

        Returns:
            附件 token 列表，格式: [{"file_token": "xxx"}, {"file_token": "yyy"}]
        """
        logger.info(f"开始上传附件: images={len(images)}, log_files={len(log_files)}")
        attachment_tokens = []

        # 上传图片
        for file_path in images:
            try:
                logger.debug(f"上传图片: {file_path}")
                file_token = self._upload_file(file_path)
                if file_token:
                    attachment_tokens.append({"file_token": file_token})
                    logger.info(f"图片上传成功: {file_path} -> {file_token}")
                else:
                    logger.warning(f"图片上传失败: {file_path}")
            except Exception as e:
                logger.error(f"图片上传异常: {file_path}, error={e}", exc_info=True)

        # 上传日志文件
        for file_path in log_files:
            try:
                logger.debug(f"上传日志文件: {file_path}")
                file_token = self._upload_file(file_path)
                if file_token:
                    attachment_tokens.append({"file_token": file_token})
                    logger.info(f"日志文件上传成功: {file_path} -> {file_token}")
                else:
                    logger.warning(f"日志文件上传失败: {file_path}")
            except Exception as e:
                logger.error(f"日志文件上传异常: {file_path}, error={e}", exc_info=True)

        logger.info(f"附件上传完成: 总数={len(attachment_tokens)}")
        return attachment_tokens

    def _create_record(self, fields: Dict[str, Any]) -> Optional[str]:
        """
        调用飞书多维表格 API 创建记录

        Args:
            fields: 记录字段

        Returns:
            record_id，失败返回 None
        """
        try:
            token = self._get_tenant_access_token()
            if not token:
                logger.error("无法获取 access token，创建记录失败")
                return None

            url = f"{self.base_url}/open-apis/bitable/v1/apps/{self.base_id}/tables/{self.table_id}/records"
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            }

            # 增加调试日志
            logger.debug(f"创建工单字段: {fields}")
            attachment_field = self.field_mapping.get("attachment", "附件")
            if attachment_field in fields:
                logger.info(f"附件字段值: {fields[attachment_field]}")

            response = self.session.post(
                url, headers=headers, json={"fields": fields}, timeout=10
            )
            response.raise_for_status()
            result = response.json()

            if result.get("code") == 0:
                record_id = result["data"]["record"]["record_id"]
                logger.info(f"工单创建成功: record_id={record_id}")
                return record_id
            else:
                logger.error(f"工单创建失败: {result}")
                return None

        except Exception as e:
            logger.error(f"创建工单异常: {e}", exc_info=True)
            return None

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
            chat_name: 群名（可选）
            user_name: 用户名
            user_id: 用户 open_id（用于人员字段）
            images: 图片文件路径列表
            log_files: 日志文件路径列表
            ai_provider: AI Provider 实例（用于字段提取）

        Returns:
            (成功标志, 工单链接或错误信息)
        """
        try:
            # 1. AI 提取字段
            ai_fields = None
            if ai_provider:
                try:
                    ai_fields = self._extract_ticket_fields_by_ai(
                        user_question, chat_name, user_name, ai_provider
                    )
                except Exception as e:
                    logger.warning(f"AI 提取工单字段失败，使用降级规则: {e}")

            # 2. 构建字段
            fields = self._build_ticket_fields(
                user_question, chat_name, user_name, user_id, ai_fields
            )

            # 3. 上传附件
            if images or log_files:
                attachment_tokens = self._upload_attachments(
                    images or [], log_files or []
                )
                if attachment_tokens:
                    attachment_field = self.field_mapping.get("attachment", "附件")
                    fields[attachment_field] = attachment_tokens

            # 4. 创建记录
            record_id = self._create_record(fields)
            if not record_id:
                return False, "创建工单失败，请稍后再试"

            # 5. 返回成功信息（包含工单编号和提示）
            message = (
                f"工单创建成功（工单编号：{record_id}）\n\n"
                f"问题描述：{user_question[:100]}{'...' if len(user_question) > 100 else ''}\n\n"
                f"您将收到飞书多维表格的通知，点击通知中的链接可查看详情。"
            )
            return True, message

        except Exception as e:
            logger.error(f"创建工单失败: {e}", exc_info=True)
            return False, str(e)
