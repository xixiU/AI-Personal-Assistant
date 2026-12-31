from dataclasses import dataclass, field
from typing import Optional, List, Dict, Any
import yaml
from pathlib import Path


def _strip_config_str(value: Any) -> Any:
    """去除 YAML 字符串值首尾空白。

    现场踩坑：base_url 写成 " https://api.deepseek.com/anthropic"（前导空格），
    httpx 解析成无 scheme 的相对 URL，发请求时 1ms 本地抛 UnsupportedProtocol，
    被 SDK 包装成 APIConnectionError，但 curl 手输干净 URL 完全正常。
    """
    return value.strip() if isinstance(value, str) else value


def _parse_aliases(value: Any) -> List[str]:
    """aliases 容错解析：缺省/None → []；字符串 → 单元素；列表 → 去空白去空项"""
    if not value:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    return [str(v).strip() for v in value if str(v).strip()]


@dataclass
class RepositoryConfig:
    """单个仓库配置"""
    name: str                         # 仓库标识名（如 "backend", "frontend"）
    repo_path: str                    # 仓库本地路径
    default_ref: str = "origin/main"  # 默认分支/tag
    description: str = ""             # 仓库描述（注入给 AI 辨别用途）
    auth_mode: str = "none"           # 认证模式: none / https / ssh
    auth_username: str = ""           # HTTPS 模式的用户名
    auth_password: str = ""           # HTTPS 模式的密码/token
    auth_ssh_key: str = ""            # SSH 模式指定私钥路径（可选）
    aliases: List[str] = field(default_factory=list)  # 可选：用户口语里对该仓库的称呼（如 "3.5.5客户端"），与描述里"也叫/常说"派生的别名取并集


