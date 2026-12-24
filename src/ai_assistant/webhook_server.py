"""
Webhook 服务器

接收飞书事件回调，将事件放入队列由线程池并发处理
"""
import base64
import binascii
import hmac
import json
import queue
import re
from flask import Flask, request, jsonify, send_from_directory, Response
from loguru import logger
from typing import Any, List, Optional, Tuple
import os
from ai_assistant.core.feedback_manager import FeedbackManager
from ai_assistant.core.models import Message, message_plain_text
from ai_assistant.utils.log_summary import summarize_obj

# Web 端单次请求允许携带的日志文件数上限（防止一次塞几十个文件把上下文/磁盘打满）
_MAX_WEB_LOG_FILES = 5

# 文件消息常常只有附件没有文字，给一句默认提问，避免 AI 收到空 query
_DEFAULT_LOG_FILE_QUESTION = "请分析这个日志文件中的问题。"

# 请求体上限：base64 编码膨胀约 1.37 倍，另留余量给 JSON 结构与文字字段。
# 不设上限时 request.get_json() 会把整个 body 读进内存，5 个 20MB 文件的
# 并发请求足以把内存打满。
_MAX_CONTENT_LENGTH = int(_MAX_WEB_LOG_FILES * 20 * 1024 * 1024 * 1.5)

# 会话 ID 白名单格式：仅字母数字、下划线、短横线、点，长度 1-64。
# session_id 会作为日志文件的落地子目录名（sanitize_filename 已挡住路径穿越），
# 但前端可传任意字符串，不限制格式就能在落地目录下无限创建子目录。
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")

# 鉴权失败的响应码：用 403 而非本文件其他分支惯用的 200。
# 伪造请求不存在"飞书会重试"的顾虑；反过来，如果是部署配置错位（配了 encrypt_key
# 但飞书控制台推的是明文），403 会直接出现在飞书开放平台的推送失败统计里，
# 比只在本地日志写一行更容易被发现。代价是飞书会对该事件重试若干次。
_AUTH_FAILED_STATUS = 403


def _merge_unreplied_user_message(previous: Message, current: Message) -> Message:
    """
    合并上下文末尾未回复的 user 消息与本轮新消息（Web 同 session 重发场景）。

    上一轮请求失败未写 assistant 时，上下文末尾会残留一条 user 消息；若直接追加
    本轮 user 会形成相邻 user（provider 侧判定"角色必须交替"）。合并为一条：
    - 文本完全相同（同一消息重发）：只保留一份文本；
    - 文本不同：上一轮未回复文本在前、本轮内容在后，两方都不丢弃；
    - 非文本内容（图片/日志文件等）取并集，避免附件丢失。

    Args:
        previous: 上下文末尾的未回复 user 消息
        current: 本轮新构造的 user 消息

    Returns:
        合并后的 user 消息（metadata 优先取本轮，便于鉴权用当前发言人身份）
    """
    prev_text = message_plain_text(previous)
    cur_text = message_plain_text(current)
    same_text = bool(prev_text) and prev_text == cur_text

    merged_content = list(previous.content)
    if same_text:
        # 文本块已在 previous 中，只并入本轮的非文本块（如新附件）
        merged_content.extend(
            c for c in current.content
            if not (c.type == "text" and isinstance(c.data, str))
        )
    else:
        merged_content.extend(current.content)

    return Message(
        role="user",
        content=merged_content,
        timestamp=current.timestamp,
        metadata=current.metadata or previous.metadata,
    )


