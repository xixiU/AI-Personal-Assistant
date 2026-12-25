"""
飞书机器人 API 适配器

基于飞书开放平台 API 实现消息接收和发送
飞书卡片消息文档:https://open.feishu.cn/document/feishu-cards/card-callback-communication#c98c3220
消息卡片有1.0格式的，还有2.0格式的
"""
import json
import time
import base64
import hashlib
import threading
import requests
from typing import List, Optional, Dict, Any
from datetime import datetime
from loguru import logger

from ai_assistant.adapters.base import IMAdapter
from ai_assistant.core.models import Message, Content


class FeishuBotAdapter(IMAdapter):
    """飞书机器人 API 适配器"""

    def __init__(self, config: Dict[str, Any]):
        """
        初始化飞书机器人适配器

        Args:
            config: 配置字典，包含 app_id, app_secret 等
        """
        self.bot_config = config  # 保存完整配置供其他模块访问
        self.app_id = config.get("app_id", "")
        self.app_secret = config.get("app_secret", "")
        self.verification_token = config.get("verification_token", "")
        self.encrypt_key = config.get("encrypt_key", "")
        self.base_url = config.get("base_url", "https://open.feishu.cn")  # 支持私有化部署
        self.allowed_chats = config.get("allowed_chats", [])
        self.allowed_users = config.get("allowed_users", [])

        self.tenant_access_token = None
        self.token_expire_time = 0

        # 存储最新接收的消息（由 webhook 服务器设置）
        self.latest_message = None
        self.latest_event = None

        # 欢迎消息配置
        self.welcome_message = config.get("welcome_message", "")

        # Context Manager 引用（由外部设置）
        self.context_manager = None

        # 消息映射缓存（飞书 message_id -> chat_history record_id）
        # 供反馈按钮点击时反查对应的对话历史记录主键
        self.message_cache: Dict[str, str] = {}
        self._cache_lock = threading.Lock()

        # 用户昵称缓存（open_id -> name），避免反馈时重复调用飞书通讯录 API
        self._user_name_cache: Dict[str, str] = {}

        # 历史消息回溯配置（支持"先发图、后发文字"场景）
        self.lookback_count = config.get("lookback_count", 5)

        # 消息编辑事件开关（im.message.updated_v1）
        self.handle_message_updated = config.get("handle_message_updated", True)

        # 编辑事件去重：message_id -> 已处理过的内容指纹集合。
        # 用户连续修改一条消息会推多个 updated_v1；飞书自身也可能重投同一事件。
        # 只按 message_id 去重会漏掉"改了两次、两次都该答"的情况，
        # 因此用 (message_id, content 指纹) 作为键，内容真变了才放行。
        self._updated_msg_fingerprints: Dict[str, set] = {}
        self._updated_lock = threading.Lock()
        self._updated_fp_max_keys = 500  # 上限，防长跑内存增长

        # 日志文件管理器（由 main.py 注入；None 表示不处理文件附件）
        self.log_file_manager = config.get("log_file_manager")

        # 用户管理器和历史管理器（由外部注入，用于 /我 命令）
        self.user_manager = None
        self.chat_history_manager = None
        self.feedback_manager_ref = None
        self.assistant = None  # AIAssistant 实例引用

        # 工单插件（延迟加载）
        self._ticket_plugin = None
        self._ticket_plugin_loaded = False

    def _load_ticket_plugin(self):
        """延迟加载工单插件（避免循环导入）"""
        if self._ticket_plugin_loaded:
            return self._ticket_plugin

        self._ticket_plugin_loaded = True

        try:
            # 获取插件配置
            if not self.assistant or not hasattr(self.assistant, 'config'):
                logger.warning("无法加载工单插件：assistant 或 config 未设置")
                return None

            ticket_config = getattr(self.assistant.config, 'ticket_plugin', None)
            if not ticket_config:
                logger.info("工单插件未配置")
                return None

            # 统一配置：仅 custom 模式走插件加载；simple 模式为 URL 跳转
            if ticket_config.get("mode", "custom") != "custom":
                logger.info(f"工单模式为 {ticket_config.get('mode')}，无需加载插件")
                return None

            # 新结构：custom: {plugin_type, config}；兼容旧的平铺结构
            custom = ticket_config.get("custom") or {}
            plugin_type = custom.get("plugin_type") or ticket_config.get("plugin_type")
            if not plugin_type:
                logger.warning("工单插件配置缺少 plugin_type")
                return None

            plugin_config = dict(
                custom.get("config") or ticket_config.get(plugin_type) or {}
            )

            logger.debug(f"工单插件配置读取成功: enabled={ticket_config.get('enabled')}, plugin_type={plugin_type}")

            # 加载插件
            from ai_assistant.plugins.ticket_plugin_loader import TicketPluginLoader

            # 注入飞书凭证（避免配置重复）
            if plugin_type == "feishu_bitable":
                plugin_config.setdefault("app_id", self.app_id)
                plugin_config.setdefault("app_secret", self.app_secret)
                plugin_config.setdefault("base_url", self.base_url)
                logger.debug(f"注入飞书凭证: app_id={self.app_id}, base_url={self.base_url}")

            loader_config = {
                "enabled": ticket_config.get("enabled", False),
                "plugin_type": plugin_type,
                plugin_type: plugin_config,
            }
            self._ticket_plugin = TicketPluginLoader.load_plugin(loader_config)
            if self._ticket_plugin:
                logger.info(f"工单插件加载成功: {self._ticket_plugin.get_name()}")
            else:
                logger.warning("工单插件加载失败：TicketPluginLoader.load_plugin() 返回 None")
            return self._ticket_plugin

        except Exception as e:
            logger.error(f"加载工单插件失败: {e}", exc_info=True)
            return None

    def _get_ticket_button_config(self) -> Dict[str, Any]:
        """获取工单按钮配置（从 assistant.config 读取）"""
        if not self.assistant or not hasattr(self.assistant, 'config'):
            return {"enabled": False, "text": "📋 提交工单", "url": ""}
        cfg = self.assistant.config
        if hasattr(cfg, 'get_ticket_button_config'):
            return cfg.get_ticket_button_config()
        return {"enabled": False, "text": "📋 提交工单", "url": ""}

    def _resolve_ticket_button_args(self, record_id: Optional[str]) -> Dict[str, Any]:
        """解析卡片工单按钮参数（简单模式与自定义插件模式互斥）

        - 简单模式生效（enabled 且 url 非空）：只渲染 URL 跳转按钮，record_id 置空，
          避免同时出现"📋 转工单"插件按钮造成重复
        - 否则：ticket_button_config 为空配置，record_id 原样透传，由插件按钮接管
        """
        ticket_config = self._get_ticket_button_config()
        simple_active = bool(ticket_config.get("enabled") and ticket_config.get("url"))
        return {
            "record_id": None if simple_active else record_id,
            "ticket_button_config": ticket_config,
        }

    def _async_create_ticket(self, record_id: str, user_id: str, user_name: str, chat_id: str):
        """
        异步创建工单并私信通知结果

        Args:
            record_id: 对话历史记录 ID
            user_id: 用户 open_id
            user_name: 用户名
            chat_id: 群聊 ID
        """
        try:
            # 1. 加载工单插件
            ticket_plugin = self._load_ticket_plugin()
            if not ticket_plugin:
                self._send_ticket_result_notification(user_id, False, "工单功能未启用")
                return

            # 2. 查询对话历史（使用已有实例，避免重复初始化）
            if not self.chat_history_manager:
                self._send_ticket_result_notification(user_id, False, "对话历史管理器未初始化")
                return

            history_record = self.chat_history_manager.get_record_by_id(record_id)

            if not history_record:
                self._send_ticket_result_notification(user_id, False, "无法找到原始消息")
                return

            # 3. 获取用户问题和附件
            user_question = history_record.get("query", "")

            # 从 metadata 中提取附件信息
            metadata = history_record.get("metadata", {})
            images = metadata.get("images", []) if metadata else []
            log_files = metadata.get("log_files", []) if metadata else []

            # 增加调试日志（排查附件问题）
            logger.debug(f"工单附件信息: record_id={record_id}, metadata={metadata}")
            logger.info(f"准备创建工单: 用户问题长度={len(user_question)}, 图片数={len(images)}, 日志文件数={len(log_files)}")

            # 4. 获取群名
            chat_name = None
            if chat_id:
                chat_info = self.get_chat_info(chat_id)
                if chat_info:
                    chat_name = chat_info.get("name")

            # 5. 创建工单
            success, result = ticket_plugin.create_ticket(
                user_question=user_question,
                chat_name=chat_name,
                user_name=user_name,
                user_id=user_id,
                images=images,
                log_files=log_files,
                ai_provider=self.assistant.ai_provider if hasattr(self.assistant, 'ai_provider') else None,
            )

            # 6. 发送私信通知
            self._send_ticket_result_notification(user_id, success, result)

        except Exception as e:
            logger.error(f"异步创建工单失败: {e}", exc_info=True)
            self._send_ticket_result_notification(user_id, False, f"创建失败：{str(e)}")

    def _send_ticket_result_notification(self, user_id: str, success: bool, result: str):
        """
        发送工单创建结果私信通知

        Args:
            user_id: 用户 open_id
            success: 是否成功
            result: 工单链接或错误信息
        """
        try:
            if success:
                # result 现在是提示信息，不是 URL
                content = f"✅ {result}"
            else:
                # 失败：发送错误信息
                content = f"❌ 工单创建失败\n\n错误信息：{result}\n\n请联系管理员或稍后重试"

            # 构建私信消息（参考飞书 API 正确格式）
            token = self.get_tenant_access_token()
            url = f"{self.base_url}/open-apis/im/v1/messages"
            params = {"receive_id_type": "open_id"}
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            }
            payload = {
                "receive_id": user_id,
                "msg_type": "text",
                "content": json.dumps({"text": content}),
            }

            response = requests.post(url, headers=headers, params=params, json=payload, timeout=10)
            response.raise_for_status()
            result_data = response.json()

            if result_data.get("code") == 0:
                logger.info(f"工单创建结果已私信通知: user_id={user_id}, success={success}")
            else:
                logger.error(f"发送工单结果私信失败: {result_data}")

        except Exception as e:
            logger.error(f"发送工单结果私信异常: {e}", exc_info=True)

    def _async_regenerate_answer(
        self,
        record_id: str,
        feedback_text: str,
        user_id: str,
        user_name: str,
        chat_id: str,
    ):
        """
        后台异步重新生成答案（基于用户点踩反馈）

        工作流程：
        1. 新发一条进度卡片，展示"正在重新生成..."
        2. 查询原始对话记录（query/answer）
        3. 构造三轮消息：原问题 → 原回答 → 反馈指令
        4. 设置进度回调，实时更新进度卡片
        5. 调用 AI provider 重新生成答案
        6. PATCH 进度卡片为最终答案
        7. 失败时 PATCH 进度卡片为失败提示

        Args:
            record_id: 原始记录 ID
            feedback_text: 用户反馈内容（可为空）
            user_id: 用户 ID
            user_name: 用户名
            chat_id: 会话 ID（从 context.open_chat_id 获取）
        """
        from datetime import datetime
        from ai_assistant.core.models import Message, Content
        from ai_assistant.core.trace_context import with_new_trace_id, set_trace_id
        from ai_assistant.utils.feishu_message import FeishuMessageBuilder
        from ai_assistant.core.progress_context import set_progress_callback, reset_progress_callback

        # 新建 trace_id，便于日志追踪
        trace_id = with_new_trace_id()
        set_trace_id(trace_id)
        logger.info(
            f"🔄 开始重新生成答案: record_id={record_id}, chat_id={chat_id}, "
            f"trace_id={trace_id}, feedback_len={len(feedback_text or '')}"
        )

        # 进度卡片 message_id（用于后续 PATCH 更新）
        progress_message_id = None
        progress_token = None
        # 异常兜底时可能尚未赋值（如查询历史记录阶段就失败），提前初始化
        original_query = ""
        regen_title = "🔄 根据您的反馈重新生成的答案"

        try:
            # 1. 查询原始记录
            if not self.chat_history_manager:
                logger.error("对话历史管理器未初始化")
                self._send_error_message_to_chat(chat_id, "系统配置错误")
                return

            history_record = self.chat_history_manager.get_record_by_id(record_id)
            if not history_record:
                logger.error(f"❌ 原始记录不存在: record_id={record_id}")
                self._send_error_message_to_chat(chat_id, "无法找到原始消息")
                return

            original_query = history_record.get("query", "")
            original_answer = history_record.get("answer", "")
            metadata_dict = history_record.get("metadata", {})

            if not original_query:
                logger.error(f"❌ 原始问题为空: record_id={record_id}")
                self._send_error_message_to_chat(chat_id, "原始问题为空")
                return

            # 从 metadata 中提取原始问题的附件（图片、日志文件等）
            images = metadata_dict.get("images", []) if metadata_dict else []
            log_files = metadata_dict.get("log_files", []) if metadata_dict else []

            logger.info(
                f"准备重新生成: record_id={record_id}, "
                f"query_len={len(original_query)}, images={len(images)}, log_files={len(log_files)}"
            )

            # 2. 构造重新生成的消息列表（三轮对话）
            # 第一条用户消息：包含完整的原始问题（文本 + 图片 + 日志文件）
            first_user_contents = [Content(type="text", data=original_query)]

            # 添加图片内容块（从保存的文件路径重新读取）
            for image_path in images:
                try:
                    import base64
                    with open(image_path, 'rb') as f:
                        image_bytes = f.read()
                    image_b64 = base64.b64encode(image_bytes).decode('utf-8')

                    # 推断 media_type
                    if image_path.lower().endswith('.png'):
                        media_type = 'image/png'
                    elif image_path.lower().endswith(('.jpg', '.jpeg')):
                        media_type = 'image/jpeg'
                    elif image_path.lower().endswith('.gif'):
                        media_type = 'image/gif'
                    elif image_path.lower().endswith('.webp'):
                        media_type = 'image/webp'
                    else:
                        media_type = 'image/png'  # 默认

                    first_user_contents.append(Content(
                        type="image",
                        data={"data": image_b64, "media_type": media_type, "path": image_path}
                    ))
                    logger.debug(f"已添加图片到重新生成消息: {image_path}")
                except Exception as e:
                    logger.warning(f"读取图片文件失败（跳过）: {image_path}, error={e}")

            # 添加日志文件内容块（从保存的文件路径重新读取）
            for log_file_path in log_files:
                try:
                    with open(log_file_path, 'r', encoding='utf-8', errors='ignore') as f:
                        log_text = f.read()

                    import os
                    file_name = os.path.basename(log_file_path)

                    first_user_contents.append(Content(
                        type="log_file",
                        data={
                            "name": file_name,
                            "path": log_file_path,
                            "text": log_text,
                            "note": "重新生成时读取的原始附件"
                        }
                    ))
                    logger.debug(f"已添加日志文件到重新生成消息: {log_file_path}")
                except Exception as e:
                    logger.warning(f"读取日志文件失败（跳过）: {log_file_path}, error={e}")

            # 默认反馈指令（用户未填写具体原因时）
            if not feedback_text or not feedback_text.strip():
                feedback_instruction = "未填写具体原因，请重新审视问题并给出更准确的回答"
            else:
                feedback_instruction = f"{feedback_text.strip()}。请针对这个反馈重新作答"

            regen_prompt = f"上面的回答不够准确。用户反馈：{feedback_instruction}"

            messages = [
                Message(
                    role="user",
                    content=first_user_contents,  # 完整的原始问题（文本 + 图片 + 日志）
                    timestamp=datetime.now()
                ),
                Message(
                    role="assistant",
                    content=[Content(type="text", data=original_answer)],
                    timestamp=datetime.now()
                ),
                Message(
                    role="user",
                    content=[Content(type="text", data=regen_prompt)],
                    timestamp=datetime.now()
                )
            ]

            logger.info(
                f"构造重新生成消息: 原问题长度={len(original_query)}, "
                f"原回答长度={len(original_answer)}, 反馈长度={len(feedback_text or '')}"
            )

            # 3. 新发进度卡片，展示"正在重新生成..."
            # 标题与最终卡片一致，避免进度卡片 → 最终答案时标题跳变
            progress_payload = FeishuMessageBuilder.progress_card(
                stage_text="🔄 已收到您的反馈，正在重新生成更准确的答案...",
                title=regen_title,
                status="⏳ 重新生成中",
                quoted_query=original_query,
            )
            send_result = self._send_card_to_chat(chat_id, progress_payload)
            if isinstance(send_result, tuple):
                success, progress_message_id = send_result
            else:
                success, progress_message_id = bool(send_result), None

            if not success or not progress_message_id:
                logger.warning("进度卡片发送失败，降级为静默生成")
                # 降级：不展示进度，直接生成后发送结果
                progress_message_id = None
            else:
                logger.info(f"✅ 进度卡片已发送: message_id={progress_message_id}")

            # 4. 设置进度回调（复用与正常回答一致的进度展示格式）
            if progress_message_id and self.assistant:
                try:
                    progress_callback = self._make_regen_progress_callback(
                        progress_message_id, original_query, regen_title
                    )
                    progress_token = set_progress_callback(progress_callback)
                    logger.info("✅ 进度回调已设置")
                except Exception as e:
                    logger.warning(f"设置进度回调失败（不影响生成）: {e}")

            # 5. 调用 AI 重新生成
            if not self.assistant or not hasattr(self.assistant, 'ai_provider'):
                logger.error("AI Provider 未初始化")
                if progress_message_id:
                    self._patch_progress_card(
                        progress_message_id, "系统配置错误", status="⚠️ 生成失败",
                        title=regen_title, quoted_query=original_query,
                    )
                else:
                    self._send_error_message_to_chat(chat_id, "系统配置错误")
                return

            reply, new_record_id, metadata = self.assistant.ai_provider.call(
                messages,
                session_id=chat_id,
                source="feishu",
                user_id=user_id,
                user_name=user_name,
            )

            # 6. 记录映射关系（用于追溯）
            elapsed = metadata.get("elapsed_time", 0)
            logger.info(
                f"✅ 重新生成完成: original_record_id={record_id}, new_record_id={new_record_id}, "
                f"mode={metadata.get('mode')}, elapsed={elapsed:.2f}s"
            )

            # 7. 检查是否生成失败
            if metadata.get("error"):
                error_type = metadata.get("error")
                logger.error(f"❌ 重新生成失败: error={error_type}, reply_preview={reply[:200]}")
                if progress_message_id:
                    self._patch_progress_card(
                        progress_message_id,
                        f"重新生成失败：{error_type}",
                        status="⚠️ 生成失败",
                        title=regen_title,
                        quoted_query=original_query,
                    )
                else:
                    self._send_error_message_to_chat(chat_id, f"重新生成失败：{error_type}")
                return

            # 8. 查询新记录的所有反馈（理论上新记录刚创建还没有反馈，但为了代码一致性仍查询）
            if not self.feedback_manager_ref:
                feedbacks = []
            else:
                feedbacks = self.feedback_manager_ref.get_feedbacks_by_record_id(new_record_id)

            # 9. 构建最终答案卡片（带"根据反馈重新生成"标识，与原始回答区分）
            # quoted_query 让卡片先展示【原始问题】再展示【重新生成的答案】，
            # 原始回答卡片保持不动（不 PATCH 原消息），用户可自行对比两份答案
            final_payload = FeishuMessageBuilder.ai_reply_card(
                reply_text=reply,
                title=regen_title,
                message_id="placeholder",
                elapsed_time=metadata.get("elapsed_time"),
                tool_rounds=metadata.get("tool_rounds"),
                doc_count=metadata.get("doc_count"),
                mode=metadata.get("mode"),
                feedbacks=feedbacks,
                quoted_query=original_query,
                **self._resolve_ticket_button_args(new_record_id),
            )

            # 10. PATCH 进度卡片为最终答案（如果有进度卡片）
            if progress_message_id:
                success = self._patch_card(progress_message_id, final_payload)
                if success:
                    # 缓存 message_id → record_id 映射
                    if new_record_id:
                        self.cache_message_record(progress_message_id, new_record_id)
                        try:
                            if self.chat_history_manager:
                                self.chat_history_manager.update_message_id(
                                    new_record_id, progress_message_id
                                )
                        except Exception as e:
                            logger.warning(f"更新新记录 message_id 失败（不影响发送）: {e}")
                    logger.info(
                        f"✅ 进度卡片已更新为最终答案: message_id={progress_message_id}, "
                        f"new_record_id={new_record_id}"
                    )
                else:
                    logger.error(f"❌ PATCH 进度卡片失败，降级为新发消息")
                    # 降级：新发消息
                    send_result = self._send_card_to_chat(chat_id, final_payload)
                    if isinstance(send_result, tuple):
                        success, new_message_id = send_result
                    else:
                        success, new_message_id = bool(send_result), None
                    if success and new_message_id and new_record_id:
                        self.cache_message_record(new_message_id, new_record_id)
            else:
                # 没有进度卡片（发送失败），新发消息
                send_result = self._send_card_to_chat(chat_id, final_payload)
                if isinstance(send_result, tuple):
                    success, new_message_id = send_result
                else:
                    success, new_message_id = bool(send_result), None
                if success and new_message_id and new_record_id:
                    self.cache_message_record(new_message_id, new_record_id)
                    logger.info(
                        f"✅ 新消息发送成功: chat_id={chat_id}, "
                        f"new_record_id={new_record_id}, new_message_id={new_message_id}"
                    )
                else:
                    logger.error(f"❌ 新消息发送失败: chat_id={chat_id}")

        except Exception as e:
            logger.error(f"❌ 重新生成答案异常: {e}", exc_info=True)
            if progress_message_id:
                self._patch_progress_card(
                    progress_message_id,
                    f"重新生成失败：{str(e)[:100]}",
                    status="⚠️ 生成失败",
                    title=regen_title,
                    quoted_query=original_query,
                )
            else:
                self._send_error_message_to_chat(chat_id, f"重新生成失败：{str(e)[:100]}")
        finally:
            # 重置进度回调（防止线程复用时串到下一个请求）
            if progress_token is not None:
                reset_progress_callback(progress_token)

    def _send_card_to_chat(self, chat_id: str, card_payload: dict) -> tuple:
        """
        发送卡片消息到 chat

        Args:
            chat_id: 会话 ID（从 context.open_chat_id 获取）
            card_payload: 卡片 payload（由 FeishuMessageBuilder 生成）

        Returns:
            (是否发送成功, 新消息 message_id 或 None) 二元组
        """
        try:
            token = self.get_tenant_access_token()
            url = f"{self.base_url}/open-apis/im/v1/messages"
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json"
            }
            params = {"receive_id_type": "chat_id"}
            payload = {
                "receive_id": chat_id,
                "msg_type": card_payload["msg_type"],
                "content": card_payload["content"]
            }

            logger.debug(f"发送卡片消息到 chat_id={chat_id}")
            response = requests.post(url, headers=headers, json=payload, params=params, timeout=10)
            response.raise_for_status()

            result = response.json()
            if result.get("code") == 0:
                message_id = (result.get("data") or {}).get("message_id")
                logger.info(f"卡片消息发送成功: chat_id={chat_id}, message_id={message_id}")
                return True, message_id
            else:
                logger.warning(f"卡片消息发送失败: code={result.get('code')}, msg={result.get('msg')}")
                return False, None
        except Exception as e:
            logger.error(f"发送卡片消息失败: {e}", exc_info=True)
            return False, None

    def _make_regen_progress_callback(
        self,
        progress_message_id: str,
        quoted_query: str,
        title: str,
    ):
        """
        构造重新生成答案的进度回调（节流：同一阶段不重复刷新，两次刷新间隔 >= 2 秒）

        沿用与正常回答相同的进度文案格式（见 main.py._make_feishu_progress_callback），
        每次更新都通过 quoted_query 保留【原始问题】区块，避免进度卡片丢失上下文。
        """
        import time as _time
        import threading
        min_interval = 2.0
        state = {"last_ts": 0.0, "last_detail": None, "step": 0}
        # 文档检索在前置线程池上报进度，与主线程工具循环不同线程，加锁保护 state
        lock = threading.Lock()

        def _callback(stage: str, detail: str) -> None:
            with lock:
                state["step"] += 1
                now = _time.time()
                if detail == state["last_detail"] or now - state["last_ts"] < min_interval:
                    return
                state["last_ts"] = now
                state["last_detail"] = detail
                step = state["step"]
            if stage == "tool":
                text = f"🔍 正在排查…（第 {step} 步：调用 {detail}）"
            elif stage == "retrieval":
                text = f"📚 {detail}"
            else:
                text = f"⏳ 处理中…（{detail or stage}）"
            self._patch_progress_card(
                progress_message_id,
                text,
                status="⏳ 重新生成中",
                title=title,
                quoted_query=quoted_query,
            )

        return _callback

    def _patch_card(self, message_id: str, card_payload: dict, timeout: int = 3) -> bool:
        """
        更新已发送消息卡片（PATCH 接口）

        Args:
            message_id: 要更新的卡片消息 ID（_send_card_to_chat 返回）
            card_payload: 卡片 payload（由 FeishuMessageBuilder 生成）
            timeout: 请求超时（秒），短超时避免拖慢主流程

        Returns:
            是否更新成功
        """
        try:
            from ai_assistant.utils.feishu_message import FeishuMessageBuilder
            token = self.get_tenant_access_token()
            return FeishuMessageBuilder.patch(
                self.base_url, token, message_id, card_payload, timeout=timeout
            )
        except Exception as e:
            logger.warning(f"更新卡片失败（不影响主流程）: message_id={message_id}, {e}")
            return False

    def _patch_progress_card(
        self,
        message_id: str,
        stage_text: str,
        status: str = "⏳ 处理中",
        title: str = "🤖 AI 助手回复",
        quoted_query: Optional[str] = None,
        timeout: int = 3,
    ) -> bool:
        """
        更新进度卡片（PATCH 接口）

        Args:
            message_id: 进度卡片消息 ID
            stage_text: 当前阶段描述
            status: 底部状态文本
            title: 卡片标题
            quoted_query: 可选，原始问题内容（展示【原始问题】区块）
            timeout: 请求超时（秒）

        Returns:
            是否更新成功
        """
        from ai_assistant.utils.feishu_message import FeishuMessageBuilder
        payload = FeishuMessageBuilder.progress_card(
            stage_text, title=title, status=status, quoted_query=quoted_query
        )
        return self._patch_card(message_id, payload, timeout=timeout)

    def _send_error_message_to_chat(self, chat_id: str, error_msg: str):
        """
        发送错误提示消息到 chat（用于异步任务失败场景）

        Args:
            chat_id: 会话 ID（从 context.open_chat_id 获取）
            error_msg: 错误信息
        """
        try:
            # 发送简短的文本消息（不 PATCH 原消息）
            text = f"❌ {error_msg}"
            self._send_text_reply(chat_id, None, text)
            logger.info(f"已发送错误提示消息: chat_id={chat_id}, error={error_msg}")
        except Exception as e:
            logger.error(f"发送错误消息失败: {e}", exc_info=True)

    def cache_message_record(self, message_id: str, record_id: str):
        """
        缓存飞书消息 ID 到 record_id 的映射

        由 main.py 在发送回复卡片成功后调用，建立
        新消息 message_id → 对话历史 record_id 的映射，
        供 process_card_action 在用户点击反馈按钮时反查。

        Args:
            message_id: 飞书回复消息的 message_id
            record_id: 对话历史记录的唯一标识
        """
        with self._cache_lock:
            self.message_cache[message_id] = record_id
            logger.debug(f"Cached mapping: message_id={message_id} → record_id={record_id}")

    def add_reaction(self, message_id: str, emoji_type: str = "THINKING") -> bool:
        """
        给消息添加表情回复

        Args:
            message_id: 消息 ID
            emoji_type: 表情类型，默认 THINKING
                       常用表情：THINKING, OK_HAND, THUMBSUP, EYES, FIRE

        Returns:
            是否成功
        """
        try:
            token = self.get_tenant_access_token()
            url = f"{self.base_url}/open-apis/im/v1/messages/{message_id}/reactions"
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json"
            }
            payload = {
                "reaction_type": {
                    "emoji_type": emoji_type
                }
            }

            logger.debug(f"添加表情回复: message_id={message_id}, emoji={emoji_type}")
            response = requests.post(url, headers=headers, json=payload, timeout=10)
            response.raise_for_status()

            result = response.json()
            if result.get("code") == 0:
                logger.info(f"表情回复成功: {emoji_type}")
                return True
            else:
                logger.warning(f"表情回复失败: {result.get('msg')}")
                return False
        except Exception as e:
            logger.error(f"添加表情回复失败: {e}")
            return False

    @staticmethod
    def _parse_message_content(message_type: str, content_data: dict) -> tuple:
        """
        按飞书消息类型解析出文本、图片 key 列表和文件附件列表

        飞书各类型 content 结构：
        - text:  {"text": "..."}
        - image: {"image_key": "img_v2_xxx"}
        - file:  {"file_key": "file_v3_xxx", "file_name": "app.log"}
        - post:  {"content": [[{"tag": "text", "text": "..."},
                               {"tag": "img", "image_key": "img_v2_xxx"},
                               {"tag": "media"/"file", "file_key": "...", "file_name": "..."}], ...]}

        Args:
            message_type: 消息类型 text / image / file / post
            content_data: 已 json.loads 的 content 字典

        Returns:
            (text, image_keys, files) 三元组；files 为 [{"file_key","file_name"}]
        """
        text = ""
        image_keys = []
        files = []

        if message_type == "text":
            text = content_data.get("text", "")

        elif message_type == "image":
            key = content_data.get("image_key")
            if key:
                image_keys.append(key)

        elif message_type == "file":
            key = content_data.get("file_key")
            if key:
                files.append({
                    "file_key": key,
                    "file_name": content_data.get("file_name") or "attachment",
                })

        elif message_type == "post":
            # post 是二维数组：段落列表，每段是元素列表
            text_parts = []
            for paragraph in content_data.get("content", []) or []:
                if not isinstance(paragraph, list):
                    continue
                for element in paragraph:
                    if not isinstance(element, dict):
                        continue
                    tag = element.get("tag")
                    if tag in ("text", "a", "at"):
                        text_parts.append(element.get("text", ""))
                    elif tag == "img":
                        key = element.get("image_key")
                        if key:
                            image_keys.append(key)
                    elif tag in ("media", "file"):
                        key = element.get("file_key")
                        if key:
                            files.append({
                                "file_key": key,
                                "file_name": element.get("file_name") or "attachment",
                            })
                text_parts.append("\n")
            text = "".join(text_parts).strip()

        return text, image_keys, files

    # 消息回查的错误码释义。分成两类是因为修复方向完全不同：
    # 参数类错误说明 message_id 本身有问题（抄错/已不存在），改权限没用；
    # 权限类错误才需要去飞书开放平台申请并发布接口权限。
    _GET_MESSAGE_PARAM_CODES = {
        99992354: "message_id 格式不合法或该 ID 不存在（参数问题，不是权限问题）",
    }
    _GET_MESSAGE_PERMISSION_CODES = {
        99991672: "应用无该接口权限（未申请或未发布）",
        99991671: "access_token 无效或已过期",
        230001: "消息不存在或对该应用不可见",
        230002: "机器人无该消息的可见权限",
        232001: "消息已撤回或被删除",
    }

    def get_message(self, message_id: str) -> Optional[Dict[str, Any]]:
        """
        回查单条消息的详情（含 msg_type / body.content / chat_id / sender）

        用途（也是本接口存在的唯一理由）：群聊里机器人的权限是
        im:message.group_at_msg:readonly，只能收到 @机器人 的消息事件。
        用户拖入文件时飞书客户端立即发送，那条纯文件消息**根本不会推 webhook**，
        机器人对它毫无感知；随后用户引用该文件消息 @机器人提问时，事件里只带
        parent_id / root_id 两个 ID，不内联被引用消息的内容。
        因此「引用文件消息追问」要能工作，只能用这两个 ID 主动回查。

        已实测确认：对一条从未推送给机器人的消息，本接口返回 HTTP 200 / code=0，
        能拿到 msg_type、chat_id、sender 与 body.content（字符串化 JSON，
        内含 file_key / image_key）。

        Args:
            message_id: 要回查的消息 ID（通常是事件里的 parent_id 或 root_id）

        Returns:
            消息详情 dict（即 data.items[0]）；查不到、无权限或异常时返回 None
        """
        if not message_id:
            return None

        try:
            token = self.get_tenant_access_token()
            url = f"{self.base_url}/open-apis/im/v1/messages/{message_id}"
            headers = {"Authorization": f"Bearer {token}"}

            logger.debug(f"回查飞书消息详情: message_id={message_id}")
            response = requests.get(url, headers=headers, timeout=15)
            response.raise_for_status()
            result = response.json()

            code = result.get("code")
            if code != 0:
                # 两类错误分开给提示：把「ID 不合法」误读成「无权限」会把排查方向
                # 直接带到"去申请权限"上，而真正的原因可能只是 ID 抄错一位。
                if code in self._GET_MESSAGE_PARAM_CODES:
                    hint = self._GET_MESSAGE_PARAM_CODES[code]
                else:
                    hint = self._GET_MESSAGE_PERMISSION_CODES.get(code, "未知错误码")
                logger.error(
                    f"回查消息详情失败: message_id={message_id}, "
                    f"code={code}, msg={result.get('msg')} ({hint})"
                )
                return None

            items = (result.get("data") or {}).get("items") or []
            if not items:
                logger.warning(f"回查消息详情返回空 items: message_id={message_id}")
                return None

            item = items[0]
            logger.info(
                f"回查消息详情成功: message_id={message_id}, "
                f"msg_type={item.get('msg_type')}, chat_id={item.get('chat_id')}"
            )
            return item

        except Exception as e:
            logger.error(f"回查消息详情异常: message_id={message_id}, {e}")
            return None

    def _extract_query_from_message(self, message_data: dict) -> Optional[str]:
        """
        从飞书消息数据中提取 query（用户提问），用于反馈容错时的记录查找

        从 get_message() 返回的消息数据中提取用户提问文本，必须与 main.py
        的 _process_event() 保持一致（那里决定了保存到 chat_history 的 query）。

        Args:
            message_data: get_message() 返回的消息数据（items[0]）

        Returns:
            提取到的 query，失败返回 None
        """
        if not message_data:
            return None

        msg_type = message_data.get("msg_type")
        body = message_data.get("body") or {}
        content_str = body.get("content", "") or ""

        try:
            # text 类型：从 JSON content 里取 text 字段
            if msg_type == "text":
                content_data = json.loads(content_str) if content_str else {}
                text = content_data.get("text", "").strip()
                # 去掉飞书 @ 占位符（与 main.py 保存历史时的处理保持一致）
                if text:
                    import re
                    text = re.sub(r"@_user_\d+\s*", "", text).strip()
                return text if text else None

            # image 类型：附件消息的默认提问（与 main.py _DEFAULT_ATTACHMENT_QUESTION 一致）
            elif msg_type == "image":
                # 导入常量以保持一致性
                from ai_assistant.main import AIAssistant
                return AIAssistant._DEFAULT_ATTACHMENT_QUESTION

            # file 类型：同样使用默认附件提问
            elif msg_type == "file":
                from ai_assistant.main import AIAssistant
                return AIAssistant._DEFAULT_ATTACHMENT_QUESTION

            # post 类型（富文本）：提取纯文本内容
            elif msg_type == "post":
                content_data = json.loads(content_str) if content_str else {}
                # post 格式：{"zh_cn": {"title": "", "content": [[{"tag": "text", "text": "..."}]]}}
                # 提取所有文本节点
                text_parts = []
                for lang_key, lang_content in content_data.items():
                    if not isinstance(lang_content, dict):
                        continue
                    content_blocks = lang_content.get("content", [])
                    for block in content_blocks:
                        if not isinstance(block, list):
                            continue
                        for node in block:
                            if not isinstance(node, dict):
                                continue
                            if node.get("tag") == "text":
                                text = node.get("text", "").strip()
                                if text:
                                    text_parts.append(text)

                combined = " ".join(text_parts).strip()
                # 去掉飞书 @ 占位符（与 main.py 保存历史时的处理保持一致）
                if combined:
                    import re
                    combined = re.sub(r"@_user_\d+\s*", "", combined).strip()
                return combined if combined else None

            # interactive 类型（AI 回复的卡片）：通过 parent_id 查找原始提问
            elif msg_type == "interactive":
                parent_id = message_data.get("parent_id")
                if parent_id:
                    logger.debug(f"interactive 消息，通过 parent_id={parent_id} 查找原始提问")
                    parent_data = self.get_message(parent_id)
                    if parent_data:
                        # 递归提取父消息的 query
                        return self._extract_query_from_message(parent_data)
                    else:
                        logger.warning(f"无法获取 parent_id={parent_id} 的消息")
                else:
                    logger.warning("interactive 消息缺少 parent_id")
                return None

            else:
                logger.warning(f"不支持提取 query 的消息类型: {msg_type}")
                return None

        except Exception as e:
            logger.error(f"提取消息 query 失败: msg_type={msg_type}, error={e}")
            return None

    def download_file(self, message_id: str, file_key: str) -> Optional[bytes]:
        """
        下载飞书消息中的文件附件

        与 download_image 的差别：resources 接口的 type 参数为 file，
        且返回的是原始字节（不做 base64，日志文件按文本处理）。

        Args:
            message_id: 消息 ID
            file_key: 文件 key

        Returns:
            文件字节；失败返回 None
        """
        try:
            token = self.get_tenant_access_token()
            url = f"{self.base_url}/open-apis/im/v1/messages/{message_id}/resources/{file_key}"
            headers = {"Authorization": f"Bearer {token}"}
            params = {"type": "file"}

            logger.debug(f"下载飞书文件: message_id={message_id}, file_key={file_key}")
            response = requests.get(url, headers=headers, params=params, timeout=60)
            response.raise_for_status()
            logger.info(f"文件下载成功: size={len(response.content)} bytes")
            return response.content
        except Exception as e:
            logger.error(f"下载飞书文件失败: {e}")
            return None

    def _collect_log_files(self, message_id: str, files: List[Dict[str, str]], chat_id: str) -> List[Content]:
        """
        下载并落地文件附件，产出 log_file 类型的 Content 块。

        小文本日志把正文一并带上（AI 可直接分析）；zip 解压后只给路径与文件清单，
        由 AI 用代码排查工具按需读取，避免把整包日志塞进上下文。

        Args:
            message_id: 消息 ID（下载资源需要）
            files: [{"file_key","file_name"}] 列表
            chat_id: 会话 ID（用于分目录存放）

        Returns:
            log_file 类型的 Content 列表
        """
        manager = self.log_file_manager
        if not manager or not getattr(manager, "enabled", False) or not files:
            return []

        contents: List[Content] = []
        for item in files:
            file_name = item.get("file_name") or "attachment"
            if not manager.is_allowed(file_name):
                logger.info(f"跳过非日志类附件: {file_name}")
                continue

            data = self.download_file(message_id, item.get("file_key", ""))
            if not data:
                continue

            path = manager.save_bytes(chat_id, file_name, data)
            if not path:
                # 落地失败或超过大小上限：告知 AI 这一情况，不静默丢弃。
                # save_bytes 两种情况都返回 None，这里用同一个上限值区分；超限时把
                # 实际大小与上限挂在 data 上，主流程据此在回复末尾给用户追加提示
                # （build_oversize_notice）。引用回查缓存的是这个 Content 本身，
                # 缓存命中时提示照样出现。
                limit = manager.max_size_bytes
                if len(data) > limit:
                    contents.append(Content(type="log_file", data={
                        "name": file_name,
                        "path": "",
                        "text": "",
                        "note": (
                            f"文件超过大小上限（{len(data) / 1024 / 1024:.1f}MB，"
                            f"上限 {limit / 1024 / 1024:.0f}MB），未读取任何内容。"
                            f"请勿假装分析过该日志，回答时说明未能读取它。"
                        ),
                        "oversize": True,
                        "size_bytes": len(data),
                        "limit_bytes": limit,
                    }))
                else:
                    contents.append(Content(type="log_file", data={
                        "name": file_name,
                        "path": "",
                        "text": "",
                        "note": "文件保存失败，未能读取内容",
                    }))
                continue

            if path.lower().endswith(".zip"):
                out_dir, extracted = manager.extract_zip(path)
                listing = "\n".join(f"- {p}" for p in extracted[:50])
                contents.append(Content(type="log_file", data={
                    "name": file_name,
                    "path": out_dir or path,
                    "text": "",
                    "note": (
                        f"这是一个日志压缩包，已解压到本地目录 {out_dir or path}。"
                        f"其中文本日志 {len(extracted)} 个：\n{listing}"
                        if extracted else
                        f"这是一个压缩包，已解压到 {out_dir or path}，未发现文本日志文件。"
                    ),
                }))
            elif path.lower().endswith((".tar", ".tar.gz", ".tgz")):
                out_dir, extracted = manager.extract_tar(path)
                listing = "\n".join(f"- {p}" for p in extracted[:50])
                contents.append(Content(type="log_file", data={
                    "name": file_name,
                    "path": out_dir or path,
                    "text": "",
                    "note": (
                        f"这是一个日志压缩包，已解压到本地目录 {out_dir or path}。"
                        f"其中文本日志 {len(extracted)} 个：\n{listing}"
                        if extracted else
                        f"这是一个压缩包，已解压到 {out_dir or path}，未发现文本日志文件。"
                    ),
                }))
            elif path.lower().endswith(".7z"):
                out_dir, extracted = manager.extract_7z(path)
                listing = "\n".join(f"- {p}" for p in extracted[:50])
                contents.append(Content(type="log_file", data={
                    "name": file_name,
                    "path": out_dir or path,
                    "text": "",
                    "note": (
                        f"这是一个 7z 压缩包，已解压到本地目录 {out_dir or path}。"
                        f"其中文本日志 {len(extracted)} 个：\n{listing}"
                        if extracted else
                        f"这是一个 7z 压缩包，已解压到 {out_dir or path}，未发现文本日志文件。"
                    ),
                }))
            elif path.lower().endswith(".rar"):
                out_dir, extracted = manager.extract_rar(path)
                listing = "\n".join(f"- {p}" for p in extracted[:50])
                contents.append(Content(type="log_file", data={
                    "name": file_name,
                    "path": out_dir or path,
                    "text": "",
                    "note": (
                        f"这是一个 rar 压缩包，已解压到本地目录 {out_dir or path}。"
                        f"其中文本日志 {len(extracted)} 个：\n{listing}"
                        if extracted else
                        f"这是一个 rar 压缩包，已解压到 {out_dir or path}，未发现文本日志文件。"
                    ),
                }))
            elif manager.is_gzip_single(path):
                # 单文件 .gz（如 app.log.1.gz）：先解压，不能按文本读 gzip 二进制
                out_dir, extracted = manager.extract_gz(path)
                listing = "\n".join(f"- {p}" for p in extracted[:50])
                contents.append(Content(type="log_file", data={
                    "name": file_name,
                    "path": out_dir or path,
                    "text": "",
                    "note": (
                        f"这是一个 gzip 压缩文件，已解压到本地目录 {out_dir or path}。"
                        f"其中文本日志 {len(extracted)} 个：\n{listing}"
                        if extracted else
                        f"这是一个 gzip 压缩文件，解压失败或解压结果不是文本：{out_dir or path}。"
                    ),
                }))
            else:
                contents.append(Content(type="log_file", data={
                    "name": file_name,
                    "path": path,
                    "text": manager.read_text_head(path),
                    "note": "",
                }))

        return contents

    def _fetch_recent_messages(self, chat_id: str, current_message_id: str, count: int) -> List[Dict[str, Any]]:
        """
        拉取指定会话的最近 N 条消息（不含当前消息）

        Args:
            chat_id: 会话 ID
            current_message_id: 当前触发的消息 ID（向前回溯时排除此消息，避免重复）
            count: 拉取条数

        Returns:
            消息列表（按时间升序，最老的在前），每条含 message_id / message_type / content / create_time
        """
        if count <= 0:
            return []

        try:
            token = self.get_tenant_access_token()
            url = f"{self.base_url}/open-apis/im/v1/messages"
            headers = {"Authorization": f"Bearer {token}"}
            # container_id_type 必须与 container_id 格式匹配：chat_id 用 chat
            params = {
                "container_id_type": "chat",
                "container_id": chat_id,
                "page_size": min(count + 5, 50),  # 多拉几条用于过滤当前消息后还够 N 条
            }

            response = requests.get(url, headers=headers, params=params, timeout=10)
            response.raise_for_status()
            data = response.json()

            if data.get("code") != 0:
                logger.warning(f"拉取历史消息失败: code={data.get('code')}, msg={data.get('msg')}")
                return []

            items = data.get("data", {}).get("items", [])
            # 过滤掉当前消息，避免重复
            items = [m for m in items if m.get("message_id") != current_message_id]
            # 飞书返回的是降序（最新在前），翻转成升序（最老在前）
            items.reverse()
            # 只取最近 count 条
            return items[-count:] if len(items) > count else items

        except Exception as e:
            logger.error(f"拉取历史消息异常: {e}")
            return []

    def download_image(self, message_id: str, image_key: str) -> Optional[Dict[str, str]]:
        """
        下载飞书消息中的图片

        Args:
            message_id: 消息 ID
            image_key: 图片 key

        Returns:
            包含 base64 编码图片和 media_type 的字典，失败返回 None
        """
        try:
            token = self.get_tenant_access_token()
            url = f"{self.base_url}/open-apis/im/v1/messages/{message_id}/resources/{image_key}"
            headers = {"Authorization": f"Bearer {token}"}
            params = {"type": "image"}

            logger.debug(f"下载飞书图片: message_id={message_id}, image_key={image_key}")
            response = requests.get(url, headers=headers, params=params, timeout=30)
            response.raise_for_status()

            # 获取图片类型：去掉 "; charset=xxx" 后缀，Anthropic 只接受纯 MIME
            content_type = response.headers.get("Content-Type", "image/png")
            content_type = content_type.split(";")[0].strip().lower()

            # 非标准/缺失类型时按魔术字节兜底，避免 media_type 不合法被 API 拒绝
            SUPPORTED = {"image/png", "image/jpeg", "image/gif", "image/webp"}
            if content_type not in SUPPORTED:
                raw = response.content
                if raw.startswith(b"\xff\xd8\xff"):
                    detected = "image/jpeg"
                elif raw.startswith(b"\x89PNG\r\n\x1a\n"):
                    detected = "image/png"
                elif raw.startswith(b"GIF8"):
                    detected = "image/gif"
                elif raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
                    detected = "image/webp"
                else:
                    detected = "image/png"
                logger.warning(f"图片 Content-Type 不受支持({content_type})，按魔术字节判定为 {detected}")
                content_type = detected

            # base64 编码
            image_data = base64.b64encode(response.content).decode("utf-8")

            logger.info(f"图片下载成功: size={len(response.content)} bytes, type={content_type}")
            return {
                "data": image_data,
                "media_type": content_type
            }
        except Exception as e:
            logger.error(f"下载飞书图片失败: {e}")
            return None

    def get_tenant_access_token(self) -> str:
        """
        获取 tenant_access_token

        Returns:
            访问令牌
        """
        # 检查 token 是否过期
        if self.tenant_access_token and time.time() < self.token_expire_time:
            return self.tenant_access_token

        # 获取新 token
        url = f"{self.base_url}/open-apis/auth/v3/tenant_access_token/internal"
        payload = {
            "app_id": self.app_id,
            "app_secret": self.app_secret
        }

        logger.debug(f"Requesting tenant_access_token with app_url ={url}, app_id={self.app_id[:10]}...")

        try:
            response = requests.post(url, json=payload, timeout=10)

            response.raise_for_status()
            result = response.json()

            logger.info(f"Token API response: {result}")

            if result.get("code") == 0:
                self.tenant_access_token = result["tenant_access_token"]
                # token 有效期 2 小时，提前 5 分钟刷新
                self.token_expire_time = time.time() + result.get("expire", 7200) - 300
                logger.info("Tenant access token obtained successfully")
                return self.tenant_access_token
            else:
                logger.error(f"Failed to get tenant access token: {result}")
                raise Exception(f"获取访问令牌失败: {result.get('msg')}")

        except Exception as e:
            logger.error(f"Error getting tenant access token: {e}")
            raise

    def get_user_name(self, open_id: str) -> str:
        """
        通过飞书通讯录 API 获取用户昵称（用于反馈卡片展示反馈人）

        接口: GET /open-apis/contact/v3/users/{user_id}?user_id_type=open_id
        所需权限（需在飞书开放平台后台申请并发布）:
            - 获取用户基本信息  contact:user.base:readonly
              （或"以应用身份读取通讯录" contact:contact.base:readonly）
        若未申请权限 / 调用失败，返回空字符串，调用方需做好降级（不展示昵称）。

        结果带内存缓存，避免同一用户重复点击反馈时反复请求飞书 API。

        Args:
            open_id: 用户 open_id（来自卡片交互事件 operator.open_id）

        Returns:
            用户昵称，获取失败返回空字符串
        """
        if not open_id:
            return ""

        # 命中缓存直接返回
        with self._cache_lock:
            cached = self._user_name_cache.get(open_id)
        if cached is not None:
            return cached

        try:
            token = self.get_tenant_access_token()
            url = f"{self.base_url}/open-apis/contact/v3/users/{open_id}"
            headers = {"Authorization": f"Bearer {token}"}
            params = {"user_id_type": "open_id"}
            response = requests.get(url, headers=headers, params=params, timeout=10)
            result = response.json()

            if result.get("code") == 0:
                user_name = result.get("data", {}).get("user", {}).get("name", "") or ""
                # 缓存结果（含空串，避免无权限时对同一用户反复请求）
                with self._cache_lock:
                    self._user_name_cache[open_id] = user_name
                logger.info(f"获取用户昵称成功: open_id={open_id[:8]}..., name={user_name}")
                return user_name
            else:
                # 常见：code=99991672 无 contact 权限。记录告警但不阻断反馈主流程。
                logger.warning(
                    f"获取用户昵称失败(可能未申请通讯录权限): code={result.get('code')}, "
                    f"msg={result.get('msg')}。反馈仍会正常保存，仅不展示昵称。"
                )
                with self._cache_lock:
                    self._user_name_cache[open_id] = ""  # 缓存空串，避免重复失败请求
                return ""
        except Exception as e:
            logger.error(f"获取用户昵称异常: {e}", exc_info=True)
            with self._cache_lock:
                self._user_name_cache[open_id] = ""
            return ""

    def get_user_info(self, open_id: str) -> Optional[Dict[str, Any]]:
        """
        获取飞书用户完整信息（用于自动注册时提取域账号）

        Args:
            open_id: 用户 open_id

        Returns:
            用户信息字典，包含 name, email, enterprise_email 等字段，失败返回 None
        """
        if not open_id:
            return None

        try:
            token = self.get_tenant_access_token()
            url = f"{self.base_url}/open-apis/contact/v3/users/{open_id}"
            headers = {"Authorization": f"Bearer {token}"}
            params = {"user_id_type": "open_id"}
            response = requests.get(url, headers=headers, params=params, timeout=10)
            result = response.json()

            if result.get("code") == 0:
                user_data = result.get("data", {}).get("user", {})
                logger.debug(f"获取用户信息成功: open_id={open_id[:8]}..., fields={list(user_data.keys())}")
                return user_data
            else:
                logger.warning(
                    f"获取用户信息失败: code={result.get('code')}, msg={result.get('msg')}"
                )
                return None
        except Exception as e:
            logger.error(f"获取用户信息异常: {e}", exc_info=True)
            return None

    def get_chat_info(self, chat_id: str) -> Optional[Dict[str, Any]]:
        """
        获取群聊信息（用于获取群名）

        Args:
            chat_id: 群聊 ID

        Returns:
            群聊信息字典，包含 name 等字段，失败返回 None
        """
        if not chat_id:
            return None

        try:
            token = self.get_tenant_access_token()
            url = f"{self.base_url}/open-apis/im/v1/chats/{chat_id}"
            headers = {"Authorization": f"Bearer {token}"}
            response = requests.get(url, headers=headers, timeout=10)
            result = response.json()

            if result.get("code") == 0:
                chat_data = result.get("data", {})
                logger.debug(f"获取群聊信息成功: chat_id={chat_id[:8]}..., name={chat_data.get('name')}")
                return chat_data
            else:
                logger.warning(
                    f"获取群聊信息失败: code={result.get('code')}, msg={result.get('msg')}"
                )
                return None
        except Exception as e:
            logger.error(f"获取群聊信息异常: {e}", exc_info=True)
            return None

    def _decrypt(self, encrypt_str: str) -> Dict[str, Any]:
        """
        解密飞书加密数据（AES-256-CBC）

        Args:
            encrypt_str: base64 编码的加密字符串

        Returns:
            解密后的 JSON 数据
        """
        from Crypto.Cipher import AES

        # key = SHA256(encrypt_key)，得到 32 字节
        key = hashlib.sha256(self.encrypt_key.encode()).digest()

        # base64 解码，前 16 字节为 IV，其余为密文
        encrypt_bytes = base64.b64decode(encrypt_str)
        iv = encrypt_bytes[:16]
        ciphertext = encrypt_bytes[16:]

        # AES-256-CBC 解密
        cipher = AES.new(key, AES.MODE_CBC, iv)
        decrypted = cipher.decrypt(ciphertext)

        # 去除 PKCS7 padding
        pad_len = decrypted[-1]
        decrypted = decrypted[:-pad_len]

        return json.loads(decrypted.decode("utf-8"))

    def process_webhook_event(self, event_data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """
        处理 webhook 事件（后台线程中执行，可以执行耗时操作）

        这个方法在后台线程中执行，可以安全地执行耗时操作（如调用飞书 API）。

        Args:
            event_data: 原始 webhook 数据

        Returns:
            处理后的事件数据（需要 AI 回复的消息），如果不需要 AI 回复则返回 None
        """
        try:
            # 如果配置了加密，先解密
            if self.encrypt_key and "encrypt" in event_data:
                try:
                    event_data = self._decrypt(event_data["encrypt"])
                    logger.info(f"Webhook event decrypted successfully")
                except Exception as e:
                    logger.error(f"Failed to decrypt webhook event: {e}")
                    return None

            # 记录事件类型（解密后才能读取）
            event_type = event_data.get('header', {}).get('event_type', event_data.get('type', 'unknown'))
            logger.info(f"📨 Processing event_type: {event_type}")

            # v1.0 旧版事件回调格式（私有化飞书可能使用）
            if event_data.get("type") == "event_callback":
                logger.info("📨 Received v1.0 event_callback format")
                event = event_data.get("event", {})
                msg_type = event.get("msg_type", "")
                text = event.get("text_without_at_bot", "") or event.get("text", "")
                chat_id = event.get("open_chat_id", "")
                message_id = event.get("open_message_id", "")
                sender_id = event.get("open_id", "")

                logger.info(f"📩 v1.0 Message: chat_id={chat_id}, msg_type={msg_type}, sender={sender_id}")

                # v1.0 图片消息：image_key 在事件顶层
                v1_image_key = event.get("image_key", "")

                if msg_type == "text" and text:
                    normalized_type = "text"
                    normalized_content = json.dumps({"text": text})
                elif msg_type == "image" and v1_image_key:
                    normalized_type = "image"
                    normalized_content = json.dumps({"image_key": v1_image_key})
                else:
                    return None

                # 转换为 v2.0 兼容格式，返回给主流程处理
                return {
                    "header": {"event_id": event_data.get("uuid", "unknown")},
                    "event": {
                        "message": {
                            "message_id": message_id,
                            "chat_id": chat_id,
                            "chat_type": event.get("chat_type", ""),
                            "message_type": normalized_type,
                            "content": normalized_content
                        },
                        "sender": {
                            "sender_id": {"open_id": sender_id}
                        }
                    }
                }

            # v2.0 事件格式
            header = event_data.get("header", {})
            event_type = header.get("event_type")

            # 处理机器人入群事件（发送欢迎消息）
            if event_type == "im.chat.member.bot.added_v1":
                event = event_data.get("event", {})
                chat_id = event.get("chat_id", "")
                logger.info(f"🎉 Bot added to chat: {chat_id}")

                if self.welcome_message:
                    logger.info(f"🚀 Sending welcome message to chat_id={chat_id}")
                    self._send_welcome_message(chat_id)
                return None  # 欢迎消息不需要 AI 回复

            # 处理消息接收事件
            if event_type == "im.message.receive_v1":
                event = event_data.get("event", {})
                message = event.get("message", {})
                message_type = message.get("message_type", "")

                # 系统消息（如机器人入群通知），发送欢迎消息但不触发 AI
                if message_type == "system":
                    chat_id = message.get("chat_id", "")
                    logger.info(f"🔔 System message in chat_id={chat_id}")
                    if self.welcome_message:
                        self._send_welcome_message(chat_id)
                    return None

                # 普通文本消息，返回给主流程处理
                return event_data

            # 处理消息编辑事件：用户把提问改对了（补上版本号、改错的机器名、补关键词），
            # 期望机器人按新内容重答，而不是让他重新发一条。
            if event_type == "im.message.updated_v1":
                return self._process_message_updated(event_data)

            return None

        except Exception as e:
            logger.error(f"Failed to process webhook event: {e}")
            return None

    def _process_message_updated(self, event_data: dict) -> Optional[dict]:
        """
        处理消息编辑事件（im.message.updated_v1），归一化为 receive_v1 同构结构

        用户经常发出去才发现问题写错了（漏版本号、写错机器名、少个关键词），
        直接编辑原消息比重发一条更自然，此时应按新内容重答。

        三道必要的闸门（缺任何一道都会出问题）：
        1. 过滤机器人自己的消息：点赞/点踩会重绘回复卡片，可能触发 updated 事件，
           若不过滤会形成"机器人改卡片→收到编辑事件→再回复→再改卡片"的自循环。
           判据是 message_id 命中 message_cache（机器人每条回复发送成功后都会缓存）。
        2. 内容指纹去重：连续编辑会推多个事件，飞书也可能重投同一事件。
           只按 message_id 去重会漏掉"改两次都该答"，故用 (message_id, 内容指纹)。
        3. 只处理有实际内容的消息类型：撤回/纯格式变更等不带可解析内容的更新直接丢弃。

        Args:
            event_data: 解密后的 v2.0 事件数据

        Returns:
            归一化后的事件（与 im.message.receive_v1 同构），不需处理时返回 None
        """
        if not self.handle_message_updated:
            logger.debug("消息编辑事件处理未启用，跳过")
            return None

        event = event_data.get("event", {}) or {}
        message = event.get("message", {}) or {}
        message_id = message.get("message_id", "")
        chat_id = message.get("chat_id", "")
        message_type = message.get("message_type", "")
        content_str = message.get("content", "") or ""

        if not message_id or not chat_id:
            logger.debug(f"编辑事件缺少 message_id/chat_id，跳过: message_id={message_id}")
            return None

        # 闸门1：机器人自己的消息（回复卡片被更新）绝不能再触发 AI，否则自循环
        with self._cache_lock:
            is_own_message = message_id in self.message_cache
        if is_own_message:
            logger.debug(f"跳过机器人自身消息的更新事件: message_id={message_id}")
            return None

        # 闸门3：没有可解析内容的更新（撤回等）直接丢弃
        if not content_str:
            logger.debug(f"编辑事件无 content，跳过: message_id={message_id}")
            return None

        # 闸门2：内容指纹去重
        fingerprint = hashlib.md5(
            f"{message_type}|{content_str}".encode("utf-8")
        ).hexdigest()
        with self._updated_lock:
            seen = self._updated_msg_fingerprints.setdefault(message_id, set())
            if fingerprint in seen:
                logger.debug(f"编辑事件内容未变化（重复投递），跳过: message_id={message_id}")
                return None
            seen.add(fingerprint)
            # 简单上限保护：超限时丢弃最早插入的键（dict 保持插入序）
            if len(self._updated_msg_fingerprints) > self._updated_fp_max_keys:
                oldest = next(iter(self._updated_msg_fingerprints))
                del self._updated_msg_fingerprints[oldest]

        logger.info(
            f"✏️  消息编辑事件，按新内容重答: message_id={message_id}, "
            f"type={message_type}, chat_id={chat_id}"
        )

        # 归一化为 receive_v1 同构结构，让下游 _parse_feishu_event 零改动复用。
        # 关键点：
        # - 保留 message 原字段（含 mentions/parent_id/root_id），@所有人 判定与引用链都依赖它
        # - sender 可能缺失，缺失时给空 open_id，白名单按"无 sender"处理（不会误放行具体用户白名单）
        # - 打上 is_updated 标记，主流程据此避免把重答混入同一轮历史
        normalized = dict(event_data)
        normalized_event = dict(event)
        normalized_event["message"] = message
        if "sender" not in normalized_event:
            normalized_event["sender"] = {"sender_id": {"open_id": ""}}
        normalized_event["_is_message_updated"] = True
        normalized["event"] = normalized_event
        return normalized

    def detect_active_window(self) -> bool:
        """
        检测是否有新消息（机器人模式不需要检测窗口）

        Returns:
            是否有新消息待处理
        """
        return self.latest_event is not None

    def extract_messages(self, count: int = 10) -> List[Message]:
        """
        提取消息（机器人模式暂不实现历史消息提取）

        Args:
            count: 消息数量

        Returns:
            消息列表
        """
        return []

    def handle_my_command(self, text: str, open_id: str, chat_id: str) -> Optional[str]:
        """
        处理 /我 或 /我的 命令

        支持的命令：
        - /我的密码 或 我的密码：返回用户密码
        - /我的提问 或 我的提问：返回最近的历史提问（最近 10 条）
        - /我的反馈 或 我的反馈：返回最近的反馈记录
        - /我的信息 或 我的信息：返回用户基本信息

        Args:
            text: 消息文本（支持带斜杠或不带斜杠）
            open_id: 用户的飞书 open_id
            chat_id: 会话 ID

        Returns:
            命令处理结果文本，如果不是命令则返回 None
        """
        # 检查是否是 /我 或 /我的 或 我的 命令（支持不带斜杠）
        text_stripped = text.strip()
        if not (text_stripped.startswith("/我") or text_stripped.startswith("／我") or text_stripped.startswith("我的")):
            return None

        # 检查依赖是否注入
        if not self.user_manager:
            return "系统配置错误：用户管理器未初始化"

        # 获取用户信息
        user = self.user_manager.get_user_by_feishu_open_id(open_id)
        if not user:
            return "未找到您的用户信息，请先联系管理员注册账号"

        user_id = user.get('user_id')

        # 命令解析和处理
        if '密码' in text_stripped:
            # 调用主程序的密码重置方法（完全复用自动注册逻辑）
            if not self.assistant:
                return "系统配置错误：未注入 assistant 实例"

            new_password = self.assistant._reset_feishu_user_password(
                feishu_open_id=open_id,
                adapter=self
            )

            if new_password:
                return "✅ 密码已重置成功\n\n新密码已通过飞书卡片消息发送给您，请查看私聊消息"
            else:
                return "❌ 密码重置失败，请联系管理员"

        elif '提问' in text_stripped or '问题' in text_stripped:
            # 返回历史提问
            if not self.chat_history_manager:
                return "系统配置错误：历史记录管理器未初始化"

            try:
                # 使用数据库查询（如果启用）
                if self.chat_history_manager.db_manager:
                    from ai_assistant.models import ChatHistoryDB
                    with self.chat_history_manager.db_manager.get_session() as session:
                        records = session.query(ChatHistoryDB).filter(
                            ChatHistoryDB.user_id == user_id
                        ).order_by(ChatHistoryDB.timestamp.desc()).limit(10).all()

                        if not records:
                            return "您还没有提问记录"

                        # 格式化输出
                        lines = ["📝 您最近的 10 条提问记录：\n"]
                        for idx, record in enumerate(records, 1):
                            timestamp = record.timestamp.strftime("%Y-%m-%d %H:%M:%S")
                            query = record.query[:50] + "..." if len(record.query) > 50 else record.query
                            lines.append(f"{idx}. [{timestamp}] {query}")

                        return "\n".join(lines)
                else:
                    return "历史记录查询功能未启用（需要数据库支持）"
            except Exception as e:
                logger.error(f"查询历史提问失败: {e}", exc_info=True)
                return f"查询历史提问失败: {str(e)}"

        elif '反馈' in text_stripped:
            # 返回反馈记录
            if not self.feedback_manager_ref:
                return "系统配置错误：反馈管理器未初始化"

            try:
                # 使用数据库查询（如果启用）
                if self.feedback_manager_ref.db_manager:
                    from ai_assistant.models import FeedbackDB
                    with self.feedback_manager_ref.db_manager.get_session() as session:
                        feedbacks = session.query(FeedbackDB).filter(
                            FeedbackDB.user_id == open_id  # 反馈记录用的是 open_id
                        ).order_by(FeedbackDB.timestamp.desc()).limit(10).all()

                        if not feedbacks:
                            return "您还没有反馈记录"

                        # 格式化输出
                        lines = ["📊 您最近的反馈记录：\n"]
                        for idx, feedback in enumerate(feedbacks, 1):
                            timestamp = feedback.timestamp.strftime("%Y-%m-%d %H:%M:%S")
                            feedback_type = "👍 点赞" if feedback.feedback_type == "like" else "👎 点踩"
                            feedback_text = feedback.feedback_text or "（无文字反馈）"
                            if len(feedback_text) > 30:
                                feedback_text = feedback_text[:30] + "..."
                            lines.append(f"{idx}. [{timestamp}] {feedback_type} - {feedback_text}")

                        return "\n".join(lines)
                else:
                    return "反馈记录查询功能未启用（需要数据库支持）"
            except Exception as e:
                logger.error(f"查询反馈记录失败: {e}", exc_info=True)
                return f"查询反馈记录失败: {str(e)}"

        elif '信息' in text_stripped:
            # 返回基本信息
            lines = [
                "👤 您的基本信息：\n",
                f"用户名：{user.get('username', '未设置')}",
                f"显示名称：{user.get('name', '未设置')}",
                f"角色：{'管理员' if user.get('role') == 'admin' else '普通用户'}",
                f"账号状态：{'正常' if user.get('is_active') else '已停用'}",
                f"注册时间：{user.get('created_at', '未知')}",
            ]

            if user.get('last_login_at'):
                lines.append(f"最后登录：{user.get('last_login_at')}")

            return "\n".join(lines)

        else:
            # 未识别的命令，返回帮助信息
            return """🤖 /我 命令使用帮助：

支持的命令：
• /我的密码 或 我的密码 - 重置您的登录密码
• /我的提问 或 我的提问 - 查看最近 10 条提问记录
• /我的反馈 或 我的反馈 - 查看最近的反馈记录
• /我的信息 或 我的信息 - 查看账号基本信息

示例：直接发送 "我的密码" 或 "/我的密码" 即可"""

    def check_trigger(self, keyword: str) -> bool:
        """
        检查是否触发关键词

        飞书机器人模式：所有消息都触发（用户主动发给机器人的消息本身就是意图明确的）
        keyword 参数保留用于兼容接口，但不实际使用

        Args:
            keyword: 触发关键词（飞书机器人模式下忽略）

        Returns:
            是否触发
        """
        if not self.latest_event:
            logger.debug("check_trigger: no latest_event")
            return False

        try:
            event = self.latest_event["event"]
            message = event["message"]
            chat_type = message.get("chat_type", "p2p")  # p2p=私聊, group=群聊

            # 检查白名单
            chat_id = message.get("chat_id", "")
            sender_id = event["sender"]["sender_id"].get("open_id", "")

            if self.allowed_chats and chat_id not in self.allowed_chats:
                logger.info(f"❌ Chat {chat_id} not in whitelist, skipping")
                self.latest_event = None
                return False

            if self.allowed_users and sender_id not in self.allowed_users:
                logger.info(f"❌ User {sender_id} not in whitelist, skipping")
                self.latest_event = None
                return False

            # 解析消息内容
            content_str = message.get("content", "{}")
            content_data = json.loads(content_str)

            # 支持的消息类型：text（纯文本）、image（图片，如日志截图）、post（图文混排富文本）
            message_type = message.get("message_type", "")
            if message_type not in ("text", "image", "post", "file"):
                logger.info(f"⏭️  Skipping unsupported message type: {message_type}")
                self.latest_event = None
                return False

            # 按消息类型解析文本、图片 key 与文件附件
            text, image_keys, files = self._parse_message_content(message_type, content_data)

            # 检查是否是 /我 命令（优先处理，不触发 AI）
            text_stripped = text.strip()
            if text_stripped.startswith("/我") or text_stripped.startswith("／我"):
                logger.info(f"🔧 检测到 /我 命令: {text_stripped[:20]}...")
                # 处理命令
                result = self.handle_my_command(text_stripped, sender_id, chat_id)
                if result:
                    # 直接发送命令结果，不触发 AI
                    success = self._send_text_reply(chat_id, message.get("message_id"), result)
                    if success:
                        logger.info(f"✅ /我 命令处理完成，已发送回复")
                    else:
                        logger.error(f"❌ /我 命令回复发送失败")
                else:
                    logger.warning(f"⚠️ /我 命令处理返回空结果")

                # 清理事件和消息，不触发 AI
                self.latest_event = None
                self.latest_message = None
                return False  # 不触发 AI 处理

            # 检查是否是 /反馈 命令（优先处理，不触发 AI）
            if text_stripped.startswith("/反馈") or text_stripped.startswith("／反馈"):
                logger.info(f"📝 检测到 /反馈 命令: {text_stripped[:20]}...")
                # 处理命令
                self._handle_feedback_command(text_stripped, sender_id, chat_id, message.get("message_id"))
                # 清理事件和消息，不触发 AI
                self.latest_event = None
                self.latest_message = None
                return False  # 不触发 AI 处理

            # 图片/文件消息通常没有文字说明，给一句默认提问，避免 text 为空
            if image_keys and not text.strip():
                text = "请分析这张截图中的问题。"
            elif files and not text.strip():
                text = "请分析这个日志文件中的问题。"

            if not text.strip() and not image_keys and not files:
                logger.info(f"⏭️  Skipping empty message (type={message_type})")
                self.latest_event = None
                return False

            logger.info(
                f"🎯 Message received in {chat_type} chat "
                f"(type={message_type}, images={len(image_keys)}, files={len(files)}), "
                f"triggering AI response"
            )
            self.latest_message = {
                "message_id": message.get("message_id"),
                "chat_id": chat_id,
                "chat_type": chat_type,
                "text": text,
                "image_keys": image_keys,
                "files": files,
                "sender_id": sender_id,
                "sender_name": event["sender"].get("sender_id", {}).get("open_id", "")
            }
            return True

        except Exception as e:
            logger.error(f"❌ Error checking trigger: {e}", exc_info=True)
            self.latest_event = None
            return False

    def get_session_id(self) -> Optional[str]:
        """
        获取会话 ID

        Returns:
            会话 ID
        """
        if self.latest_message:
            return self.latest_message.get("chat_id")
        return None

    def get_last_message_as_message(self) -> Optional[Message]:
        """
        获取最后的消息作为 Message 对象，支持回溯最近 N 条历史消息

        当配置 lookback_count > 0 时，会向前回溯 N 条消息，收集其中的图片和文本
        （支持"用户先发图、再发文字"场景）。历史消息的文本会标注"[历史消息]"前缀。

        Returns:
            Message 对象
        """
        if not self.latest_message:
            return None

        contents = []
        chat_id = self.latest_message.get("chat_id")
        current_message_id = self.latest_message.get("message_id")

        # 回溯历史消息（拉取最近 N 条，不含当前消息）
        history_images = 0
        history_texts = []
        if self.lookback_count > 0 and chat_id and current_message_id:
            recent_messages = self._fetch_recent_messages(chat_id, current_message_id, self.lookback_count)
            logger.info(f"回溯历史消息: 拉取 {len(recent_messages)} 条")

            for msg in recent_messages:
                msg_type = msg.get("message_type", "")
                content_str = msg.get("content", "{}")
                try:
                    content_data = json.loads(content_str)
                except Exception:
                    continue

                # 解析历史消息的文本和图片（回溯不下载历史文件附件，只取图片与文本：
                # 历史文件与当前提问的相关性弱，下载大文件代价高且易误导）
                hist_text, hist_image_keys, _hist_files = self._parse_message_content(msg_type, content_data)
                hist_msg_id = msg.get("message_id")

                # 收集历史图片。打 from_history 标记：回溯图片与当前消息图片会合并进
                # 同一个 Message，若不区分，模式判定无法分辨"用户这次发的图"和
                # "群里别人早前发的无关截图"，后者不应触发代码排查模式。
                for image_key in hist_image_keys:
                    if not hist_msg_id:
                        continue
                    image_data = self.download_image(hist_msg_id, image_key)
                    if image_data:
                        marked = dict(image_data)
                        marked["from_history"] = True
                        contents.append(Content(type="image", data=marked))
                        history_images += 1
                    else:
                        logger.warning(f"历史图片下载失败: message_id={hist_msg_id}, image_key={image_key}")

                # 收集历史文本
                if hist_text.strip():
                    history_texts.append(hist_text.strip())

        # 当前消息的图片（放在历史图片之后，当前文本之前）
        current_image_keys = self.latest_message.get("image_keys") or []
        current_images = 0
        for image_key in current_image_keys:
            if not current_message_id:
                logger.warning("缺少 message_id，无法下载图片")
                break
            image_data = self.download_image(current_message_id, image_key)
            if image_data:
                contents.append(Content(type="image", data=image_data))
                current_images += 1
            else:
                logger.warning(f"图片下载失败，已跳过: image_key={image_key}")

        # 当前消息的日志文件附件（下载 + 落地，产出 log_file 内容块）
        current_files = self.latest_message.get("files") or []
        log_contents: List[Content] = []
        if current_files and current_message_id and chat_id:
            log_contents = self._collect_log_files(current_message_id, current_files, chat_id)
            contents.extend(log_contents)

        # 构造文本部分：历史文本 + 当前文本
        text_parts = []
        if history_texts:
            text_parts.append(
                f"[最近 {len(history_texts)} 条历史消息，可能与当前问题相关或无关，请自行判断]:\n" +
                "\n".join(f"- {t}" for t in history_texts)
            )
        current_text = self.latest_message.get("text", "").strip()
        if current_text:
            if history_texts:
                text_parts.append(f"\n[当前消息]: {current_text}")
            else:
                text_parts.append(current_text)

        if text_parts:
            contents.append(Content(type="text", data="\n".join(text_parts)))

        if not contents:
            logger.warning("消息既无可用图片、文件也无文本，跳过")
            return None

        logger.info(
            f"构造消息: {len(contents)} 个内容块 "
            f"(历史图片 {history_images}, 当前图片 {current_images}, "
            f"日志文件 {len(log_contents)}, 历史文本 {len(history_texts)} 条)"
        )
        return Message(
            role="user",
            content=contents,
            timestamp=datetime.now()
        )

    def send_reply(
        self,
        reply_text: str,
        elapsed_time: Optional[float] = None,
        tool_rounds: Optional[int] = None,
        doc_count: Optional[int] = None,
        mode: Optional[str] = None,
        record_id: Optional[str] = None,
    ) -> bool:
        """
        回复消息（使用消息卡片样式，保持消息线程）

        Args:
            reply_text: 回复文本
            elapsed_time: 回复耗时（秒），可选
            tool_rounds: 工具调用轮数（Agentic 模式），可选
            doc_count: 阅读文档数量（RAG 模式），可选
            mode: 处理模式（"agentic" / "rag" / "standard"），可选
            record_id: 对话历史记录 ID，可选（用于查询已有反馈）

        Returns:
            是否成功
        """
        if not self.latest_message:
            logger.error("❌ No message to reply to")
            return False

        try:
            from ai_assistant.utils.feishu_message import FeishuMessageBuilder
            from ai_assistant.core.feedback_manager import FeedbackManager

            token = self.get_tenant_access_token()
            message_id = self.latest_message["message_id"]
            chat_id = self.latest_message.get("chat_id", "")
            user_query = self.latest_message.get("text", "")

            logger.info(f"📤 Sending reply to message_id={message_id}, chat_id={chat_id}")
            logger.debug(f"Reply content: {reply_text[:100]}")

            # 查询已有的反馈记录（如果提供了 record_id）
            feedbacks = None
            if record_id:
                try:
                    feedback_mgr = FeedbackManager(
                        feedback_dir=getattr(self.assistant.config, 'feedback_dir', './data/feedback'),
                        db_manager=self.assistant.db_manager  # 启用双写
                    )
                    feedbacks = feedback_mgr.get_feedbacks_by_record_id(record_id)
                    if feedbacks:
                        logger.info(f"📝 Found {len(feedbacks)} existing feedbacks for record_id={record_id}")
                except Exception as e:
                    logger.warning(f"Failed to fetch feedbacks: {e}")

            # 构建卡片（带反馈按钮、元数据和已有反馈）
            payload = FeishuMessageBuilder.ai_reply_card(
                reply_text,
                message_id="placeholder",
                elapsed_time=elapsed_time,
                tool_rounds=tool_rounds,
                doc_count=doc_count,
                mode=mode,
                feedbacks=feedbacks,
                **self._resolve_ticket_button_args(record_id),
            )
            success, new_message_id = FeishuMessageBuilder.send(self.base_url, token, message_id, payload)

            # 注：record_id 映射由 main.py 的 _send_feishu_reply 统一处理，
            # 此处不再缓存 record_id（此方法为轮询兼容路径，飞书 webhook 不走）
            if success:
                self.latest_event = None
                self.latest_message = None
            return success

        except Exception as e:
            logger.error(f"❌ Error sending reply: {e}", exc_info=True)
            return False

    def clear_latest_event(self):
        """清除最新事件（处理完成后调用）"""
        self.latest_event = None
        self.latest_message = None

    def process_card_action(self, event_data: dict) -> dict:
        """
        处理飞书卡片交互事件（按钮点击），返回卡片交互响应体

        Args:
            event_data: 卡片交互事件数据

        Returns:
            响应体 dict，由 webhook 返回给飞书。可能是：
            - toast 提示：{"toast": {"type": "success", "content": "..."}}
            - 表单卡片：{"card": {"type": "raw", "data": {...}}}
            - 空 dict {}（无需响应时）

        处理流程：
        1. 表单提交（action=submit_dislike_feedback）：解析文字 → 存反馈 → 返回 toast
        2. 点赞：反查 record_id → 存反馈 → 返回 toast
        3. 首次点踩：反查 record_id → 返回带输入框的表单卡片，引导用户填写文字反馈

        注意：返回 card 会替换掉用户点击的那张卡片（飞书回调更新机制）。
        """
        try:
            event = event_data.get("event", {})
            action = event.get("action", {})
            context = event.get("context", {})
            logger.info(f"📝 Card action: event={event}")

            # 提取关键信息
            action_value = action.get("value", {})
            feedback_type = action_value.get("feedback_type", "")

            # message_id 从事件上下文获取（被点击的消息 ID）
            message_id = context.get("open_message_id", "")
            user_id = event.get("operator", {}).get("open_id", "")
            chat_id = context.get("open_chat_id", "")

            # ===== 分支 -1: 反馈卡片提交（submit_suggestion） =====
            # 独立于反馈/点踩流程：不依赖 feedback_type、record_id 与 FeedbackManager，
            # 需在构建 FeedbackManager 之前处理，避免无关依赖影响该分支。
            if action_value.get("action") == "submit_suggestion":
                form_value = action.get("form_value", {}) or {}
                suggestion_text = (form_value.get("suggestion", "") or "").strip()
                # 来源：卡片按钮 value 携带（定时邀请为 scheduled，手动引导为 manual），
                # 缺省按 scheduled 处理（该卡片主要用于定时反馈收集）
                source = action_value.get("source") or "scheduled"

                if not suggestion_text:
                    logger.warning("⚠️ submit_suggestion 建议内容为空")
                    return {"toast": {"type": "warning", "content": "请填写反馈内容后再提交"}}

                if not user_id:
                    logger.warning("⚠️ submit_suggestion 缺少 operator.open_id")
                    return {"toast": {"type": "error", "content": "暂无法提交反馈，请稍后再试"}}

                # 后台线程异步保存，立即返回 toast（避免飞书回调 3 秒超时）
                # 注意：本函数后续分支存在局部 `import threading`，若不在本分支内也导入，
                # threading 会在整个函数作用域被视作局部变量，此处会触发 UnboundLocalError
                import threading
                thread = threading.Thread(
                    target=self._async_save_suggestion,
                    args=(suggestion_text, user_id, source),
                )
                thread.daemon = True
                thread.start()

                logger.info(
                    f"📝 用户建议提交已受理（异步）: user={user_id}, "
                    f"source={source}, content_len={len(suggestion_text)}"
                )

                # 返回更新后的卡片（显示"已收到反馈"状态，替换原表单卡片）+ toast 提示
                import json
                received_payload = self._build_feedback_received_card(content=suggestion_text)
                received_card_data = json.loads(received_payload["content"])
                return {
                    "toast": {"type": "success", "content": "✅ 感谢您的反馈，我们已收到！"},
                    "card": {
                        "type": "raw",
                        "data": received_card_data,
                    },
                }

            # 通过飞书通讯录 API 获取反馈人昵称（无权限/失败时返回空串，不影响反馈保存）
            user_name = self.get_user_name(user_id)

            logger.info(f"📝 Card action: type={feedback_type}, message_id={message_id}, "
                       f"user={user_id}, user_name={user_name}, chat={chat_id}")

            from ai_assistant.core.feedback_manager import FeedbackManager
            feedback_mgr = FeedbackManager(
                feedback_dir=getattr(self.assistant.config, 'feedback_dir', './data/feedback'),
                db_manager=self.assistant.db_manager  # 启用双写
            )

            # ===== 分支 0: 取消点踩表单 =====
            if action_value.get("action") == "cancel_dislike_feedback":
                record_id = action_value.get("record_id")
                if not record_id:
                    logger.warning("⚠️ cancel_dislike_feedback missing record_id")
                    return {"toast": {"type": "info", "content": "已取消"}}

                # 查询该 record_id 的对话历史和已有反馈，返回原始卡片
                from ai_assistant.core.chat_history import ChatHistoryManager
                from ai_assistant.utils.feishu_message import FeishuMessageBuilder

                # 使用已有实例，避免重复初始化
                if not self.chat_history_manager:
                    return {"toast": {"type": "error", "content": "对话历史管理器未初始化"}}

                history_record = self.chat_history_manager.get_record_by_id(record_id)

                if not history_record:
                    return {"toast": {"type": "error", "content": "无法找到原始消息"}}

                # 获取所有反馈
                feedbacks = feedback_mgr.get_feedbacks_by_record_id(record_id)

                # 提取元数据
                metadata = history_record.get("metadata", {})
                mode = metadata.get("mode")
                tool_rounds = metadata.get("tool_rounds")
                doc_count = metadata.get("doc_count")
                latency_ms = history_record.get("latency_ms", 0)
                elapsed_time = latency_ms / 1000.0 if latency_ms else None

                # 构建原始卡片（恢复到点踩之前的状态）
                original_card_payload = FeishuMessageBuilder.ai_reply_card(
                    reply_text=history_record.get("answer", ""),
                    message_id="placeholder",
                    elapsed_time=elapsed_time,
                    tool_rounds=tool_rounds,
                    doc_count=doc_count,
                    mode=mode,
                    feedbacks=feedbacks,
                    **self._resolve_ticket_button_args(record_id),
                )

                # 转换为卡片交互响应格式
                import json
                card_data = json.loads(original_card_payload["content"])
                original_card = {
                    "card": {
                        "type": "raw",
                        "data": card_data
                    }
                }

                # 返回原始卡片（飞书会用它替换表单卡片）
                logger.info(f"✅ Canceled dislike feedback for record_id={record_id}")
                return original_card

            # ===== 分支 0.5: 转工单 =====
            if action_value.get("action") == "create_ticket":
                record_id = action_value.get("record_id")
                if not record_id:
                    logger.warning("⚠️ create_ticket missing record_id")
                    return {"toast": {"type": "error", "content": "暂无法创建工单，请稍后再试"}}

                # 异步创建工单
                import threading
                thread = threading.Thread(
                    target=self._async_create_ticket,
                    args=(record_id, user_id, user_name, chat_id)
                )
                thread.daemon = True
                thread.start()

                # 立即返回"创建中"提示
                logger.info(f"🎫 工单创建任务已启动（异步）: record_id={record_id}, user_id={user_id}")
                return {
                    "toast": {
                        "type": "info",
                        "content": "⏳ 工单创建中，稍后将私信通知您"
                    }
                }

            # ===== 分支 1: 确认点踩（降级方案，不填写文字） =====
            if action_value.get("action") == "confirm_dislike_feedback":
                record_id = action_value.get("record_id")
                if not record_id:
                    logger.warning("⚠️ confirm_dislike_feedback missing record_id")
                    return {"toast": {"type": "error", "content": "暂无法提交反馈，请稍后再试"}}

                # 保存点踩反馈（不带文字）
                feedback_id = feedback_mgr.save_feedback(
                    record_id=record_id,
                    session_id=chat_id,
                    source="feishu",
                    feedback_type="dislike",
                    feedback_text="",  # 降级方案：不收集文字反馈
                    user_name=user_name,
                    user_id=user_id,
                )
                logger.info(f"✅ Dislike feedback confirmed (no text): {feedback_id}")

                # 查询该 record_id 的对话历史和所有反馈，返回更新后的完整卡片
                from ai_assistant.core.chat_history import ChatHistoryManager
                from ai_assistant.utils.feishu_message import FeishuMessageBuilder

                # 使用已有实例，避免重复初始化
                if not self.chat_history_manager:
                    # 反馈已保存成功，返回成功提示（降级：不更新卡片）
                    logger.warning(f"⚠️ 反馈已保存但对话历史管理器未初始化: record_id={record_id}")
                    return {"toast": {"type": "success", "content": "✅ 感谢您的反馈"}}

                history_record = self.chat_history_manager.get_record_by_id(record_id)

                if not history_record:
                    # 反馈已保存成功，返回成功提示（降级：不更新卡片）
                    logger.warning(f"⚠️ 反馈已保存但查询历史记录失败: record_id={record_id}")
                    return {"toast": {"type": "success", "content": "✅ 感谢您的反馈"}}

                # 获取所有反馈
                feedbacks = feedback_mgr.get_feedbacks_by_record_id(record_id)

                # 提取元数据
                metadata = history_record.get("metadata", {})
                mode = metadata.get("mode")
                tool_rounds = metadata.get("tool_rounds")
                doc_count = metadata.get("doc_count")
                latency_ms = history_record.get("latency_ms", 0)
                elapsed_time = latency_ms / 1000.0 if latency_ms else None

                # 构建更新后的卡片
                updated_card_payload = FeishuMessageBuilder.ai_reply_card(
                    reply_text=history_record.get("answer", ""),
                    message_id="placeholder",
                    elapsed_time=elapsed_time,
                    tool_rounds=tool_rounds,
                    doc_count=doc_count,
                    mode=mode,
                    feedbacks=feedbacks,
                    **self._resolve_ticket_button_args(record_id),
                )

                # 转换为卡片交互响应格式
                import json
                card_data = json.loads(updated_card_payload["content"])
                updated_card = {
                    "card": {
                        "type": "raw",
                        "data": card_data
                    }
                }

                # 返回更新后的卡片（飞书会用它替换确认卡片）
                return updated_card

            # ===== 分支 2: 点踩表单提交（保留，兼容公有云飞书） =====
            # record_id 由表单按钮 value 携带回来，不依赖 message_cache（更稳）
            if action_value.get("action") == "submit_dislike_feedback":
                record_id = action_value.get("record_id")
                if not record_id:
                    logger.warning("⚠️ submit_dislike_feedback missing record_id")
                    return {"toast": {"type": "error", "content": "暂无法提交反馈，请稍后再试"}}

                # 从表单解析用户填写的文字（飞书 form 提交事件的 form_value，键为 input 的 name）
                form_value = action.get("form_value", {}) or {}
                feedback_text = form_value.get("feedback_text", "") or ""

                feedback_id = feedback_mgr.save_feedback(
                    record_id=record_id,
                    session_id=chat_id,
                    source="feishu",
                    feedback_type="dislike",
                    feedback_text=feedback_text,
                    user_name=user_name,
                    user_id=user_id,
                )
                logger.info(f"✅ Dislike feedback with text saved: {feedback_id}, "
                            f"text_len={len(feedback_text)}")

                from ai_assistant.utils.feishu_message import FeishuMessageBuilder

                # 恢复原消息卡片（追加反馈信息）：
                # 表单卡片替换了原回复卡片，这里返回带反馈信息的原卡片，飞书会用它替换表单卡片。
                # 若查询失败则降级返回 toast，保证用户仍有反馈。
                updated_card = None
                if self.chat_history_manager:
                    try:
                        history_record = self.chat_history_manager.get_record_by_id(record_id)
                        # 确保是有效的字典（不是 None 或 MagicMock）
                        if history_record and isinstance(history_record, dict) and "answer" in history_record:
                            feedbacks = feedback_mgr.get_feedbacks_by_record_id(record_id)
                            metadata = history_record.get("metadata") or {}
                            latency_ms = history_record.get("latency_ms", 0)
                            elapsed_time = latency_ms / 1000.0 if latency_ms else None
                            updated_card_payload = FeishuMessageBuilder.ai_reply_card(
                                reply_text=history_record.get("answer", ""),
                                message_id="placeholder",
                                elapsed_time=elapsed_time,
                                tool_rounds=metadata.get("tool_rounds"),
                                doc_count=metadata.get("doc_count"),
                                mode=metadata.get("mode"),
                                feedbacks=feedbacks,
                                **self._resolve_ticket_button_args(record_id),
                            )
                            import json
                            card_data = json.loads(updated_card_payload["content"])
                            updated_card = {
                                "card": {
                                    "type": "raw",
                                    "data": card_data
                                }
                            }
                    except Exception as e:
                        logger.warning(f"构建带反馈信息的原消息卡片失败，降级返回 toast: {e}")
                        updated_card = None

                # 启动后台线程重新生成答案（新发进度卡片，不更新原消息）
                import threading
                thread = threading.Thread(
                    target=self._async_regenerate_answer,
                    args=(record_id, feedback_text, user_id, user_name, chat_id)
                )
                thread.daemon = True
                thread.start()

                logger.info(
                    f"🔄 重新生成任务已启动（异步）: record_id={record_id}, "
                    f"chat_id={chat_id}"
                )

                # 返回带反馈信息的原消息卡片（替换反馈表单），或降级返回 toast
                if updated_card:
                    return updated_card
                else:
                    # 降级：无法恢复原消息卡片时，只返回 toast 提示
                    return {
                        "toast": {
                            "type": "success",
                            "content": "✅ 已收到反馈，正在重新生成答案..."
                        }
                    }

            # ===== 分支 4: 首次点赞 / 点踩 =====
            if not feedback_type or not message_id:
                logger.warning("Missing feedback_type or message_id in card action")
                return {}

            # 用飞书 message_id 反查对话历史 record_id
            with self._cache_lock:
                record_id = self.message_cache.get(message_id)

            if not record_id:
                logger.warning(f"⚠️ record_id not found in cache for message_id={message_id}, trying API fallback...")
                try:
                    # 使用已有实例，避免重复初始化
                    if not self.chat_history_manager:
                        logger.error("对话历史管理器未初始化")
                        return None  # 返回 None 而不是 continue

                    # 优先通过 message_id 精确查找
                    record_id = self.chat_history_manager.find_record_by_message_id(message_id, source="feishu")

                    if record_id:
                        logger.info(f"✅ Found record_id={record_id} via message_id lookup")
                    else:
                        # 兜底：通过 query 匹配查找
                        logger.debug("message_id 查找失败，尝试通过 query 匹配")
                        message_data = self.get_message(message_id)
                        if message_data:
                            # 从消息数据提取 query
                            query = self._extract_query_from_message(message_data)
                            if query:
                                record_id = self.chat_history_manager.find_record_by_query(chat_id, query, source="feishu")
                                if record_id:
                                    logger.info(f"✅ Found record_id={record_id} via query fallback")
                                else:
                                    logger.warning(f"⚠️ No matching record found for query (first 50 chars): {query[:50]}...")
                            else:
                                logger.warning("⚠️ Failed to extract query from message")
                        else:
                            logger.warning("⚠️ Failed to get message from API")
                except Exception as e:
                    logger.warning(f"⚠️ API fallback failed: {e}")

            if not record_id:
                return {"toast": {"type": "error", "content": "暂无法提交反馈，请稍后再试"}}

            logger.info(f"✅ Found record_id={record_id} for message_id={message_id}")

            # ===== 分支 2: 点赞 =====
            if feedback_type == "like":
                # 点赞：保存反馈 + 返回更新后的完整卡片（带反馈信息）
                feedback_id = feedback_mgr.save_feedback(
                    record_id=record_id,
                    session_id=chat_id,
                    source="feishu",
                    feedback_type="like",
                    user_name=user_name,
                    user_id=user_id,
                )
                logger.info(f"✅ Like feedback saved: {feedback_id}")

                # 查询该 record_id 的对话历史和所有反馈
                from ai_assistant.core.chat_history import ChatHistoryManager
                from ai_assistant.utils.feishu_message import FeishuMessageBuilder

                # 使用已有实例，避免重复初始化
                if not self.chat_history_manager:
                    # 反馈已保存成功，返回成功提示（降级：不更新卡片）
                    logger.warning(f"⚠️ 点赞反馈已保存但对话历史管理器未初始化: record_id={record_id}")
                    return {"toast": {"type": "success", "content": "✅ 感谢您的点赞反馈"}}

                history_record = self.chat_history_manager.get_record_by_id(record_id)

                if not history_record:
                    # 反馈已保存成功，返回成功提示（降级：不更新卡片）
                    logger.warning(f"⚠️ 点赞反馈已保存但查询历史记录失败: record_id={record_id}")
                    return {"toast": {"type": "success", "content": "✅ 感谢您的点赞反馈"}}

                # 获取所有反馈
                feedbacks = feedback_mgr.get_feedbacks_by_record_id(record_id)

                # 提取元数据
                metadata = history_record.get("metadata", {})
                mode = metadata.get("mode")
                tool_rounds = metadata.get("tool_rounds")
                doc_count = metadata.get("doc_count")
                latency_ms = history_record.get("latency_ms", 0)
                elapsed_time = latency_ms / 1000.0 if latency_ms else None

                # 构建更新后的卡片
                updated_card_payload = FeishuMessageBuilder.ai_reply_card(
                    reply_text=history_record.get("answer", ""),
                    message_id="placeholder",
                    elapsed_time=elapsed_time,
                    tool_rounds=tool_rounds,
                    doc_count=doc_count,
                    mode=mode,
                    feedbacks=feedbacks,
                    **self._resolve_ticket_button_args(record_id),
                )

                # 将 payload 转换为卡片交互响应格式
                # ai_reply_card 返回: {"msg_type": "interactive", "content": json.dumps(card)}
                # 卡片交互需要: {"card": {"type": "raw", "data": card}}
                import json
                card_data = json.loads(updated_card_payload["content"])
                updated_card = {
                    "card": {
                        "type": "raw",
                        "data": card_data
                    }
                }

                # 返回更新后的卡片（飞书会用它替换原卡片）
                return updated_card

            # ===== 分支 3: 点踩 =====
            # 首次点踩：返回表单卡片，引导用户填写文字反馈；
            # record_id 塞进表单按钮 value，提交时带回来（submit_dislike_feedback）。
            elif feedback_type == "dislike":
                logger.info(f"📝 Returning dislike feedback form for record_id={record_id}")
                return self._build_dislike_feedback_form(record_id)

            return {}

        except Exception as e:
            logger.error(f"Error processing card action: {e}", exc_info=True)
            return {}

    def _handle_feedback_command(
        self,
        text: str,
        user_id: str,
        chat_id: str,
        message_id: Optional[str] = None,
    ):
        """
        处理 /反馈 命令（用户主动提交意见/建议）

        命令格式：
            - /反馈 建议内容：保存建议并立即回复确认
            - /反馈：回复提示 + 引导卡片（填写建议内容后提交）

        注意：保存在独立后台线程中执行，立即回复确认，避免超过飞书回调 3 秒超时。

        Args:
            text: 消息文本（含 /反馈 前缀）
            user_id: 用户 open_id
            chat_id: 会话 ID
            message_id: 触发消息 ID（用于回复）
        """
        try:
            # 提取 /反馈 之后的内容（支持全角斜杠）
            content = text
            for prefix in ("/反馈", "／反馈"):
                if content.startswith(prefix):
                    content = content[len(prefix):]
                    break
            content = content.strip()

            # 未填写内容：回复使用说明并发送填写卡片，不保存空建议
            if not content:
                logger.info(f"📝 /反馈 命令未携带内容，返回填写卡片: user={user_id}")
                self._send_text_reply(
                    chat_id,
                    message_id,
                    "📝 请直接在命令后填写您的意见或建议，例如：\n/反馈 建议增加更多文档检索范围",
                )
                # 发送引导卡片（input + 提交按钮），供用户填写后提交
                survey_card = self._build_feedback_survey_card(source="manual")
                self._send_card_to_chat(chat_id, survey_card)
                return

            # 立即回复确认（不等待数据库写入）
            self._send_text_reply(
                chat_id,
                message_id,
                "✅ 已收到您的反馈，感谢您的建议！我们会认真查看并持续改进。",
            )

            # 后台线程异步保存，避免阻塞 webhook 响应（飞书 3 秒超时限制）
            thread = threading.Thread(
                target=self._async_save_suggestion,
                args=(content, user_id, "manual"),
            )
            thread.daemon = True
            thread.start()

            logger.info(
                f"📝 /反馈 命令已受理（异步保存）: user={user_id}, "
                f"content_len={len(content)}"
            )

        except Exception as e:
            logger.error(f"❌ 处理 /反馈 命令失败: {e}", exc_info=True)
            # 兜底回复，不让用户无感知
            try:
                self._send_text_reply(
                    chat_id,
                    message_id,
                    "❌ 反馈提交失败，请稍后重试",
                )
            except Exception:
                logger.error(f"发送 /反馈 失败提示异常: {e}")

    def _async_save_suggestion(
        self,
        content: str,
        user_id: str,
        source: str = "manual",
        user_name: Optional[str] = None,
    ):
        """
        后台异步保存用户建议到 UserSuggestionDB

        参考 _async_regenerate_answer 的异步模式：在独立线程中执行耗时操作，
        避免阻塞飞书卡片/消息回调（3 秒超时限制）。

        Args:
            content: 建议内容
            user_id: 用户 open_id
            source: 来源，"manual"（用户主动提交）或 "scheduled"（定期邀请收集）
            user_name: 用户昵称（可选，未提供时再调用通讯录接口获取）
        """
        try:
            import uuid
            from ai_assistant.models.user_suggestion_db import (
                UserSuggestionDB,
                SuggestionSource,
                SuggestionStatus,
            )

            if not content or not content.strip():
                logger.warning("⚠️ 建议内容为空，跳过保存")
                return

            if not user_id:
                logger.warning("⚠️ 用户 ID 为空，跳过建议保存")
                return

            db_manager = getattr(self.assistant, "db_manager", None) if self.assistant else None
            if not db_manager:
                logger.error("❌ 数据库管理器未初始化，无法保存用户建议")
                return

            # 获取用户昵称（失败不影响保存）
            if not user_name:
                try:
                    user_name = self.get_user_name(user_id) or ""
                except Exception as e:
                    logger.warning(f"获取用户昵称失败（不影响建议保存）: {e}")

            # 来源映射到枚举
            source_enum = (
                SuggestionSource.SCHEDULED
                if source == "scheduled"
                else SuggestionSource.MANUAL
            )

            suggestion_id = str(uuid.uuid4())
            db_record = UserSuggestionDB(
                suggestion_id=suggestion_id,
                user_id=user_id,
                user_name=user_name,
                content=content.strip(),
                source=source_enum,
                status=SuggestionStatus.PENDING,
                created_at=datetime.now(),
            )

            with db_manager.get_session() as session:
                session.add(db_record)
                session.commit()

            logger.info(
                f"✅ 用户建议已保存: suggestion_id={suggestion_id}, "
                f"source={source_enum.value}, content_len={len(content)}"
            )

        except Exception as e:
            logger.error(f"❌ 异步保存用户建议失败: {e}", exc_info=True)

    def _build_feedback_survey_card(self, source: str = "scheduled") -> dict:
        """
        构建用户反馈收集卡片（markdown 说明 + input 输入框 + 提交按钮）

        卡片结构（1.0 格式）：
        - markdown 说明文字
        - form 表单：input 输入框（name=suggestion）+ 提交按钮
        - 提交按钮 action=submit_suggestion，value 携带 source

        Args:
            source: 建议来源，"manual" 或 "scheduled"

        Returns:
            卡片消息 payload（{"msg_type": "interactive", "content": "..."}），
            可直接交给 _send_card_to_chat 发送
        """
        card = {
            "config": {
                "wide_screen_mode": True,
                "update_multi": True,
            },
            "header": {
                "template": "blue",
                "title": {
                    "tag": "plain_text",
                    "content": "📝 用户反馈与建议",
                },
            },
            "elements": [
                {
                    "tag": "markdown",
                    "content": "感谢您使用 智慧法庭 AI 助手！\n\n"
                               "您对功能、回答质量或使用体验有任何意见或建议，欢迎告诉我们。\n"
                               "您的反馈将帮助我们把功能做得更好。",
                },
                {
                    "tag": "form",
                    "name": "suggestion_form",
                    "elements": [
                        {
                            "tag": "input",
                            "name": "suggestion",
                            "required": True,
                            "placeholder": {
                                "tag": "plain_text",
                                "content": "请输入您的意见或建议（如功能需求、回答问题、使用体验等）",
                            },
                            "max_length": 1000,
                        },
                        {
                            "tag": "button",
                            "text": {
                                "tag": "plain_text",
                                "content": "✅ 提交反馈",
                            },
                            "type": "primary",
                            "action_type": "form_submit",
                            "name": "submit_suggestion",
                            "value": {
                                "action": "submit_suggestion",
                                "source": source,
                            },
                        },
                    ],
                },
            ],
        }
        return {
            "msg_type": "interactive",
            "content": json.dumps(card, ensure_ascii=False),
        }

    def _build_feedback_received_card(self, content: str) -> dict:
        """
        构建"已收到反馈"的确认卡片（用于反馈提交成功后更新原卡片）

        卡片结构（1.0 格式）：
        - 标题：📝 已收到反馈
        - markdown 显示用户提交的反馈内容
        - markdown 显示感谢语
        - 不含输入框和按钮（表示已完成提交）

        Args:
            content: 用户提交的反馈内容

        Returns:
            卡片消息 payload（{"msg_type": "interactive", "content": "..."}），
            可用于卡片交互响应的 card.data 部分
        """
        # 截断过长的内容（防止卡片过大）
        display_content = content[:500] + "..." if len(content) > 500 else content

        card = {
            "config": {
                "wide_screen_mode": True,
                "update_multi": True,
            },
            "header": {
                "template": "green",
                "title": {
                    "tag": "plain_text",
                    "content": "📝 已收到反馈",
                },
            },
            "elements": [
                {
                    "tag": "markdown",
                    "content": f"**您的反馈内容：**\n{display_content}",
                },
                {
                    "tag": "hr",
                },
                {
                    "tag": "markdown",
                    "content": "✅ 感谢您的宝贵意见！我们会认真查看并持续改进。",
                },
            ],
        }
        return {
            "msg_type": "interactive",
            "content": json.dumps(card, ensure_ascii=False),
        }

    def _build_dislike_feedback_form(self, record_id: str) -> dict:
        """
        构建点踩后的文字反馈表单卡片响应体

        Args:
            record_id: 关联的对话历史记录主键，塞进提交按钮 value 携带回来

        Returns:
            飞书卡片交互响应体（降级方案：不使用 form，改用普通按钮）

        注意：私有化飞书可能不支持 form/input 组件，改用简单的按钮方案：
        - 点踩后直接保存（不填写文字）
        - 提供「确认」和「取消」按钮
        """
        return {
    "card": {
        "type": "raw",
        "data": {
            "config": {
                "wide_screen_mode": True
            },
            "header": {
                "template": "orange",
                "title": {
                    "tag": "plain_text",
                    "content": "📝 请告诉我们哪里不准确"
                }
            },
            "elements": [
                {
                    "tag": "form",
                    "name": "dislike_feedback_form",
                    "elements": [
                        {
                            "tag": "input",
                            "name": "feedback_text",
                            "required": False,
                            "placeholder": {
                                "tag": "plain_text",
                                "content": "请描述不准确的地方（选填，直接点提交也可）"
                            },
                            "max_length": 500
                        },
                        {
                            "tag": "column_set",
                            "flex_mode": "none",
                            "horizontal_spacing": "medium",
                            "columns": [
                                {
                                    "tag": "column",
                                    "width": "auto",
                                    "vertical_align": "top",
                                    "elements": [
                                        {
                                            "tag": "button",
                                            "text": {
                                                "tag": "plain_text",
                                                "content": "✅ 确认"
                                            },
                                            "type": "primary",
                                            "action_type": "form_submit",
                                            "name": "submit_dislike_feedback",
                                            "value": {
                                                "feedback_type": "dislike",
                                                "action": "submit_dislike_feedback",
                                                "record_id": str(record_id)
                                            }
                                        }
                                    ]
                                },
                                {
                                    "tag": "column",
                                    "width": "auto",
                                    "vertical_align": "top",
                                    "elements": [
                                        {
                                            "tag": "button",
                                            "text": {
                                                "tag": "plain_text",
                                                "content": "❌ 取消"
                                            },
                                            "type": "default",
                                            "action_type": "form_submit",
                                            "name": "cancel_dislike_feedback",
                                            "value": {
                                                "action": "cancel_dislike_feedback",
                                                "record_id": str(record_id)
                                            }
                                        }
                                    ]
                                }
                            ]
                        }
                    ]
                }
            ]
        }
    }
}

    def _send_text_reply(self, chat_id: str, message_id: str, text: str) -> bool:
        """
        发送纯文本回复消息

        Args:
            chat_id: 会话 ID
            message_id: 要回复的消息 ID
            text: 消息文本

        Returns:
            是否成功
        """
        try:
            token = self.get_tenant_access_token()
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json"
            }

            # 使用 reply API 回复消息
            if message_id:
                url = f"{self.base_url}/open-apis/im/v1/messages/{message_id}/reply"
                payload = {
                    "msg_type": "text",
                    "content": json.dumps({"text": text}),
                }
                params = {}
            else:
                # 如果没有 message_id，直接发送到 chat
                url = f"{self.base_url}/open-apis/im/v1/messages"
                payload = {
                    "receive_id": chat_id,
                    "msg_type": "text",
                    "content": json.dumps({"text": text}),
                }
                params = {"receive_id_type": "chat_id"}

            logger.debug(f"发送文本消息到 chat_id={chat_id}, message_id={message_id}")
            response = requests.post(url, headers=headers, json=payload, params=params, timeout=10)
            response.raise_for_status()

            result = response.json()
            if result.get("code") == 0:
                logger.info(f"文本消息发送成功")
                return True
            else:
                logger.warning(f"文本消息发送失败: {result.get('msg')}")
                return False
        except Exception as e:
            logger.error(f"发送文本消息失败: {e}", exc_info=True)
            return False

    def _send_ephemeral_message(self, user_id: str, chat_id: str, text: str) -> bool:
        """
        发送临时消息（ephemeral message，仅发送者可见）

        Args:
            user_id: 用户 open_id
            chat_id: 会话 ID
            text: 消息文本

        Returns:
            是否成功
        """
        try:
            token = self.get_tenant_access_token()
            url = f"{self.base_url}/open-apis/im/v1/messages"
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json"
            }
            params = {"receive_id_type": "open_id"}
            payload = {
                "receive_id": user_id,
                "msg_type": "text",
                "content": json.dumps({"text": text})
            }

            logger.debug(f"Sending ephemeral message to user={user_id}")
            response = requests.post(url, headers=headers, json=payload, params=params, timeout=10)
            response.raise_for_status()

            result = response.json()
            if result.get("code") == 0:
                logger.info(f"Ephemeral message sent successfully")
                return True
            else:
                logger.warning(f"Failed to send ephemeral message: {result.get('msg')}")
                return False
        except Exception as e:
            logger.error(f"Error sending ephemeral message: {e}")
            return False

    def _send_welcome_message(self, chat_id: str):
        """
        向群聊发送欢迎消息

        Args:
            chat_id: 群聊 ID
        """
        logger.info(f"📤 _send_welcome_message called with chat_id={chat_id}")

        try:
            logger.info("🔑 Getting tenant access token...")
            token = self.get_tenant_access_token()
            logger.info(f"✅ Token obtained: {token[:20]}...")

            url = f"{self.base_url}/open-apis/im/v1/messages"
            logger.info(f"🌐 API URL: {url}")

            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json"
            }

            # 检查欢迎消息中是否包含 HTTP 链接，如果有则使用富文本发送
            logger.info("🔨 Building welcome message content...")
            msg_type, content = self._build_welcome_content(self.welcome_message)
            logger.info(f"📋 Message type: {msg_type}")
            logger.debug(f"📄 Message content: {content}")

            params = {"receive_id_type": "chat_id"}
            payload = {
                "receive_id": chat_id,
                "msg_type": msg_type,
                "content": content
            }

            logger.info(f"📤 Sending welcome message to chat_id={chat_id}")
            logger.debug(f"Request payload: {json.dumps(payload, ensure_ascii=False)}")

            response = requests.post(url, headers=headers, json=payload, params=params, timeout=10)
            logger.info(f"📡 Response status: {response.status_code}")
            logger.debug(f"Response headers: {response.headers}")

            response.raise_for_status()
            result = response.json()
            logger.info(f"📥 Response body: {json.dumps(result, ensure_ascii=False)}")

            if result.get("code") == 0:
                logger.info(f"✅ Welcome message sent successfully to chat {chat_id}")
            else:
                logger.error(f"❌ Failed to send welcome message: code={result.get('code')}, msg={result.get('msg')}")

        except Exception as e:
            logger.error(f"❌ Error sending welcome message: {e}", exc_info=True)

    def _build_welcome_content(self, text: str) -> tuple:
        """
        构建欢迎消息内容，自动检测链接并使用富文本格式

        Args:
            text: 欢迎消息文本

        Returns:
            (msg_type, content_json_str) 元组
        """
        import re
        url_pattern = re.compile(r'(https?://\S+)')
        urls = url_pattern.findall(text)

        if not urls:
            # 纯文本消息
            return "text", json.dumps({"text": text})

        # 包含链接，使用富文本（post）格式，链接可点击跳转
        parts = url_pattern.split(text)
        content_elements = []

        for part in parts:
            if not part:
                continue
            if url_pattern.match(part):
                content_elements.append({
                    "tag": "a",
                    "text": part,
                    "href": part
                })
            else:
                content_elements.append({
                    "tag": "text",
                    "text": part
                })

        post_content = {
            "zh_cn": {
                "content": [content_elements]
            }
        }

        return "post", json.dumps(post_content)