@dataclass
class Config:
    """配置管理类"""
    # 触发规则
    # 仅微信 UI 自动化模式有效（wechat_adapter.py 按此关键词匹配聊天窗口文本）；
    # 飞书 bot 模式忽略此项，收到的消息一律触发，见 feishu_bot.py:820
    trigger_keyword: str = "【ai】"
    trigger_ignore_mention_all: bool = True  # 忽略 @所有人 的消息（默认不回复）

    # 上下文策略
    context_mode: str = "short"
    context_max_messages: int = 10
    context_session_timeout: int = 3600
    # 纯图片消息等待后续文字描述的合并窗口（秒），0 表示关闭等待
    context_lone_image_wait: float = 8.0
    # 飞书 bot 模式：收集当前消息前 N 条历史消息（支持"先发图、后发文字"场景）
    # 0 表示只处理当前消息（旧行为），>=1 表示向前回溯 N 条
    context_feishu_lookback_count: int = 5

    # 日志文件附件（用户上传 .txt/.log 或 zip 日志包，自动进入代码排查模式）
    log_files_enabled: bool = True
    log_files_dir: str = "./data/log_files"       # 下载落地目录（按会话分子目录）
    log_files_max_size_mb: int = 50               # 单文件大小上限（MB），超限跳过
    log_files_inline_chars: int = 20000           # 直接注入 AI 的文本字符数上限，超出只给路径
    log_files_cleanup_hour: int = 23              # 每日清理时刻（0-23，本地时间）
    log_files_retention_hours: int = 24           # 保留时长（小时），早于此的文件被清理
    log_files_allowed_ext: List[str] = None       # 旧键，兼容保留：与 extra_ext 一样追加到内置默认
    log_files_extra_ext: List[str] = None         # 在内置默认白名单基础上追加的扩展名

    # AI配置
    ai_primary_provider: str = "openai"
    ai_primary_base_url: str = "http://localhost:8000"
    ai_primary_api_key: str = ""
    ai_primary_model: str = "gpt-4-vision-preview"
    # 配置文件里是否显式写了 ai.primary（用于账号池条目缺省时决定是否继承，避免把
    # dataclass 默认值 openai/localhost/gpt-4-vision-preview 误当作现场配置）
    ai_primary_configured: bool = False
    # 与 config.example.yaml / README 保持一致；现场 config.yaml 未写 ai.timeout 时以此为实际生效值
    ai_timeout: int = 90
    # 主回答 APITimeoutError 时主模型的重试次数；重试仍超时才回退二级模型。
    # 只作用于超时，连接错误/5xx 维持原策略（重试 1 次或回退）。
    ai_timeout_retries: int = 2
    # 二级模型配置（可选，用于简单判定和文档查找）
    ai_secondary_provider: str = ""
    ai_secondary_base_url: str = ""
    ai_secondary_api_key: str = ""
    ai_secondary_model: str = ""
    ai_secondary_timeout: int = 0  # 0 表示继承主模型 timeout
    # 子调用（关键词提取/文档过滤/质量评估/安全判定等）单次超时（秒）。
    # config.yaml 被 gitignore，现场旧配置不配此键时也必须靠这个默认值生效。
    ai_secondary_subcall_timeout: int = 20
    # 账号池配置（可选）。配置了 ai.account_pool.primary/fallback 时启用 PooledProvider，
    # 实现多账号加权轮询、429 冷却、欠费禁用、失败切换、主池挂掉自动降级备池；
    # 未配置时走原有单账号 Provider 路径（完全向后兼容）。
    ai_account_pool: Optional[Dict[str, Any]] = None
    # 子调用账号池配置（可选）。配置了 ai.secondary_account_pool.primary/fallback 时，
    # 子调用（关键词提取/文档过滤/安全判定/近期历史关联）使用独立的账号池，
    # 实现与主回答解耦的健康度追踪、失败切换、自动降级；
    # 未配置时子调用从主账号池选择账号（向后兼容）。
    ai_secondary_account_pool: Optional[Dict[str, Any]] = None

    # 飞书文档配置
    feishu_docs_enabled: bool = False
    feishu_docs_mcp_url: str = "http://localhost:50070/sse"
    feishu_docs_doc_base_url: str = ""  # 飞书文档域名（如 https://xxx.feishu.cn）
    feishu_docs_cache_dir: str = "./data/feishu_docs"
    feishu_docs_cache_ttl: int = 86400  # 缓存有效期（秒），默认1天
    # 关键词提取结果短时缓存（秒），<=0 关闭；现场旧配置不配此键时靠默认值生效
    feishu_docs_keyword_cache_ttl: int = 1800
    # AI文档标题过滤结果缓存（秒），<=0 关闭；默认与关键词缓存同TTL
    feishu_docs_doc_filter_cache_ttl: int = 1800
    # AI文档标题过滤结果缓存最大条目数（超出按LRU淘汰）
    feishu_docs_doc_filter_cache_max_entries: int = 512
    # 本地关键词直查与索引检索/AI标题过滤并行执行开关
    feishu_docs_parallel_search: bool = True
    # 文档检索并行任务线程池大小（<=0 或非法时回落默认值 8）
    feishu_docs_search_parallel_max_workers: int = 8
    feishu_docs_sources: List[str] = None  # 知识库/云空间 token 列表

    # 统一告警通道（文档同步失败、提示词攻击拦截等都走这里）
    # 兼容旧配置 feishu_docs.alert_webhook，加载时会归并到此字段
    alert_webhook: Optional[str] = None  # 飞书告警 Webhook（可选）

    # AI 调用失败告警开关（额度不足、Key 失效、限流、超时等，走 alert.webhook）
    alert_ai_error_enabled: bool = True

    # 安全防护配置
    security_prompt_guard_enabled: bool = True  # 输入侧提示词攻击防护开关（AI 自主判断）

    # 本地离线文档配置
    local_docs: List[Dict[str, str]] = None  # [{path, description}]

    # 回复执行
    reply_mode: str = "clipboard"
    reply_notification: bool = True

    # 系统配置
    system_poll_interval: float = 5.0
    system_webhook_port: int = 8080  # Webhook 服务器端口
    system_disable_proxy: bool = True  # 禁用系统代理（避免代理干扰内网访问）
    system_event_queue_size: int = 100  # 事件队列最大长度
    system_max_concurrent_workers: int = 5  # 最大并发处理数
    system_prep_max_workers: int = 16  # 主流程前置并行任务池大小（<=0 或非法时回落默认值）
    system_prep_parallel: bool = True  # 主流程前置任务（历史重建/用户信息/进度卡片）并行开关
    # 自有前端 Web（首页 / Web 聊天 / Web 反馈接口）开关。
    # 默认关闭：当前前端无鉴权，任何人都能访问，公网/共享环境下有风险。
    # 关闭时仍保留飞书 webhook（/webhook/feishu、/webhook/feishu/card）与 /health。
    system_web_frontend_enabled: bool = False

    # 对话历史
    chat_history_enabled: bool = True  # 默认开启
    chat_history_dir: str = "./data/chat_history"

    # 向量数据库配置
    vector_db_use_gpu: bool = False  # 是否使用 GPU 加速 Embedding 生成
    vector_db_gpu_id: Any = 0  # GPU 配置：单卡用 int (0/1)，多卡用 list ([0,1]) 或 str ("0,1")
    vector_db_batch_size: int = 32  # Embedding 批处理大小（GPU: 128-256, CPU: 16-32）

    # 日志
    logging_level: str = "INFO"
    logging_file: str = "logs/ai-assistant.log"

    # 代码排查配置
    troubleshoot_enabled: bool = False  # 是否启用代码排查功能
    troubleshoot_repo_path: str = "./data/business_repo"  # 业务系统代码仓库路径
    troubleshoot_default_ref: str = "origin/main"  # 默认分支/tag
    troubleshoot_timeout_mode: str = "time"  # 超时模式: time(总时间限制) / rounds(轮次限制)
    troubleshoot_max_time: int = 300  # 总时间限制（秒），默认 5 分钟
    troubleshoot_max_rounds: int = 6  # Agentic 最大工具调用轮数（timeout_mode=rounds 时生效）
    troubleshoot_tool_timeout: int = 30  # 单个工具超时时间（秒）
    troubleshoot_branch_hint: str = ""  # 版本号→分支映射提示（注入给 AI）
    troubleshoot_repositories: List['RepositoryConfig'] = None  # 多仓库配置列表

    # 运维操作配置
    operations: Optional[Dict[str, Any]] = None  # 运维功能配置（machines/applications/authorization）

    # IM 适配器配置
    adapters: List[Dict[str, Any]] = None

    # 数据库配置
    database: Dict[str, Any] = None  # 数据库配置（type, path, echo 等）

    # 管理员配置
    admin: Dict[str, Any] = None  # 管理员配置（username, password, name 等）

    # JWT 配置
    jwt: Dict[str, Any] = None  # JWT 配置（secret, expires_in 等）

    # 前端 URL
    frontend_url: str = ""  # 前端访问地址（用于生成链接）

    # 系统管理路径
    system_admin_path: str = "/admin"  # 管理员入口路径

    # 工单配置（统一配置，支持简单模式和插件模式）
    ticket_plugin: Optional[Dict[str, Any]] = None  # 工单配置（enabled, mode, simple, custom 等）

    # 近期历史关联配置（从 context 段读取）
    context_recent_history: Optional[Dict[str, Any]] = None  # 近期历史关联配置（enabled, time_window_minutes, max_candidates, max_inject_chars 等）

    # 历史相似问答检索配置（从 context 段读取）
    context_historical_qa: Optional[Dict[str, Any]] = None  # 历史相似问答检索配置（enabled, top_k, similarity_threshold, persist_dir 等）

    def __post_init__(self):
        """初始化后处理"""
        if self.adapters is None:
            self.adapters = [{
                "name": "feishu",
                "enabled": True,
                "priority": 1,
                "mode": "ui_automation"
            }]

    def get_ticket_button_config(self) -> Dict[str, Any]:
        """获取工单按钮配置字典

        统一配置结构:
            ticket_plugin:
              enabled: true
              mode: "simple"        # simple（URL 跳转）或 custom（插件）
              simple:
                text: "📋 提交工单"
                url: "https://example.com/ticket"
              custom:
                plugin_type: "feishu_bitable"
                config: {...}

        - simple 模式：返回按钮文案和 URL，用于渲染跳转按钮
        - custom 模式：由工单插件接管（通过"转工单"按钮 + record_id 触发），
          不返回 URL 按钮
        """
        default = {"enabled": False, "text": "📋 提交工单", "url": ""}
        tp = self.ticket_plugin
        if not isinstance(tp, dict) or not tp.get("enabled", False):
            return default

        # 无 mode 默认为 custom（向后兼容旧插件配置）
        if tp.get("mode", "custom") != "simple":
            return default

        simple = tp.get("simple") or {}
        text = _strip_config_str(simple.get("text", "📋 提交工单")) or "📋 提交工单"
        url = _strip_config_str(simple.get("url", "")) or ""
        return {
            "enabled": True,
            "text": text,
            "url": url,
        }

    @classmethod
    def load(cls, config_path: str) -> "Config":
        """从YAML文件加载配置"""
        path = Path(config_path)
        if not path.exists():
            raise FileNotFoundError(f"Config file not found: {config_path}")

        # 优先 UTF-8，失败则尝试 GBK（兼容 Windows 记事本等以 GBK 保存的配置）
        data = None
        for encoding in ("utf-8", "utf-8-sig", "gbk"):
            try:
                with open(path, 'r', encoding=encoding) as f:
                    data = yaml.safe_load(f)
                if encoding != "utf-8":
                    import warnings
                    warnings.warn(
                        f"配置文件 {config_path} 使用 {encoding} 编码，建议转为 UTF-8"
                    )
                break
            except UnicodeDecodeError:
                continue

        if data is None:
            raise ValueError(
                f"无法解码配置文件 {config_path}，请确认文件编码为 UTF-8 或 GBK"
            )

        config = cls()

        # 解析触发规则
        if "trigger" in data:
            # 曾有 check_mention / check_private 两项，已删：读取了但全仓库零消费点，
            # 用户改了毫无效果。check_mention 的语义由飞书权限
            # im:message.group_at_msg:readonly 在协议层决定（群里只有被 @ 才推事件，
            # 代码无从选择），check_private 的语义被「收到即触发」取代，
            # 两者都不是「待实现」而是「永远不需要实现」。
            # 旧配置文件里残留这两个键不会报错——未列出的键在这里被静默忽略。
            config.trigger_keyword = data["trigger"].get("keyword", config.trigger_keyword)
            config.trigger_ignore_mention_all = data["trigger"].get("ignore_mention_all", config.trigger_ignore_mention_all)

        # 解析上下文策略
        if "context" in data:
            config.context_mode = data["context"].get("mode", config.context_mode)
            config.context_max_messages = data["context"].get("max_messages", config.context_max_messages)
            config.context_session_timeout = data["context"].get("session_timeout", config.context_session_timeout)
            config.context_lone_image_wait = float(
                data["context"].get("lone_image_wait", config.context_lone_image_wait)
            )
            config.context_feishu_lookback_count = data["context"].get(
                "feishu_lookback_count", config.context_feishu_lookback_count
            )
            # 解析近期历史关联配置
            if "recent_history" in data["context"]:
                config.context_recent_history = data["context"]["recent_history"]
            # 解析历史相似问答检索配置
            if "historical_qa" in data["context"]:
                config.context_historical_qa = data["context"]["historical_qa"]

        # 解析日志文件附件配置
        if "log_files" in data:
            lf = data["log_files"]
            config.log_files_enabled = lf.get("enabled", config.log_files_enabled)
            config.log_files_dir = lf.get("dir", config.log_files_dir)
            config.log_files_max_size_mb = lf.get("max_size_mb", config.log_files_max_size_mb)
            config.log_files_inline_chars = lf.get("inline_chars", config.log_files_inline_chars)
            config.log_files_cleanup_hour = lf.get("cleanup_hour", config.log_files_cleanup_hour)
            config.log_files_retention_hours = lf.get("retention_hours", config.log_files_retention_hours)
            config.log_files_allowed_ext = lf.get("allowed_ext", config.log_files_allowed_ext)
            config.log_files_extra_ext = lf.get("extra_ext", config.log_files_extra_ext)

        # 解析AI配置
        if "ai" in data:
            if "primary" in data["ai"]:
                primary = data["ai"]["primary"]
                config.ai_primary_configured = True
                config.ai_primary_provider = _strip_config_str(
                    primary.get("provider", config.ai_primary_provider))
                config.ai_primary_base_url = _strip_config_str(
                    primary.get("base_url", config.ai_primary_base_url))
                config.ai_primary_api_key = _strip_config_str(
                    primary.get("api_key", config.ai_primary_api_key))
                config.ai_primary_model = _strip_config_str(
                    primary.get("model", config.ai_primary_model))

            if "secondary" in data["ai"]:
                secondary = data["ai"]["secondary"]
                config.ai_secondary_provider = _strip_config_str(
                    secondary.get("provider", config.ai_secondary_provider))
                config.ai_secondary_base_url = _strip_config_str(
                    secondary.get("base_url", config.ai_secondary_base_url))
                config.ai_secondary_api_key = _strip_config_str(
                    secondary.get("api_key", config.ai_secondary_api_key))
                config.ai_secondary_model = _strip_config_str(
                    secondary.get("model", config.ai_secondary_model))
                config.ai_secondary_timeout = secondary.get("timeout", config.ai_secondary_timeout)
                config.ai_secondary_subcall_timeout = (
                    secondary.get("subcall_timeout") or config.ai_secondary_subcall_timeout
                )

            # 账号池配置（原样保留由 PooledProvider 解析，字段留空时继承 ai.primary）
            if "account_pool" in data["ai"]:
                _pool = data["ai"].get("account_pool")
                if isinstance(_pool, dict):
                    config.ai_account_pool = _pool
                elif _pool is not None:
                    import warnings
                    warnings.warn("ai.account_pool 不是字典，已忽略")

            # 子调用账号池配置（原样保留由 PooledProvider 解析；字段留空时继承 ai.secondary）
            if "secondary_account_pool" in data["ai"]:
                _sub_pool = data["ai"].get("secondary_account_pool")
                if isinstance(_sub_pool, dict):
                    config.ai_secondary_account_pool = _sub_pool
                elif _sub_pool is not None:
                    import warnings
                    warnings.warn("ai.secondary_account_pool 不是字典，已忽略")

            config.ai_timeout = data["ai"].get("timeout", config.ai_timeout)
            _tr = data["ai"].get("timeout_retries", config.ai_timeout_retries)
            try:
                config.ai_timeout_retries = max(0, int(_tr))
            except (TypeError, ValueError):
                config.ai_timeout_retries = 2

        # 解析飞书文档配置
        if "feishu_docs" in data:
            docs = data["feishu_docs"]
            config.feishu_docs_enabled = docs.get("enabled", config.feishu_docs_enabled)
            config.feishu_docs_mcp_url = docs.get("mcp_url", config.feishu_docs_mcp_url)
            config.feishu_docs_doc_base_url = docs.get("doc_base_url", config.feishu_docs_doc_base_url)
            config.feishu_docs_cache_dir = docs.get("cache_dir", config.feishu_docs_cache_dir)
            config.feishu_docs_cache_ttl = docs.get("cache_ttl", config.feishu_docs_cache_ttl)
            config.feishu_docs_keyword_cache_ttl = docs.get(
                "keyword_cache_ttl", config.feishu_docs_keyword_cache_ttl
            )
            config.feishu_docs_doc_filter_cache_ttl = docs.get(
                "doc_filter_cache_ttl", config.feishu_docs_doc_filter_cache_ttl
            )
            config.feishu_docs_doc_filter_cache_max_entries = docs.get(
                "doc_filter_cache_max_entries", config.feishu_docs_doc_filter_cache_max_entries
            )
            config.feishu_docs_parallel_search = docs.get(
                "parallel_search", config.feishu_docs_parallel_search
            )
            config.feishu_docs_search_parallel_max_workers = docs.get(
                "search_parallel_max_workers", config.feishu_docs_search_parallel_max_workers
            )
            config.feishu_docs_sources = docs.get("sources", config.feishu_docs_sources)
            # 向后兼容：旧配置把 alert_webhook 放在 feishu_docs 下，先读到统一字段
            if "alert_webhook" in docs:
                config.alert_webhook = docs.get("alert_webhook", config.alert_webhook)

        # 解析统一告警通道（顶层 alert 段优先，覆盖旧的 feishu_docs.alert_webhook）
        if "alert" in data:
            config.alert_webhook = data["alert"].get("webhook", config.alert_webhook)
            config.alert_ai_error_enabled = data["alert"].get(
                "ai_error_enabled", config.alert_ai_error_enabled
            )

        # 解析安全防护配置
        if "security" in data:
            sec = data["security"]
            config.security_prompt_guard_enabled = sec.get(
                "prompt_guard_enabled", config.security_prompt_guard_enabled
            )

        # 解析本地离线文档配置
        if "local_docs" in data:
            config.local_docs = data["local_docs"]

        # 解析回复执行
        if "reply" in data:
            config.reply_mode = data["reply"].get("mode", config.reply_mode)
            config.reply_notification = data["reply"].get("notification", config.reply_notification)

        # 解析系统配置
        if "system" in data:
            config.system_poll_interval = data["system"].get("poll_interval", config.system_poll_interval)
            config.system_webhook_port = data["system"].get("webhook_port", config.system_webhook_port)
            config.system_disable_proxy = data["system"].get("disable_proxy", config.system_disable_proxy)
            config.system_event_queue_size = data["system"].get("event_queue_size", config.system_event_queue_size)
            config.system_max_concurrent_workers = data["system"].get("max_concurrent_workers", config.system_max_concurrent_workers)
            config.system_prep_max_workers = data["system"].get("prep_max_workers", config.system_prep_max_workers)
            config.system_prep_parallel = data["system"].get("prep_parallel", config.system_prep_parallel)
            config.system_web_frontend_enabled = data["system"].get("web_frontend_enabled", config.system_web_frontend_enabled)

        # 解析向量数据库配置
        if "vector_db" in data:
            config.vector_db_use_gpu = data["vector_db"].get("use_gpu", config.vector_db_use_gpu)
            config.vector_db_gpu_id = data["vector_db"].get("gpu_id", config.vector_db_gpu_id)
            config.vector_db_batch_size = data["vector_db"].get("batch_size", config.vector_db_batch_size)

        # 解析日志
        if "logging" in data:
            config.logging_level = data["logging"].get("level", config.logging_level)
            config.logging_file = data["logging"].get("file", config.logging_file)

        # 解析对话历史
        if "chat_history" in data:
            config.chat_history_enabled = data["chat_history"].get("enabled", config.chat_history_enabled)
            config.chat_history_dir = data["chat_history"].get("dir", config.chat_history_dir)

        # 解析代码排查配置
        if "troubleshoot" in data:
            ts = data["troubleshoot"]
            config.troubleshoot_enabled = ts.get("enabled", config.troubleshoot_enabled)
            config.troubleshoot_repo_path = ts.get("repo_path", config.troubleshoot_repo_path)
            config.troubleshoot_default_ref = ts.get("default_ref", config.troubleshoot_default_ref)
            config.troubleshoot_timeout_mode = ts.get("timeout_mode", config.troubleshoot_timeout_mode)
            config.troubleshoot_max_time = ts.get("max_time", config.troubleshoot_max_time)
            config.troubleshoot_max_rounds = ts.get("max_rounds", config.troubleshoot_max_rounds)
            config.troubleshoot_tool_timeout = ts.get("tool_timeout", config.troubleshoot_tool_timeout)
            config.troubleshoot_branch_hint = ts.get("branch_hint", config.troubleshoot_branch_hint)

            # 解析多仓库配置
            if "repositories" in ts:
                # 新格式：显式的 repositories 列表
                config.troubleshoot_repositories = [
                    RepositoryConfig(
                        name=repo.get("name", "default"),
                        repo_path=repo.get("repo_path", config.troubleshoot_repo_path),
                        default_ref=repo.get("default_ref", config.troubleshoot_default_ref),
                        description=repo.get("description", ""),
                        auth_mode=repo.get("auth_mode", "none"),
                        auth_username=repo.get("auth_username", ""),
                        auth_password=repo.get("auth_password", ""),
                        auth_ssh_key=repo.get("auth_ssh_key", ""),
                        aliases=_parse_aliases(repo.get("aliases")),
                    )
                    for repo in ts["repositories"]
                ]
            else:
                # 旧格式：用单仓库字段自动构建单元素列表
                config.troubleshoot_repositories = [
                    RepositoryConfig(
                        name="default",
                        repo_path=config.troubleshoot_repo_path,
                        default_ref=config.troubleshoot_default_ref,
                        description="",
                    )
                ]

        # 解析适配器
        if "adapters" in data:
            config.adapters = data["adapters"]

        # 解析运维操作配置
        if "operations" in data:
            config.operations = data["operations"]

        # 解析数据库配置
        if "database" in data:
            config.database = data["database"]

        # 解析管理员配置
        if "admin" in data:
            config.admin = data["admin"]

        # 解析 JWT 配置
        if "jwt" in data:
            config.jwt = data["jwt"]

        # 解析前端 URL
        if "frontend_url" in data:
            config.frontend_url = data["frontend_url"]

        # 解析工单配置（统一配置：简单 URL 跳转 / 自定义插件）
        tp = data.get("ticket_plugin")
        tb = data.get("ticket_button")
        if isinstance(tp, dict):
            normalized = dict(tp)
            # 未写 mode 时默认 custom（向后兼容旧的插件平铺配置）
            normalized.setdefault("mode", "custom")
            plugin_type = normalized.get("plugin_type")
            if normalized["mode"] == "custom" and "custom" not in normalized and plugin_type:
                # 旧的平铺插件格式：
                # ticket_plugin: {enabled, plugin_type, feishu_bitable: {...}}
                # 归一化为：{enabled, mode: custom, custom: {plugin_type, config}}
                normalized["custom"] = {
                    "plugin_type": plugin_type,
                    "config": normalized.get(plugin_type) or {},
                }
            if isinstance(normalized.get("simple"), dict):
                simple = dict(normalized["simple"])
                simple["text"] = _strip_config_str(
                    simple.get("text", "📋 提交工单")
                )
                simple["url"] = _strip_config_str(simple.get("url", ""))
                normalized["simple"] = simple
            config.ticket_plugin = normalized
        elif isinstance(tb, dict):
            # 向后兼容旧的 ticket_button 段 -> 归一化为 ticket_plugin simple 模式
            config.ticket_plugin = {
                "enabled": tb.get("enabled", False),
                "mode": "simple",
                "simple": {
                    "text": _strip_config_str(tb.get("text", "📋 提交工单")),
                    "url": _strip_config_str(tb.get("url", "")),
                },
            }

        # 解析系统配置中的 admin_path
        if "system" in data and "admin_path" in data["system"]:
            config.system_admin_path = data["system"]["admin_path"]

        return config