class WebhookServer:
    """Webhook 服务器（生产者角色，只负责接收事件并放入队列）"""

    def __init__(self, host: str = "0.0.0.0", port: int = 8080, web_frontend_enabled: bool = False, admin_path: str = "/admin"):
        """
        初始化 Webhook 服务器

        Args:
            host: 监听地址
            port: 监听端口
            web_frontend_enabled: 是否启用自有前端 Web（首页 / Web 聊天 / Web 反馈）。
                默认关闭，因当前前端无鉴权。关闭时不注册这些路由，使其真正不可访问；
                飞书 webhook 与健康检查始终可用。
            admin_path: 管理员入口路径（默认 /admin）
        """
        # 前端始终启用 static_folder，但通过自定义路由控制访问权限
        self.app = Flask(__name__)

        # 限制请求体大小：超限时 Flask 直接返回 413，不会把整个 body 读进内存
        self.app.config["MAX_CONTENT_LENGTH"] = _MAX_CONTENT_LENGTH
        self.host = host
        self.port = port
        self.web_frontend_enabled = web_frontend_enabled
        self.feishu_adapter = None
        self.event_queue: Optional[queue.Queue] = None  # 事件队列（由外部注入）
        self.server = None  # 用于存储 waitress 服务器实例

        # 静态文件目录（src/ai_assistant/static/）
        self.static_dir = os.path.join(os.path.dirname(__file__), "static")

        # 管理员入口路径（去除尾斜杠，确保一致性）
        self.admin_path = admin_path.rstrip('/')

        # 验证管理员路径不与保留路径冲突
        reserved_paths = ['/', '/api', '/webhook', '/health', '/static']
        if self.admin_path in reserved_paths or self.admin_path.startswith('/api/') or self.admin_path.startswith('/webhook/'):
            raise ValueError(f"管理员路径 {self.admin_path} 与保留路径冲突，请配置其他路径")

        # 初始化 FeedbackManager（延迟到 set_assistant 时获取 db_manager）
        self.feedback_manager = None

        # 用于存储 API 相关组件
        self.user_manager = None
        self.chat_history_db = None

        # 工单按钮配置（由 main.py 注入，默认禁用）
        self.ticket_button_config = {
            "enabled": False,
            "text": "📋 提交工单",
            "url": ""
        }

        # ===== 始终注册：飞书 webhook 与健康检查（不受前端开关影响）=====
        self.app.add_url_rule(
            "/webhook/feishu",
            "feishu_webhook",
            self.handle_feishu_webhook,
            methods=["POST"]
        )

        self.app.add_url_rule(
            "/health",
            "health_check",
            self.health_check,
            methods=["GET"]
        )

        self.app.add_url_rule(
            "/webhook/feishu/card",
            "feishu_card",
            self.handle_feishu_card,
            methods=["POST"]
        )

        # ===== 注册静态文件路由（只放行 css/js/vendor）=====
        self.app.add_url_rule(
            "/static/<path:filename>",
            "static_files",
            self.serve_static,
            methods=["GET"]
        )

        # ===== 注册认证和管理 API（需要会话鉴权，始终注册）=====
        self._register_api_blueprints()

        # ===== 注册页面路由（需要登录，web_frontend_enabled 为 True 时注册）=====
        if self.web_frontend_enabled:
            # 普通用户入口
            self.app.add_url_rule("/", "index", self.serve_index, methods=["GET"])
            self.app.add_url_rule("/login", "user_login", self.serve_user_login, methods=["GET"])
            self.app.add_url_rule("/profile", "user_profile", self.serve_user_profile, methods=["GET"])

            # 管理员入口（路径可配置）
            # {admin_path} 重定向到 {admin_path}/（尾斜杠规范化）
            if self.admin_path != '/':  # 根路径不需要重定向
                self.app.add_url_rule(
                    self.admin_path,
                    "admin_root_redirect",
                    lambda: self._redirect_with_trailing_slash(),
                    methods=["GET"]
                )

            # 管理员登录页：{admin_path}/
            self.app.add_url_rule(
                f"{self.admin_path}/",
                "admin_login",
                self.serve_admin_login,
                methods=["GET"]
            )
            # 用户管理页：{admin_path}/users
            self.app.add_url_rule(
                f"{self.admin_path}/users",
                "admin_users",
                self.serve_admin_users,
                methods=["GET"]
            )
            # 数据管理页：{admin_path}/data
            self.app.add_url_rule(
                f"{self.admin_path}/data",
                "admin_data",
                self.serve_admin_data,
                methods=["GET"]
            )

            # /api/chat 和 /api/feedback 也需要登录
            self.app.add_url_rule(
                "/api/chat",
                "chat",
                self.handle_chat,
                methods=["POST"]
            )

            self.app.add_url_rule(
                "/api/feedback",
                "feedback",
                self.handle_feedback,
                methods=["POST"]
            )

            self.app.add_url_rule(
                "/api/chat/stream",
                "chat_stream",
                self.handle_chat_stream,
                methods=["POST"]
            )

            logger.info(f"前端页面路由已启用，管理员入口: {self.admin_path}")
        else:
            logger.info("前端页面路由已禁用；仅飞书 webhook、API 与 /health 可用")

        # 注册 after_request 钩子，确保所有响应都有 CSRF cookie
        self.app.after_request(self._ensure_csrf_cookie_middleware)

        # 用于存储 AI Provider 和 Context Manager 的引用
        self.ai_provider = None
        self.context_manager = None
        # 日志文件管理器（Web 端上传 .log/.txt/zip 时落地并注入 AI 上下文）。
        # 默认 None：未注入时 /api/chat 只拒绝带文件的请求并给出明确提示，
        # 纯文本/图片提问不受影响，保证不接线也能正常工作。
        self.log_file_manager = None

    def _ensure_csrf_cookie_middleware(self, response):
        """
        CSRF cookie 中间件：确保所有响应都携带 CSRF cookie。
        如果请求中已有合法的 CSRF cookie，保持不变；否则生成新的。
        """
        import secrets
        from flask import request

        # 跳过静态资源和 webhook 路径
        if request.path.startswith('/static/') or request.path.startswith('/webhook/'):
            return response

        existing_csrf = request.cookies.get('ai_csrf', '')
        # 只有当前 cookie 不存在或格式不合法时才生成新值
        if not existing_csrf or len(existing_csrf) < 16:
            new_csrf = secrets.token_urlsafe(32)
            response.set_cookie(
                'ai_csrf',
                new_csrf,
                max_age=86400,  # 24 小时
                httponly=False,  # 前端需要读取
                samesite='Lax',
                secure=False
            )

        return response

    def _check_login(self):
        """
        检查用户是否已登录

        Returns:
            (user_dict, error_response)
            如果已登录，返回 (user, None)
            如果未登录，返回 (None, (json_response, status_code))
        """
        token = request.cookies.get('ai_session', '')

        if not token:
            return None, (jsonify({"message": "未登录"}), 401)

        if not self.user_manager:
            return None, (jsonify({"message": "认证服务未初始化"}), 503)

        user = self.user_manager.validate_session(token)
        if not user:
            return None, (jsonify({"message": "会话已过期或无效"}), 401)

        return user, None

    def _redirect_with_trailing_slash(self):
        """重定向到带尾斜杠的路径（用于 {admin_path} → {admin_path}/）"""
        from flask import redirect, request
        return redirect(request.path + '/', code=302)

    def serve_static(self, filename):
        """
        提供静态文件服务，只放行 css/js/vendor 目录
        """
        # 只允许访问 css、js、vendor 子目录
        allowed_prefixes = ('css/', 'js/', 'vendor/')
        if not any(filename.startswith(prefix) for prefix in allowed_prefixes):
            return jsonify({"error": "Forbidden"}), 403

        try:
            return send_from_directory(self.static_dir, filename)
        except Exception as e:
            logger.error(f"Error serving static file {filename}: {e}")
            return jsonify({"error": "File not found"}), 404

    def _serve_html_with_ticket_config(self, filename: str) -> Response:
        """
        读取 HTML 文件并注入工单按钮配置到全局变量 window.__TICKET_BUTTON_CONFIG__

        Args:
            filename: HTML 文件名（相对于 static_dir）

        Returns:
            Flask Response
        """
        html_path = os.path.join(self.static_dir, filename)
        with open(html_path, "r", encoding="utf-8") as f:
            html = f.read()

        # 注入配置脚本（在 </head> 前插入，确保 js 加载时可用）
        config_json = json.dumps(self.ticket_button_config, ensure_ascii=False)
        config_script = f"<script>window.__TICKET_BUTTON_CONFIG__ = {config_json};</script>\n"
        html = html.replace("</head>", config_script + "</head>", 1)

        return Response(html, mimetype="text/html")

    def serve_index(self):
        """返回聊天首页（需要登录）"""
        user, error_resp = self._check_login()
        if error_resp:
            # 未登录，跳转到登录页
            from flask import redirect
            return redirect('/login')

        try:
            return self._serve_html_with_ticket_config("index.html")
        except Exception as e:
            logger.error(f"Error serving index.html: {e}")
            return jsonify({"error": "index.html not found"}), 404

    def serve_user_login(self):
        """返回用户登录页"""
        try:
            return send_from_directory(self.static_dir, "login.html")
        except Exception as e:
            logger.error(f"Error serving login.html: {e}")
            return jsonify({"error": "login.html not found"}), 404

    def serve_user_profile(self):
        """返回用户个人中心页（需要登录）"""
        user, error_resp = self._check_login()
        if error_resp:
            from flask import redirect
            return redirect('/login')

        try:
            return self._serve_html_with_ticket_config("user-profile.html")
        except Exception as e:
            logger.error(f"Error serving user-profile.html: {e}")
            return jsonify({"error": "user-profile.html not found"}), 404

    def serve_admin_login(self):
        """返回管理员登录页"""
        try:
            return send_from_directory(os.path.join(self.static_dir, "admin"), "login.html")
        except Exception as e:
            logger.error(f"Error serving admin/login.html: {e}")
            return jsonify({"error": "admin/login.html not found"}), 404

    def serve_admin_users(self):
        """返回管理员用户管理页（需要管理员登录）"""
        user, error_resp = self._check_login()
        if error_resp:
            from flask import redirect
            return redirect(f'{self.admin_path}/')

        # 检查是否是管理员
        if user.get('role') != 'admin':
            from flask import redirect
            return redirect(f'{self.admin_path}/')

        try:
            return send_from_directory(os.path.join(self.static_dir, "admin"), "users.html")
        except Exception as e:
            logger.error(f"Error serving admin/users.html: {e}")
            return jsonify({"error": "admin/users.html not found"}), 404

    def serve_admin_data(self):
        """返回管理员数据管理页（需要管理员登录）"""
        user, error_resp = self._check_login()
        if error_resp:
            from flask import redirect
            return redirect(f'{self.admin_path}/')

        # 检查是否是管理员
        if user.get('role') != 'admin':
            from flask import redirect
            return redirect(f'{self.admin_path}/')

        try:
            return send_from_directory(os.path.join(self.static_dir, "admin"), "data.html")
        except Exception as e:
            logger.error(f"Error serving admin/data.html: {e}")
            return jsonify({"error": "admin/data.html not found"}), 404

    def _register_api_blueprints(self):
        """
        注册 API Blueprint（认证、管理员、数据查询接口、用户个人接口）

        这些接口通过服务端会话鉴权，始终注册（不受 web_frontend_enabled 影响）
        """
        from ai_assistant.api.auth import auth_bp
        from ai_assistant.api.admin import admin_bp
        from ai_assistant.api.data import data_bp
        from ai_assistant.api.user import user_bp

        self.app.register_blueprint(auth_bp)
        self.app.register_blueprint(admin_bp)
        self.app.register_blueprint(data_bp)
        self.app.register_blueprint(user_bp)

        logger.info("API Blueprint 已注册（认证、管理员、数据查询接口、用户个人接口）")

    def set_api_components(
        self,
        user_manager,
        chat_history_manager,
        doc_manager=None,
        feedback_survey_scheduler=None,
    ):
        """
        设置 API 组件（用于认证、数据查询和用户个人接口）

        Args:
            user_manager: UserManager 实例
            chat_history_manager: ChatHistoryManager 实例（JSONL 管理器）
            doc_manager: FeishuDocManager 实例（可选，用于知识库引用洞察的全量文档清单）
            feedback_survey_scheduler: FeedbackSurveyScheduler 实例（可选，反馈邀请工具）
        """
        from ai_assistant.api.auth import init_auth
        from ai_assistant.api.admin import init_admin
        from ai_assistant.api.data import init_data
        from ai_assistant.api.user import init_user
        from ai_assistant.core.chat_history_db import ChatHistoryDBQuery
        from ai_assistant.core.feedback_db_query import FeedbackDBQuery
        from ai_assistant.core.kb_insights import KBInsightsQuery
        from ai_assistant.core.user_suggestion_db_query import UserSuggestionDBQuery

        self.user_manager = user_manager

        # 创建数据库查询实例（需要从 user_manager 获取 db_manager）
        db_manager = user_manager.db_manager
        chat_history_db_query = ChatHistoryDBQuery(db_manager)
        feedback_db_query = FeedbackDBQuery(db_manager)
        kb_insights_query = KBInsightsQuery(db_manager)
        user_suggestion_db_query = UserSuggestionDBQuery(db_manager)

        # 初始化各个 API 模块
        init_auth(user_manager)
        init_admin(user_manager, kb_insights_query, doc_manager, feedback_survey_scheduler)
        init_data(chat_history_db_query, feedback_db_query, user_manager, user_suggestion_db_query)
        init_user(chat_history_db_query, feedback_db_query, user_manager)

        logger.info("API 组件已注入（UserManager, ChatHistoryDBQuery, FeedbackDBQuery, KBInsightsQuery, UserSuggestionDBQuery）")

    def set_feishu_adapter(self, adapter):
        """
        设置飞书适配器，并立即检查 webhook 鉴权配置。

        在这里而不是在 main.py 里做鉴权告警：适配器注入是服务端第一次拿到
        encrypt_key / verification_token 的时刻，也是启动流程的一部分，
        放在此处可以保证任何接线方式都会被检查到，不依赖调用方记得调。

        Args:
            adapter: FeishuBotAdapter 实例
        """
        self.feishu_adapter = adapter
        self.warn_if_webhook_unauthenticated()

    def set_event_queue(self, event_queue: queue.Queue):
        """
        设置事件队列

        Args:
            event_queue: 事件队列，webhook 收到事件后放入队列
        """
        self.event_queue = event_queue

    def set_ai_components(self, ai_provider, context_manager, log_file_manager=None):
        """
        设置 AI 组件（用于 Web 聊天接口）

        Args:
            ai_provider: AI Provider 实例
            context_manager: Context Manager 实例
            log_file_manager: 日志文件管理器实例（可选，缺省时 Web 端不支持上传日志文件）
        """
        self.ai_provider = ai_provider
        self.context_manager = context_manager
        if log_file_manager is not None:
            self.log_file_manager = log_file_manager

    def set_log_file_manager(self, log_file_manager):
        """
        设置日志文件管理器（用于 Web 端上传日志文件）

        与 set_ai_components 的可选参数等价，单独提供 setter 便于在不改动
        既有调用的前提下接线。未调用时 Web 端收到 files 字段会返回明确错误，
        而不是静默丢弃附件。

        Args:
            log_file_manager: LogFileManager 实例
        """
        self.log_file_manager = log_file_manager

    def set_ticket_button_config(self, enabled: bool = False, text: str = "📋 提交工单", url: str = ""):
        """
        设置工单按钮配置（用于 Web 前端展示）

        Args:
            enabled: 是否启用工单按钮
            text: 按钮文案
            url: 点击后跳转的URL
        """
        self.ticket_button_config = {
            "enabled": bool(enabled),
            "text": text or "📋 提交工单",
            "url": url or ""
        }

    def handle_feishu_webhook(self):
        """
        处理飞书 webhook 回调：立即返回 200，将原始事件放入队列异步处理

        飞书要求 3 秒内返回 HTTP 200，否则会认为推送失败。
        因此这里只做最基本的验证，立即返回 200，所有业务逻辑在后台处理。
        """
        from ai_assistant.core.trace_context import with_new_trace_id

        trace_id = with_new_trace_id()

        try:
            data = request.get_json()

            if not data:
                logger.warning("Empty webhook data received")
                return jsonify({"error": "Empty data"}), 400

            # 接收日志只打"是否加密 + 密文长度"：密文正文上千字符且不可读，
            # 整段 dump 会把日志文件刷爆。真实报文需要排查时看 debug 级截断日志。
            encrypted_text = data.get("encrypt") if isinstance(data, dict) else None
            if isinstance(encrypted_text, str):
                logger.info(f"📨 Webhook received: encrypted=yes, cipher_len={len(encrypted_text)}")
            else:
                logger.info("📨 Webhook received: encrypted=no")
            # 原先是 `str(data)[:500]`，这在**明文模式**（只配 verification_token、
            # 未配 encrypt_key）下是凭据泄漏：data 的前 500 字符里既有用户消息正文，
            # 也有真实的 verification_token —— str() 会把两者一起打出去。
            # summarize_obj 对这两类分别处理：凭据按字段名遮蔽成 <redacted:len=N>
            # （token 只有 32 字符单行，靠长度截断是挡不住的），用户正文压成
            # len/lines/sha1 摘要。防回归见 tests/unit/test_log_no_full_content.py。
            logger.debug("📨 Raw payload(摘要): {}", summarize_obj(data))

            # 强制鉴权门禁：校验不通过的报文一律拒绝，绝不入队。
            # 必须在读取任何事件字段之前完成——包括 url_verification 与
            # card.action.trigger 这两条同步返回的路径，否则伪造报文仍能驱动它们。
            decrypted_data, auth_error = self._authenticate_feishu_payload(data)
            if auth_error:
                logger.error(f"🚫 Webhook 鉴权失败，已拒绝: {auth_error}")
                return jsonify({"error": "unauthorized"}), _AUTH_FAILED_STATUS

            # 解密后（或本就明文）的报文才是信息源，打一条可读摘要
            logger.info(f"📨 {self._summarize_event(decrypted_data)}")

            # URL 验证请求需要立即返回 challenge（不放入队列）
            if decrypted_data.get("type") == "url_verification":
                challenge = decrypted_data.get("challenge", "")
                logger.info(f"✅ URL verification: returning challenge={challenge}")
                return jsonify({"challenge": challenge}), 200

            # 卡片交互事件需要同步处理并返回响应体（不能异步）
            event_type = decrypted_data.get("header", {}).get("event_type", "")
            if event_type == "card.action.trigger":
                logger.info(f"📝 Card action trigger, processing synchronously")
                if self.feishu_adapter:
                    response_body = self.feishu_adapter.process_card_action(decrypted_data) or {}
                    logger.info(f"Card action response: {response_body}")
                    return jsonify(response_body), 200
                else:
                    logger.error("Feishu adapter not set")
                    return jsonify({}), 200

            # 将原始事件数据放入队列，由后台线程异步处理
            if self.event_queue:
                try:
                    self.event_queue.put_nowait({
                        "trace_id": trace_id,
                        "adapter": self.feishu_adapter,
                        # 存储原始数据，不预处理：加密模式下适配器会自行解密。
                        # 入队的报文已经过上面的鉴权门禁，不再是未校验的 payload。
                        "raw_data": data
                    })
                    logger.info(f"✅ Event enqueued, queue size: {self.event_queue.qsize()}/{self.event_queue.maxsize}")
                except queue.Full:
                    logger.error(f"❌ Event queue full (size={self.event_queue.maxsize}), dropping event")
                    # 即使队列满了，也要返回 200，避免飞书重试

            # 立即返回 200，确保在 3 秒内响应
            return jsonify({}), 200

        except Exception as e:
            logger.error(f"Error handling webhook: {e}")
            # 即使出错也返回 200，避免飞书重试
            return jsonify({}), 200

    def _authenticate_feishu_payload(self, data: Any) -> Tuple[Optional[dict], Optional[str]]:
        """
        校验飞书回调报文的真实性，并返回可信的（解密后）报文。

        这是**强制门禁**而不是条件分支——这一点是本函数存在的全部理由。
        原实现写的是 `if "encrypt" in data and ...encrypt_key:`，解密只在报文自带
        encrypt 字段时才发生。于是任何知道 webhook URL 的人 POST 一个不带 encrypt
        字段的明文 JSON，就能跳过全部校验让机器人处理伪造事件：伪造 sender_id、
        chat_id、消息正文都可以。「报文里没有 encrypt 字段」反而成了攻击者的免费
        通道。防回归：判定顺序必须是「先看服务端配了什么」，而不是「先看报文带了什么」。

        校验链（按配置强度从高到低）：
        1. 配了 encrypt_key：**必须**解密成功才放行。报文不带 encrypt 字段 → 拒绝。
        2. 未配 encrypt_key 但配了 verification_token：比对报文里的 token 字段
           （飞书明文模式下 v1.0 在顶层 token，v2.0 在 header.token）。
        3. 两者都没配：放行（部署方的选择），启动时已打 WARNING。

        Args:
            data: request.get_json() 得到的原始报文

        Returns:
            (可信报文, 拒绝原因)；拒绝原因非空时调用方必须拒绝请求，不得入队
        """
        if not isinstance(data, dict):
            return None, "payload 不是 JSON 对象"

        adapter = self.feishu_adapter
        encrypt_key = getattr(adapter, "encrypt_key", "") if adapter else ""
        verification_token = getattr(adapter, "verification_token", "") if adapter else ""

        if encrypt_key:
            encrypted = data.get("encrypt")
            if not isinstance(encrypted, str) or not encrypted:
                # 核心修复点：配了加密就不接受明文。这正是原来的绕过入口。
                return None, "服务端已配置 encrypt_key，但报文未加密（缺少 encrypt 字段）"
            try:
                decrypted = adapter._decrypt(encrypted)
            except Exception as e:
                # 解密失败 = 签名对不上 = 报文不可信，连事件类型都不该读
                return None, f"报文解密失败: {e}"
            if not isinstance(decrypted, dict):
                return None, "解密后的报文不是 JSON 对象"
            # 加密模式下 token 字段也在密文里。解密成功已经证明对方持有 encrypt_key，
            # 这里再比对 token 只是加一道；token 缺失不拒绝（飞书不同版本行为不一致）。
            if verification_token:
                payload_token = self._extract_payload_token(decrypted)
                if payload_token and not hmac.compare_digest(payload_token, verification_token):
                    return None, "解密成功但 verification_token 不匹配"
            return decrypted, None

        if verification_token:
            # 明文模式：verification_token 是唯一的身份凭据。
            # 原实现读了 config 的 verification_token 存成属性，但全仓库从来没有
            # 任何一处比较过它——配了等于只是个假的安全感。这里是第一次真正使用。
            payload_token = self._extract_payload_token(data)
            if not payload_token:
                return None, "明文报文缺少 token 字段，无法校验来源"
            # compare_digest：避免按字节短路比较泄露 token 前缀（时序侧信道）
            if not hmac.compare_digest(payload_token, verification_token):
                return None, "verification_token 不匹配"
            return data, None

        # 两者都没配：裸奔模式，启动时已告警，此处放行以保持向后兼容
        return data, None

    @staticmethod
    def _extract_payload_token(data: dict) -> str:
        """
        取报文里的 verification token，兼容飞书两种报文格式。

        v1.0（type=event_callback）在顶层 token；v2.0 在 header.token。
        两处都取不到时返回空串，由调用方决定如何处理。

        Args:
            data: 报文 dict（明文，或已解密）

        Returns:
            token 字符串；不存在时返回空串
        """
        top = data.get("token")
        if isinstance(top, str) and top:
            return top
        header = data.get("header")
        if isinstance(header, dict):
            nested = header.get("token")
            if isinstance(nested, str) and nested:
                return nested
        return ""

    def warn_if_webhook_unauthenticated(self) -> bool:
        """
        启动时检查 webhook 是否处于无鉴权状态，是则打醒目 WARNING。

        既没有 encrypt_key 也没有 verification_token 时，/webhook/feishu 对公网
        完全开放——任何人都能投递伪造事件。这是部署方的选择（例如只在内网监听），
        但不能默默裸奔，必须在日志开头就能看见。

        三档日志对应 README「Webhook 鉴权（部署前置要求）」里的三种配置：
        加密模式 info / 明文模式 warning（仅兼容既有部署）/ 无鉴权 warning。

        Returns:
            True 表示当前**完全无鉴权**（已打 WARNING）。
            注意明文模式返回 False——它确实有鉴权，只是强度不达部署要求，
            所以也打了 WARNING。要据此判断"是否达到部署规范"不能只看返回值。
        """
        adapter = self.feishu_adapter
        encrypt_key = getattr(adapter, "encrypt_key", "") if adapter else ""
        verification_token = getattr(adapter, "verification_token", "") if adapter else ""

        if encrypt_key:
            logger.info(
                "Webhook 鉴权：已启用事件加密（encrypt_key），明文报文将被拒绝。"
                "请确认飞书后台「事件订阅 → 加密策略」已开启且 Key 一致，"
                "否则所有消息都会被拒（日志会出现「🚫 Webhook 鉴权失败」）"
            )
            return False
        if verification_token:
            # 不打 info 而打 warning：部署规范要求开启加密推送（见 README「Webhook 鉴权」），
            # 明文模式只为兼容既有部署保留——报文在传输层可被读取与重放。
            # 返回值仍是 False：它确实有鉴权，只是强度不达部署要求。
            logger.warning(
                "⚠️ Webhook 运行在明文模式：只配了 verification_token，未配 encrypt_key。"
                "该模式仅为兼容既有部署保留，报文在传输层可被读取与重放。"
                "建议在飞书后台开启加密推送并配置 encrypt_key。"
            )
            return False

        logger.warning(
            "⚠️ Webhook 处于无鉴权状态：未配置 encrypt_key 也未配置 verification_token。"
            "任何知道回调地址的人都能投递伪造事件（可伪造发送者、群聊与消息内容）。"
            "请在 config.yaml 的 adapters[feishu].bot_api 中至少配置一项。"
        )
        return True

    @staticmethod
    def _detect_attachment(message_type: str, content_str: Any) -> str:
        """
        从消息体判断是否带附件（图片/文件），用于日志摘要。

        只做字符串包含判断，不解析 JSON：content 为字符串化 JSON，解析失败
        在日志路径上没有任何收益，还会引入异常风险。

        Args:
            message_type: 飞书消息类型 text / image / file / post
            content_str: 消息 content 字段（字符串化 JSON）

        Returns:
            附件描述（"image" / "file" / "image+file" / "no"）
        """
        kinds = []
        text = content_str if isinstance(content_str, str) else ""
        if message_type == "image" or "image_key" in text:
            kinds.append("image")
        if message_type == "file" or "file_key" in text:
            kinds.append("file")
        return "+".join(kinds) if kinds else "no"

    def _summarize_event(self, event_data: Any) -> str:
        """
        把解密后的飞书报文压成一行可读摘要。

        字段全部 .get 容错：webhook 必须在 3 秒内返回 200，日志摘要绝不能
        因为某个字段缺失抛异常影响主流程。同时兼容 v2.0（header/event）与
        v1.0（type=event_callback）两种报文格式。

        Args:
            event_data: 解密后的报文 dict

        Returns:
            单行摘要字符串
        """
        try:
            if not isinstance(event_data, dict):
                return f"Event summary unavailable: payload type={type(event_data).__name__}"

            # URL 验证是唯一会带顶层 type 的常规报文，单独一行即可
            payload_type = event_data.get("type")
            if payload_type == "url_verification":
                return "Event: url_verification"

            queue_part = ""
            if self.event_queue is not None:
                queue_part = f", queue={self.event_queue.qsize()}/{self.event_queue.maxsize}"

            if payload_type == "event_callback":
                # v1.0 旧版格式：字段都在 event 顶层，命名也不同
                event = event_data.get("event") or {}
                msg_type = event.get("msg_type", "") or "-"
                attach = "image" if event.get("image_key") else "no"
                return (
                    f"Event(v1.0): msg_type={msg_type}, "
                    f"chat_type={event.get('chat_type', '') or '-'}, "
                    f"chat={event.get('open_chat_id', '') or '-'}, "
                    f"sender={event.get('open_id', '') or '-'}, "
                    f"message_id={event.get('open_message_id', '') or '-'}, "
                    f"attach={attach}{queue_part}"
                )

            header = event_data.get("header") or {}
            event = event_data.get("event") or {}
            event_type = header.get("event_type", "") or "-"
            message = event.get("message") or {}
            message_type = message.get("message_type", "") or "-"
            sender_id = (event.get("sender") or {}).get("sender_id") or {}
            attach = self._detect_attachment(message_type, message.get("content"))

            return (
                f"Event: event_type={event_type}, "
                f"chat_type={message.get('chat_type', '') or '-'}, "
                f"msg_type={message_type}, "
                f"chat={message.get('chat_id', '') or '-'}, "
                f"sender={sender_id.get('open_id', '') or '-'}, "
                f"message_id={message.get('message_id', '') or '-'}, "
                f"attach={attach}{queue_part}"
            )
        except Exception as e:
            # 摘要失败绝不能影响 webhook 返回 200
            return f"Event summary failed: {e}"

    def health_check(self):
        """健康检查"""
        status = {
            "status": "ok",
            "queue_size": self.event_queue.qsize() if self.event_queue else 0
        }
        return jsonify(status), 200

    def _decode_base64_payload(self, raw: Any) -> Optional[bytes]:
        """
        解码前端传来的 base64 文件内容（兼容 data URL 前缀）。

        Args:
            raw: base64 字符串，可能带 "data:...;base64," 前缀

        Returns:
            解码后的字节；输入非法或解码失败时返回 None
        """
        if not isinstance(raw, str) or not raw:
            return None
        payload = raw
        if payload.startswith("data:"):
            # data URL 形式：data:text/plain;base64,xxxx
            _, _, payload = payload.partition(",")
        try:
            return base64.b64decode(payload, validate=False)
        except (binascii.Error, ValueError):
            return None

    def _collect_web_log_files(
        self,
        session_id: str,
        files: Any,
    ) -> Tuple[List[Any], Optional[str]]:
        """
        把 Web 端上传的日志文件落地，产出 log_file 类型的 Content 块。

        产出结构与飞书侧 `FeishuBotAdapter._collect_log_files` 完全一致：
        小文本日志带正文，zip 解压后只给路径与文件清单，由 AI 用代码排查工具
        按需读取。落地失败/超限时写 note 告知 AI，不静默丢弃。

        Args:
            session_id: 会话 ID（作为落地子目录名，LogFileManager 内部会清洗）
            files: 请求体中的 files 字段，期望 [{"name","data"}]

        Returns:
            (log_file Content 列表, 错误信息)；错误信息非空时调用方应返回 400
        """
        from ai_assistant.core.models import Content
        from ai_assistant.utils.log_files import sanitize_filename

        if not files:
            return [], None

        if not isinstance(files, list):
            return [], "files 字段格式错误：应为数组"

        manager = self.log_file_manager
        if not manager or not getattr(manager, "enabled", False):
            return [], "服务端未启用日志文件处理，无法接收附件"

        if len(files) > _MAX_WEB_LOG_FILES:
            return [], f"一次最多上传 {_MAX_WEB_LOG_FILES} 个文件，当前 {len(files)} 个"

        max_size_bytes = getattr(manager, "max_size_bytes", 50 * 1024 * 1024)
        contents: List[Any] = []

        # 两阶段处理：先把所有文件校验完，再统一落地。
        # 不能边校验边落地——第 2 个文件非法时整个请求返回 400，但第 1 个已经写进
        # 磁盘且不会回滚，只能等每日定时清理，等于给了一条未授权写盘的路径。
        validated: List[tuple] = []
        for item in files:
            if not isinstance(item, dict):
                return [], "files 元素格式错误：应为 {name, data} 对象"

            raw_name = item.get("name") or "attachment"

            # 先按【原始文件名】判白名单，再清洗落地。顺序不能反（防回归）。
            #
            # 原实现是「先 sanitize 再 is_allowed」，于是清洗的兜底逻辑成了白名单
            # 绕过通道：sanitize_filename 在主体清空且无合法后缀时返回兜底名
            # "attachment.log"，所以 "_"、"..."、"app.log."、""、"/" 这类根本没有
            # 合法扩展名的输入全都被洗成 .log，然后顺利通过白名单写进磁盘。
            # 攻击者只要构造这类名字就能绕过"仅支持 .log/.txt/.out/.err/.zip"。
            #
            # 改成按原始名判定后，这些输入取到空后缀被直接拒收；
            # 兜底名只在"已经通过白名单"的路径上用于落地，不再影响准入判定。
            if not manager.is_allowed(raw_name):
                # 回显清洗后的名字：原始名可能带控制字符/路径分隔符，不直接拼进响应
                shown = sanitize_filename(raw_name, fallback="attachment")
                return [], f"不支持的文件类型：{shown}（仅支持 {manager.describe_allowed()}）"

            # 日志与回显一律用清洗后的名字，不直接拼原始名。
            # split_name_ext 保证清洗不改变扩展名（见其 docstring 的"核心不变式"），
            # 因此此处 safe_name 的后缀必然与上面判定通过的后缀一致，
            # 不会出现"校验通过但落地名字的扩展名变了"。
            safe_name = sanitize_filename(raw_name, fallback="attachment.log")

            data = self._decode_base64_payload(item.get("data"))
            if data is None:
                return [], f"文件内容 base64 解码失败：{safe_name}"
            if not data:
                return [], f"文件内容为空：{safe_name}"

            # 后端独立判定大小，不依赖前端校验
            if len(data) > max_size_bytes:
                return [], (
                    f"文件超过大小上限：{safe_name}（{len(data) / 1024 / 1024:.1f}MB，"
                    f"上限 {max_size_bytes / 1024 / 1024:.0f}MB）"
                )

            validated.append((safe_name, data))

        for safe_name, data in validated:
            logger.info(f"Web 上传日志文件: name={safe_name}, size={len(data) / 1024:.1f}KB")

            path = manager.save_bytes(session_id, safe_name, data)
            if not path:
                # 落地失败：告知 AI 这一情况，不静默丢弃。
                # 超限已在上面的校验阶段返回 400（前端 toast 可见），走到这里只可能是写盘失败
                contents.append(Content(type="log_file", data={
                    "name": safe_name,
                    "path": "",
                    "text": "",
                    "note": "文件保存失败，未能读取内容",
                }))
                continue

            if path.lower().endswith(".zip"):
                out_dir, extracted = manager.extract_zip(path)
                listing = "\n".join(f"- {p}" for p in extracted[:50])
                contents.append(Content(type="log_file", data={
                    "name": safe_name,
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
                    "name": safe_name,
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
                    "name": safe_name,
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
                    "name": safe_name,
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
                    "name": safe_name,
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
                    "name": safe_name,
                    "path": path,
                    "text": manager.read_text_head(path),
                    "note": "",
                }))

        return contents, None

    def _prepare_web_chat_request(self, data: dict) -> Tuple[Optional[tuple], Optional[tuple]]:
        """
        Web 聊天请求公共预处理：登录检查、参数校验、日志文件落地、构建用户消息。

        返回 ((user, session_id, user_message, context_messages), None) 或 (None, (error_response, status))。

        Returns:
            成功: ((user, session_id, user_message, context_messages), None)
            失败: (None, (json_response, status_code))
        """
        from ai_assistant.core.models import Message, Content
        from datetime import datetime

        # 检查登录状态
        user, error_resp = self._check_login()
        if error_resp:
            return None, error_resp

        if not data:
            return None, (jsonify({"error": "Empty request"}), 400)

        user_text = data.get("message", "")
        session_id = data.get("session_id", "web-default")
        image_data = data.get("image")  # {"data": base64, "media_type": "image/png"}
        files = data.get("files")  # [{"name": "app.log", "data": base64}]

        # session_id 会作为日志文件落地的子目录名，限制格式避免在落地目录下
        # 被任意构造的字符串刷出大量子目录（路径穿越本身已由 sanitize_filename 挡住）
        if not isinstance(session_id, str) or not _SESSION_ID_RE.match(session_id):
            return None, (jsonify({"error": "Invalid session_id"}), 400)

        if not user_text and not image_data and not files:
            return None, (jsonify({"error": "Missing message, image or files"}), 400)

        if not self.ai_provider or not self.context_manager:
            return None, (jsonify({"error": "AI components not initialized"}), 500)

        # 日志文件落地（校验失败直接 400，给出可读原因，不抛 500）
        log_contents, file_error = self._collect_web_log_files(session_id, files)
        if file_error:
            logger.warning(f"Web 上传文件校验失败: session={session_id}, reason={file_error}")
            return None, (jsonify({"error": file_error}), 400)

        # 文件消息常无文字，补一句默认提问，避免 AI 收到空 query
        if not user_text and log_contents:
            user_text = _DEFAULT_LOG_FILE_QUESTION

        # 构建用户消息内容（顺序与飞书侧一致：image → log_file → text）
        contents = []
        if image_data:
            contents.append(Content(type="image", data=image_data))
        contents.extend(log_contents)
        if user_text:
            contents.append(Content(type="text", data=user_text))

        user_message = Message(
            role="user",
            content=contents,
            timestamp=datetime.now()
        )

        # Web 同 session 重发：上一轮失败未写 assistant 时，上下文末尾会残留一条
        # 未回复的 user 消息。此时直接追加会形成相邻 user（provider 要求角色交替）。
        # 若末尾已是 user，则与本轮消息合并为一条替换末尾（相同文本只留一份、
        # 不同文本都保留、附件取并集），随后读取上下文送 AI。
        existing_context = self.context_manager.get_context(session_id)
        if existing_context and existing_context[-1].role == "user":
            last_msg = existing_context[-1]
            merged = _merge_unreplied_user_message(last_msg, user_message)
            if self.context_manager.replace_last_message(
                session_id, merged, expected_last=last_msg
            ):
                user_message = merged
            else:
                # 并发下末条已变化（如上一轮刚补写了 assistant），退化为正常追加，
                # 此时上下文已是 [..., assistant]，追加当前 user 仍保持交替
                self.context_manager.add_message(session_id, user_message)
        else:
            # 正常追加；Session.add_message 内有兜底去重（末条同文本 user 跳过）
            self.context_manager.add_message(session_id, user_message)

        # 获取上下文消息
        context_messages = self.context_manager.get_context(session_id)

        return (user, session_id, user_message, context_messages), None

    def handle_chat(self):
        """
        处理 Web 聊天请求（需要登录）——同步版本

        请求格式：
        {
            "message": "用户消息",
            "session_id": "会话ID（可选）",
            "image": {              // 可选
                "data": "base64...",
                "media_type": "image/png"
            },
            "files": [              // 可选，日志文件附件（最多 5 个）
                {"name": "app.log", "data": "base64..."}
            ]
        }

        files 仅接受白名单扩展名（日志文本与常见压缩包），单文件大小上限由 LogFileManager
        配置决定（默认 50MB）。带日志文件的提问会自动进入代码排查（Agentic）模式。

        响应格式：
        {
            "reply": "AI 回复",
            "session_id": "会话ID",
            "record_id": "对话历史记录主键（用于关联反馈）"
        }
        """
        from ai_assistant.core.models import Message, Content
        from datetime import datetime

        try:
            data = request.get_json()
            result, error = self._prepare_web_chat_request(data)
            if error:
                return error

            user, session_id, user_message, context_messages = result

            # 调用 AI 生成回复（返回回复文本 + chat_history 记录主键）
            # web 端：user 是登录用户的 dict，包含 user_id、username 等字段
            user_id = user.get("user_id", "") if user else ""
            user_name = user.get("username", "") if user else ""
            reply, record_id, metadata = self.ai_provider.call(
                context_messages,
                session_id=session_id,
                source="web",
                user_id=user_id,
                user_name=user_name,
            )

            # 将 AI 回复添加到上下文
            # metadata 必须带上：_inherited_chain_mode() 靠 assistant 消息的
            # metadata.mode 判断本轮该不该继承上一轮的模式（排查/运维）。
            # 漏了这个字段，Web 端的模式继承会永久失效——用户上传日志进了排查模式后，
            # 下一句追问又退回普通 RAG（飞书侧 main.py:686 一直是带的，此处曾遗漏）。
            ai_message = Message(
                role="assistant",
                content=[Content(type="text", data=reply)],
                timestamp=datetime.now(),
                metadata=metadata
            )
            self.context_manager.add_message(session_id, ai_message)

            return jsonify({
                "reply": reply,
                "session_id": session_id,
                "record_id": record_id
            }), 200

        except Exception as e:
            logger.error(f"Error handling chat request: {e}")
            return jsonify({"error": str(e)}), 500

    def handle_feishu_card(self):
        """
        处理飞书卡片交互事件（按钮点击）

        处理 card.action.trigger 事件，提取反馈信息并调用 feishu_bot 的处理方法
        """
        try:
            data = request.get_json()
            if not data:
                logger.warning("Empty card action data received")
                return jsonify({}), 200

            # 同样不 dump 密文正文（上千字符不可读），只记录是否加密与长度
            card_cipher = data.get("encrypt") if isinstance(data, dict) else None
            if isinstance(card_cipher, str):
                logger.info(f"📨 Card action received: encrypted=yes, cipher_len={len(card_cipher)}")
            else:
                logger.info("📨 Card action received: encrypted=no")
            # 同 /webhook/feishu：明文模式下 str(data)[:500] 会把 verification_token
            # 原值和用户内容一起打进日志。两个端点必须用同一套摘要，只改一处
            # 会把凭据泄漏留在这里（鉴权绕过当初就是这么漏的，见上面 eddce98 的注释）。
            logger.debug("📨 Card raw payload(摘要): {}", summarize_obj(data))

            # 同一道强制鉴权门禁。这个端点原本也是「带 encrypt 才解密」的条件分支，
            # 伪造的明文卡片事件能直接驱动 process_card_action（伪造点赞/点踩、
            # 以任意 open_id 提交反馈）。防回归：两个端点的鉴权必须共用同一个函数，
            # 只修 /webhook/feishu 会把绕过口留在这里。
            data, auth_error = self._authenticate_feishu_payload(data)
            if auth_error:
                logger.error(f"🚫 Card action 鉴权失败，已拒绝: {auth_error}")
                return jsonify({"error": "unauthorized"}), _AUTH_FAILED_STATUS

            # 验证事件类型
            event_type = data.get("header", {}).get("event_type", "")
            if event_type != "card.action.trigger":
                logger.warning(f"Unexpected event type: {event_type}")
                return jsonify({}), 200

            # 调用 feishu_bot 处理卡片交互，拿到响应体（toast 或表单卡片）
            if self.feishu_adapter:
                response_body = self.feishu_adapter.process_card_action(data) or {}
            else:
                logger.error("Feishu adapter not set")
                response_body = {}

            # 返回响应体给飞书（toast 提示 / 表单卡片 / 空 dict）
            return jsonify(response_body), 200

        except Exception as e:
            logger.error(f"Error handling card action: {e}", exc_info=True)
            return jsonify({}), 200

    def handle_chat_stream(self):
        """
        处理 Web 聊天请求（流式推送进度）

        返回 text/event-stream（Server-Sent Events）：
        - progress 事件: {"step": N, "tool": "工具名"}
        - done 事件: {"reply": "...", "session_id": "...", "record_id": "..."}
        - error 事件: {"error": "错误信息"}

        请求格式与 handle_chat 完全一致。

        注意：
        - provider 是单例、会被并发调用，回调不能挂到 self 上（与 log_tools 同理）。
        - 回调必须在工作线程里 set/reset，不能在主线程设（线程池不继承 ContextVar）。
        - 用户中途断开时，工作线程照常跑完并写 assistant 消息（metadata 必带，原因见
          handle_chat 的注释）。
        """
        from ai_assistant.core.models import Message, Content
        from datetime import datetime
        from ai_assistant.core.progress_context import set_progress_callback, reset_progress_callback
        from ai_assistant.core.trace_context import set_trace_id, generate_trace_id
        import queue
        import threading
        import time as time_mod
        import json

        try:
            data = request.get_json()
            result, error = self._prepare_web_chat_request(data)
            if error:
                return error

            user, session_id, user_message, context_messages = result
            user_id = user.get("user_id", "") if user else ""
            user_name = user.get("username", "") if user else ""

            # 进度事件队列（按请求隔离，不能挂到 self 上）
            progress_queue: "queue.Queue[dict]" = queue.Queue()
            call_done = threading.Event()
            call_result = {}  # {"reply": ..., "record_id": ..., "metadata": ..., "error": ...}

            # ⚠️ 必须在主线程读取 trace_id：子线程不继承 ContextVar，在 _worker 内读取永远是 "-"
            from ai_assistant.core.trace_context import get_trace_id
            parent_trace = get_trace_id()

            def _worker():
                """
                工作线程：设置回调、调用 AI、写回上下文。

                回调必须在本线程里 set/reset（ContextVar 按线程隔离），设在主线程无效。
                call 结束后 finally 里 reset，防止线程池复用线程时串到下一个请求。
                异常不外抛，只写进 call_result 让生成器推 error 事件。
                """
                # 继承主线程的 trace_id（parent_trace 由闭包从主线程带入）
                if parent_trace and parent_trace != "-":
                    set_trace_id(parent_trace)
                # 线程是复用的：清掉上一个请求残留的 LLM call_id
                from ai_assistant.core.trace_context import set_call_id
                set_call_id(None)

                progress_token = None
                try:
                    # 进度回调：只往本请求的队列里写
                    step_counter = {"n": 0}

                    def _callback(stage: str, detail: str) -> None:
                        step_counter["n"] += 1
                        progress_queue.put({"type": "progress", "step": step_counter["n"], "tool": detail, "stage": stage})

                    progress_token = set_progress_callback(_callback)

                    # 调用 AI
                    reply, record_id, metadata = self.ai_provider.call(
                        context_messages,
                        session_id=session_id,
                        source="web",
                        user_id=user_id,
                        user_name=user_name,
                    )

                    # 将 AI 回复添加到上下文（metadata 必带，原因见 handle_chat 注释）
                    ai_message = Message(
                        role="assistant",
                        content=[Content(type="text", data=reply)],
                        timestamp=datetime.now(),
                        metadata=metadata
                    )
                    self.context_manager.add_message(session_id, ai_message)

                    call_result["reply"] = reply
                    call_result["record_id"] = record_id
                    call_result["metadata"] = metadata

                except Exception as exc:
                    logger.error(f"Web stream call 失败: {exc}", exc_info=True)
                    call_result["error"] = str(exc)
                finally:
                    if progress_token is not None:
                        reset_progress_callback(progress_token)
                    call_done.set()

            # 启动工作线程
            worker_thread = threading.Thread(target=_worker, daemon=True)
            worker_thread.start()

            def _generate():
                """
                生成器：从队列取进度事件推送，call 结束时推 done/error 事件。

                waitress 默认 send_bytes=1（write_soon 一次数据就尝试 flush），不会攒批，
                但响应头必须加 X-Accel-Buffering: no 防止 nginx 等网关缓存。
                没有事件时每约 15 秒发一次心跳注释（防止连接超时）。
                """
                try:
                    last_heartbeat = time_mod.time()
                    heartbeat_interval = 15.0

                    while not call_done.is_set():
                        try:
                            evt = progress_queue.get(timeout=1.0)
                            yield f"event: {evt['type']}\ndata: {json.dumps(evt, ensure_ascii=False)}\n\n".encode('utf-8')
                            last_heartbeat = time_mod.time()
                        except queue.Empty:
                            now = time_mod.time()
                            if now - last_heartbeat >= heartbeat_interval:
                                yield b": heartbeat\n\n"
                                last_heartbeat = now

                    # 工作线程结束，推最终事件
                    # 先清空队列里未推送的进度
                    while not progress_queue.empty():
                        try:
                            evt = progress_queue.get_nowait()
                            yield f"event: {evt['type']}\ndata: {json.dumps(evt, ensure_ascii=False)}\n\n".encode('utf-8')
                        except queue.Empty:
                            break

                    if "error" in call_result:
                        from ai_assistant.core.ai_provider import DocIndexingInProgressError
                        exc_msg = call_result["error"]
                        # DocIndexingInProgressError 转成友好提示
                        if "DocIndexingInProgressError" in exc_msg or "文档索引正在更新" in exc_msg:
                            evt = {"type": "error", "error": "📚 文档索引正在更新中，请稍后（约1-2分钟）再试，或者您可以先问我通用技术问题。"}
                        else:
                            evt = {"type": "error", "error": exc_msg}
                        yield f"event: {evt['type']}\ndata: {json.dumps(evt, ensure_ascii=False)}\n\n".encode('utf-8')
                    else:
                        evt = {
                            "type": "done",
                            "reply": call_result.get("reply", ""),
                            "session_id": session_id,
                            "record_id": call_result.get("record_id")
                        }
                        yield f"event: {evt['type']}\ndata: {json.dumps(evt, ensure_ascii=False)}\n\n".encode('utf-8')

                except GeneratorExit:
                    # 客户端断开连接：工作线程照常跑完（已经在后台），这里只记日志
                    logger.info(f"Web stream 客户端断开: session={session_id}")
                except Exception as e:
                    logger.error(f"Web stream 生成器异常: {e}", exc_info=True)

            # 返回流式响应
            # Cache-Control: no-cache 防止浏览器缓存流
            # X-Accel-Buffering: no 防止 nginx 等网关缓存（nginx 默认会攒到 proxy_buffer_size 再推）
            response = Response(_generate(), content_type='text/event-stream; charset=utf-8')
            response.headers['Cache-Control'] = 'no-cache'
            response.headers['X-Accel-Buffering'] = 'no'
            return response

        except Exception as e:
            logger.error(f"Error handling chat stream request: {e}")
            return jsonify({"error": str(e)}), 500
        """
        处理飞书卡片交互事件（按钮点击）

        处理 card.action.trigger 事件，提取反馈信息并调用 feishu_bot 的处理方法
        """
        try:
            data = request.get_json()
            if not data:
                logger.warning("Empty card action data received")
                return jsonify({}), 200

            # 同样不 dump 密文正文（上千字符不可读），只记录是否加密与长度
            card_cipher = data.get("encrypt") if isinstance(data, dict) else None
            if isinstance(card_cipher, str):
                logger.info(f"📨 Card action received: encrypted=yes, cipher_len={len(card_cipher)}")
            else:
                logger.info("📨 Card action received: encrypted=no")
            # 同 /webhook/feishu：明文模式下 str(data)[:500] 会把 verification_token
            # 原值和用户内容一起打进日志。两个端点必须用同一套摘要，只改一处
            # 会把凭据泄漏留在这里（鉴权绕过当初就是这么漏的，见上面 eddce98 的注释）。
            logger.debug("📨 Card raw payload(摘要): {}", summarize_obj(data))

            # 同一道强制鉴权门禁。这个端点原本也是「带 encrypt 才解密」的条件分支，
            # 伪造的明文卡片事件能直接驱动 process_card_action（伪造点赞/点踩、
            # 以任意 open_id 提交反馈）。防回归：两个端点的鉴权必须共用同一个函数，
            # 只修 /webhook/feishu 会把绕过口留在这里。
            data, auth_error = self._authenticate_feishu_payload(data)
            if auth_error:
                logger.error(f"🚫 Card action 鉴权失败，已拒绝: {auth_error}")
                return jsonify({"error": "unauthorized"}), _AUTH_FAILED_STATUS

            # 验证事件类型
            event_type = data.get("header", {}).get("event_type", "")
            if event_type != "card.action.trigger":
                logger.warning(f"Unexpected event type: {event_type}")
                return jsonify({}), 200

            # 调用 feishu_bot 处理卡片交互，拿到响应体（toast 或表单卡片）
            if self.feishu_adapter:
                response_body = self.feishu_adapter.process_card_action(data) or {}
            else:
                logger.error("Feishu adapter not set")
                response_body = {}

            # 返回响应体给飞书（toast 提示 / 表单卡片 / 空 dict）
            return jsonify(response_body), 200

        except Exception as e:
            logger.error(f"Error handling card action: {e}", exc_info=True)
            return jsonify({}), 200

    def handle_feedback(self):
        """
        处理 Web 端反馈提交（需要登录）

        请求格式：
        {
            "session_id": "xxx",
            "record_id": "chat_history 记录主键",
            "feedback_type": "like|dislike",
            "feedback_text": "用户反馈文字（可选）"
        }

        响应格式：
        {
            "success": true,
            "feedback_id": "uuid"
        }
        """
        try:
            # 检查登录状态
            user, error_resp = self._check_login()
            if error_resp:
                return error_resp

            data = request.get_json()
            if not data:
                return jsonify({"error": "Empty request"}), 400

            # 提取必填字段
            session_id = data.get("session_id")
            record_id = data.get("record_id")
            feedback_type = data.get("feedback_type")

            # 验证必填字段
            required_fields = {
                "session_id": session_id,
                "record_id": record_id,
                "feedback_type": feedback_type,
            }

            for field_name, field_value in required_fields.items():
                if not field_value:
                    return jsonify({"error": f"Missing required field: {field_name}"}), 400

            # 验证 feedback_type 枚举值
            if feedback_type not in ["like", "dislike"]:
                return jsonify({"error": f"Invalid feedback_type: {feedback_type}, must be 'like' or 'dislike'"}), 400

            # 提取可选字段
            feedback_text = data.get("feedback_text")

            # 调用 FeedbackManager 保存反馈
            feedback_id = self.feedback_manager.save_feedback(
                record_id=record_id,
                session_id=session_id,
                source="web",
                feedback_type=feedback_type,
                feedback_text=feedback_text if feedback_text else None
            )

            logger.info(f"Web 反馈提交: session={session_id}, type={feedback_type}, feedback_id={feedback_id}")

            return jsonify({
                "success": True,
                "feedback_id": feedback_id
            }), 200

        except ValueError as e:
            # FeedbackManager 参数验证失败
            logger.warning(f"反馈参数验证失败: {e}")
            return jsonify({"error": str(e)}), 400
        except Exception as e:
            # 其他异常
            logger.error(f"处理反馈请求失败: {e}", exc_info=True)
            return jsonify({"error": "Internal server error"}), 500

    def run(self, debug: bool = False):
        """启动服务器（开发模式，使用 Flask 内置服务器）"""
        logger.info(f"Starting webhook server on {self.host}:{self.port} (development mode)")
        self.app.run(host=self.host, port=self.port, debug=debug)

    def run_production(self):
        """启动服务器（生产模式，使用 waitress）"""
        try:
            from waitress import serve
            logger.info(f"Starting webhook server on {self.host}:{self.port} (production mode with waitress)")
            # waitress 是阻塞调用，会一直运行直到被停止
            serve(self.app, host=self.host, port=self.port, threads=4)
        except ImportError:
            logger.warning("waitress not installed, falling back to Flask development server")
            logger.warning("Install waitress with: pip install waitress")
            self.run(debug=False)
        except Exception as e:
            logger.error(f"Error starting production server: {e}", exc_info=True)

    def shutdown(self):
        """停止服务器"""
        # waitress 没有提供优雅停止的 API，只能通过线程退出来停止
        # 这里主要是为了日志记录
        logger.info("Webhook server shutdown requested")
