"""
PooledProvider：把"单账号 Provider"包装成"账号池 Provider"

设计
----
- 继承 AIProvider，对外暴露与 AnthropicProvider / OpenAIProvider 一致的接口；
- 内部为账号池中的每个账号各实例化一个底层 Provider（按 provider 类型 + 账号配置），
  调用时由 AccountPool.select() 选出健康账号，委托其 `_send_with_context`；
- 底层 Provider 返回的 metadata["error"] 或抛出的异常 → 按错误类型记录账号健康度：
    * rate_limit（429）→ 账号冷却；
    * quota / auth（402/403/401）→ 账号禁用；
    * timeout / connection / server → 降低权重；
    * refusal / api / exception → 与账号无关，不切换账号直接返回；
- 可重试错误 → 把当前账号加入 exclude，切换下一个账号重试（每个账号最多一次），
  主池全部不可用时会自动落到备用池（fallback）；
- 外部属性（max_rounds / doc_manager / git_tools 等）与方法（set_git_tools 等）
  统一转发给所有底层 Provider，main.py 注入逻辑无需改动。

线程安全：Provider 是单例、被线程池并发调用。账号池状态由 AccountPool 内部锁保护，
本类只读 `_providers` 字典（构造后不再修改）。
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from loguru import logger

from ai_assistant.core.account_pool import (
    Account,
    AccountPool,
    RETRYABLE_ERROR_TYPES,
    load_account_pool_config,
)
from ai_assistant.core.ai_provider import (
    AIProvider,
    DocIndexingInProgressError,
    KeywordExtractionResult,
    PromptSafetyResult,
    classify_api_error,
    friendly_api_error_message,
    reset_subcall_error_hook,
    resolve_subcall_timeout,
    set_subcall_error_hook,
)

# 账号池所有账号都不可用时返回给用户的提示
_ALL_UNAVAILABLE_MESSAGE = "❌ AI 服务暂时不可用（所有账号均在冷却或禁用中），请稍后重试"

# 子调用失败后可换账号重试的错误类型：只包含"快速失败"的账号级错误
# （429 冷却 / 401 鉴权 / 402 欠费）。超时 / 连接失败 / 5xx 虽然也可换账号，
# 但单次最多等 subcall_timeout（默认 20s），重试会让子调用耗时翻倍，
# 故这类错误只降权、不换账号重试。
_SUBCALL_RETRY_ERROR_TYPES = frozenset({"rate_limit", "quota", "auth"})

# 需要同时同步给所有底层 Provider 的外部属性（main.py 注入）
_FORWARDED_ATTRS = frozenset({
    "max_rounds", "timeout_mode", "max_time", "tool_timeout",
    "branch_hint", "doc_manager", "operations_tools", "operations_enabled",
    "git_tools", "git_tools_enabled", "repo_manager",
})


def classify_exception(error: BaseException) -> str:
    """
    把底层 Provider 抛出的异常映射为统一的错误类型标识。

    与 ai_provider.classify_api_error 返回值对齐：
    rate_limit / quota / auth / server / timeout / connection / api / exception
    """
    try:
        import anthropic
        if isinstance(error, anthropic.APITimeoutError):
            return "timeout"
        if isinstance(error, anthropic.APIConnectionError):
            return "connection"
        if isinstance(error, anthropic.APIStatusError):
            return classify_api_error(
                getattr(error, "status_code", 0), str(getattr(error, "message", "") or error)
            )
    except (ImportError, TypeError):
        pass
    try:
        import requests
        if isinstance(error, requests.exceptions.Timeout):
            return "timeout"
        if isinstance(error, requests.exceptions.ConnectionError):
            return "connection"
        if isinstance(error, requests.exceptions.HTTPError):
            response = getattr(error, "response", None)
            status = getattr(response, "status_code", 0) or 0
            text = getattr(response, "text", "") or ""
            return classify_api_error(status, text)
    except (ImportError, TypeError):
        pass
    return "exception"


def make_webhook_alert(webhook: Optional[str]) -> Optional[Callable[[str, str], None]]:
    """
    构造账号池告警回调：向飞书 alert.webhook 发送告警卡片。

    webhook 为空时返回 None（不告警）。发送失败只打日志，绝不影响主流程。
    """
    if not webhook:
        return None

    def _send(title: str, body: str) -> None:
        from datetime import datetime
        import requests
        from ai_assistant.utils.redactor import redact

        card = {
            "msg_type": "interactive",
            "card": {
                "header": {
                    "template": "orange",
                    "title": {"content": f"⚠️ {title}", "tag": "plain_text"},
                },
                "elements": [
                    {
                        "tag": "div",
                        "text": {
                            "content": f"**时间**: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                            "tag": "lark_md",
                        },
                    },
                    {
                        "tag": "div",
                        "text": {
                            "content": f"**详情**: {redact(body)[:1500]}",
                            "tag": "lark_md",
                        },
                    },
                ],
            },
        }
        response = requests.post(webhook, json=card, timeout=5)
        if response.status_code == 200:
            logger.info(f"账号池告警已发送: {title}")
        else:
            logger.warning(f"账号池告警发送失败: status={response.status_code}")

    return _send


class PooledProvider(AIProvider):
    """账号池 Provider：多账号选择 + 失败切换 + 自动降级（主回答池 + 可选子调用池）"""

    def __init__(
        self,
        pool: AccountPool,
        providers: Dict[str, AIProvider],
        primary_model: str = "",
        secondary_model: Optional[str] = None,
        subcall_pool: Optional[AccountPool] = None,
        subcall_providers: Optional[Dict[str, AIProvider]] = None,
    ) -> None:
        """
        Args:
            pool: 主回答账号池实例
            providers: 主池账号名 -> 底层 Provider 实例
            primary_model: 主池默认模型名（日志用）
            secondary_model: 二级模型名（子调用用，仅供外部 getattr 兼容）
            subcall_pool: 子调用账号池实例（未配置 ai.secondary_account_pool 时为 None）
            subcall_providers: 子调用池账号名 -> 底层 Provider 实例
        """
        super().__init__()
        # 使用 object.__setattr__ 绕过本类的 __setattr__ 转发逻辑
        object.__setattr__(self, "_pool", pool)
        object.__setattr__(self, "_providers", dict(providers))
        object.__setattr__(self, "_primary_model", primary_model)
        object.__setattr__(self, "_secondary_model", secondary_model)
        object.__setattr__(self, "_subcall_pool", subcall_pool)
        object.__setattr__(self, "_subcall_providers", dict(subcall_providers or {}))

    def _has_subcall_pool(self) -> bool:
        """是否启用了独立的子调用账号池"""
        return self._subcall_pool is not None and bool(self._subcall_providers)

    # ===== 构造 =====

    @classmethod
    def from_config(
        cls,
        raw: Dict[str, Any],
        defaults: Optional[Dict[str, Any]] = None,
        secondary_config: Optional[Dict[str, Any]] = None,
        timeout: int = 90,
        timeout_retries: int = 2,
        feedback_manager: Any = None,
        on_alert: Optional[Callable[[str, str], None]] = None,
        rng: Any = None,
        clock: Any = None,
        subcall_pool_raw: Optional[Dict[str, Any]] = None,
        subcall_defaults: Optional[Dict[str, Any]] = None,
    ) -> "PooledProvider":
        """
        从原始配置构造 PooledProvider（为每个账号实例化底层 Provider）。

        Args:
            raw: 账号池配置（primary/fallback/health）
            defaults: 账号条目缺省时继承的 {provider, model, base_url}
            secondary_config: 二级模型配置（主回答回退/子调用超时用，原样传给每个底层 Provider）
            timeout: 请求超时（秒）
            timeout_retries: 主模型超时重试次数
            feedback_manager: 反馈管理器（AnthropicProvider 用）
            on_alert: 账号池告警回调
            rng / clock: 单测注入（加权随机与时间源）
            subcall_pool_raw: 子调用账号池配置（ai.secondary_account_pool，可选）
            subcall_defaults: 子调用账号条目缺省时继承的 {provider, model, base_url, api_key}
        """
        from ai_assistant.core.account_pool import AccountPool as _AccountPool

        kwargs: Dict[str, Any] = {"defaults": defaults, "on_alert": on_alert}
        if rng is not None:
            kwargs["rng"] = rng
        if clock is not None:
            kwargs["clock"] = clock
        pool = _AccountPool.from_config(raw, **kwargs)

        providers: Dict[str, AIProvider] = {}
        for account in pool._all_accounts():  # noqa: SLF001 - 同模块内部协作
            providers[account.config.name] = cls._build_provider(
                account,
                secondary_config=secondary_config,
                timeout=timeout,
                timeout_retries=timeout_retries,
                feedback_manager=feedback_manager,
            )

        primary_model = pool._primary[0].config.model if pool._primary else ""  # noqa: SLF001
        secondary_model = (secondary_config or {}).get("model") or None

        # ===== 子调用账号池（可选）=====
        subcall_pool: Optional[AccountPool] = None
        subcall_providers: Dict[str, AIProvider] = {}
        if subcall_pool_raw:
            subcall_pool, subcall_providers = cls._build_subcall_pool(
                subcall_pool_raw=subcall_pool_raw,
                main_raw=raw,
                main_pool=pool,
                subcall_defaults=subcall_defaults,
                secondary_config=secondary_config,
                timeout=timeout,
                feedback_manager=feedback_manager,
                on_alert=on_alert,
                rng=rng,
                clock=clock,
            )
            if subcall_pool is not None and subcall_pool._primary:  # noqa: SLF001
                secondary_model = subcall_pool._primary[0].config.model  # noqa: SLF001

        logger.info(
            f"PooledProvider 初始化: primary={len(pool._primary)}, fallback={len(pool._fallback)}, "  # noqa: SLF001
            f"accounts={pool.account_names()}, primary_model={primary_model}, "
            f"cooldown_429={pool.health.cooldown_429}s, cooldown_quota={pool.health.cooldown_quota}s"
        )
        if subcall_pool is not None:
            logger.info(
                f"[secondary-pool] 子调用账号池已启用: primary={len(subcall_pool._primary)}, "  # noqa: SLF001
                f"fallback={len(subcall_pool._fallback)}, accounts={subcall_pool.account_names()}, "  # noqa: SLF001
                f"cooldown_429={subcall_pool.health.cooldown_429}s, "
                f"cooldown_quota={subcall_pool.health.cooldown_quota}s, "
                f"secondary_model={secondary_model}"
            )
        return cls(
            pool,
            providers,
            primary_model=primary_model,
            secondary_model=secondary_model,
            subcall_pool=subcall_pool,
            subcall_providers=subcall_providers,
        )

    @classmethod
    def _build_subcall_pool(
        cls,
        subcall_pool_raw: Dict[str, Any],
        main_raw: Dict[str, Any],
        main_pool: AccountPool,
        subcall_defaults: Optional[Dict[str, Any]],
        secondary_config: Optional[Dict[str, Any]],
        timeout: int,
        feedback_manager: Any,
        on_alert: Optional[Callable[[str, str], None]],
        rng: Any,
        clock: Any,
    ) -> Tuple[Optional[AccountPool], Dict[str, AIProvider]]:
        """
        构造子调用账号池及对应底层 Provider。

        - defaults 继承顺序：账号条目自身 > subcall_defaults（ai.secondary / ai.primary）
          > 主池第一个账号；
        - health 配置：主池 health 作为默认值，子调用池 health 覆盖同名项；
        - 子调用账号的 provider 只用于子调用：传给底层 Provider 的 secondary_config
          只保留 subcall_timeout（不带 model），强制走账号自身配置；
        - 配置非法（无有效账号等）只打 ERROR 并返回 (None, {})，不影响主池启动。

        Returns:
            (子调用账号池, 子调用账号名 -> 底层 Provider)；失败时返回 (None, {})
        """
        defaults = dict(subcall_defaults or {})
        first_main = (
            main_pool._primary[0] if main_pool._primary  # noqa: SLF001
            else (main_pool._fallback[0] if main_pool._fallback else None)  # noqa: SLF001
        )
        if first_main is not None:
            for key in ("provider", "model", "base_url", "api_key"):
                if not defaults.get(key):
                    defaults[key] = getattr(first_main.config, key)

        try:
            merged_raw: Dict[str, Any] = dict(subcall_pool_raw)
            main_health = main_raw.get("health") if isinstance(main_raw, dict) else None
            sub_health = subcall_pool_raw.get("health")
            if isinstance(main_health, dict) or isinstance(sub_health, dict):
                merged_raw["health"] = {
                    **(main_health if isinstance(main_health, dict) else {}),
                    **(sub_health if isinstance(sub_health, dict) else {}),
                }

            pool_kwargs: Dict[str, Any] = {"defaults": defaults, "on_alert": on_alert}
            if rng is not None:
                pool_kwargs["rng"] = rng
            if clock is not None:
                pool_kwargs["clock"] = clock
            subcall_pool = AccountPool.from_config(merged_raw, **pool_kwargs)

            # 子调用账号的底层 Provider：secondary_config 只带 subcall_timeout，
            # 不带 model，确保子调用走账号自身配置的 model/base_url/api_key。
            subcall_timeout = resolve_subcall_timeout(secondary_config)
            subcall_secondary_cfg: Dict[str, Any] = {"subcall_timeout": subcall_timeout}
            # 子调用 Provider 的 timeout 仅作为兜底（子调用实际按 subcall_timeout 限时）
            sec_timeout_raw = (secondary_config or {}).get("timeout")
            try:
                subcall_provider_timeout = int(sec_timeout_raw) if sec_timeout_raw else int(timeout)
            except (TypeError, ValueError):
                subcall_provider_timeout = int(timeout)

            subcall_providers: Dict[str, AIProvider] = {}
            for account in subcall_pool._all_accounts():  # noqa: SLF001
                subcall_providers[account.config.name] = cls._build_provider(
                    account,
                    secondary_config=subcall_secondary_cfg,
                    timeout=subcall_provider_timeout,
                    timeout_retries=0,
                    feedback_manager=feedback_manager,
                )
            return subcall_pool, subcall_providers
        except Exception as e:
            logger.error(
                f"[secondary-pool] 子调用账号池初始化失败，回退到主账号池子调用: {type(e).__name__}: {e}"
            )
            return None, {}

    @staticmethod
    def _build_provider(
        account: Account,
        secondary_config: Optional[Dict[str, Any]],
        timeout: int,
        timeout_retries: int,
        feedback_manager: Any,
    ) -> AIProvider:
        """按账号配置实例化对应的底层 Provider"""
        cfg = account.config
        if cfg.provider == "anthropic":
            from ai_assistant.providers.anthropic_provider import AnthropicProvider
            return AnthropicProvider(
                api_key=cfg.api_key,
                model=cfg.model,
                base_url=cfg.base_url or None,
                timeout=timeout,
                feedback_manager=feedback_manager,
                secondary_config=secondary_config,
                timeout_retries=timeout_retries,
                account_name=cfg.name,
            )
        if cfg.provider == "openai":
            from ai_assistant.providers.openai_provider import OpenAIProvider
            return OpenAIProvider(
                base_url=cfg.base_url,
                api_key=cfg.api_key,
                model=cfg.model,
                timeout=timeout,
                secondary_config=secondary_config,
                account_name=cfg.name,
            )
        raise ValueError(f"账号 {cfg.name} 的 provider={cfg.provider!r} 不支持（仅支持 anthropic / openai）")

    # ===== 属性与方法转发 =====

    def __setattr__(self, name: str, value: Any) -> None:
        """
        外部注入的属性（max_rounds / doc_manager 等）同时写到自己和所有底层 Provider。

        以 "_" 开头的内部属性只写自己（避免构造期误转发）。
        """
        object.__setattr__(self, name, value)
        if name.startswith("_"):
            return
        providers = self.__dict__.get("_providers")
        if not providers:
            return
        if name not in _FORWARDED_ATTRS:
            # 未知属性也转发，保持行为与直接使用单 Provider 一致（如 timeout_mode 扩展）
            logger.debug(f"PooledProvider 转发属性到所有底层 Provider: {name}")
        for provider in providers.values():
            try:
                setattr(provider, name, value)
            except Exception as e:  # pragma: no cover - 属性转发失败不影响主流程
                logger.warning(f"转发属性 {name} 到 Provider 失败: {type(e).__name__}: {e}")

    def __getattr__(self, name: str) -> Any:
        """未显式定义的属性从第一个底层 Provider 读取（如 secondary_model）"""
        providers = self.__dict__.get("_providers") or {}
        for provider in providers.values():
            try:
                return getattr(provider, name)
            except AttributeError:
                continue
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    @property
    def model(self) -> str:
        """当前主池第一个账号的模型名（日志 / metadata 用）"""
        return self._primary_model or "unknown"

    @property
    def secondary_model(self) -> Optional[str]:
        return self._secondary_model

    def _forward_method(self, name: str, *args: Any, **kwargs: Any) -> None:
        """把注入类方法转发给所有底层 Provider"""
        for provider in self._providers.values():
            method = getattr(provider, name, None)
            if callable(method):
                method(*args, **kwargs)

    def set_git_tools(self, git_tools: Any, enabled: bool = True, branch_hint: str = "") -> None:
        self._forward_method("set_git_tools", git_tools, enabled=enabled, branch_hint=branch_hint)

    def set_repo_manager(self, repo_manager: Any) -> None:
        self._forward_method("set_repo_manager", repo_manager)

    def set_operations_tools(self, operations_tools: Any, enabled: bool = True) -> None:
        self._forward_method("set_operations_tools", operations_tools, enabled=enabled)

    # ===== 账号选择 =====

    def _select_provider(self) -> Optional[Tuple[Account, AIProvider]]:
        """选一个可用账号及其 Provider；无可用账号返回 None"""
        account = self._pool.select()
        if account is None:
            return None
        provider = self._providers.get(account.config.name)
        if provider is None:
            return None
        return account, provider

    def _active_provider(self) -> Optional[Tuple[Account, AIProvider]]:
        """子调用用的 Provider：选活跃账号，无可用账号时回退到第一个账号"""
        selected = self._select_provider()
        if selected is not None:
            return selected
        for account in self._pool._all_accounts():  # noqa: SLF001
            provider = self._providers.get(account.config.name)
            if provider is not None:
                return account, provider
        return None

    # ===== 主回答 =====

    def _send_with_context(
        self,
        messages: List[Any],
        doc_context: str,
        session_id: Optional[str] = None,
    ) -> Tuple[str, Dict[str, Any]]:
        """
        账号池主入口：选择账号 → 调用 → 失败按错误类型记录并切换下一个账号。

        Provider 内部已处理"主模型→二级模型"回退与自身熔断；本层只负责"换账号"。
        每个账号最多尝试一次（exclude 集合），主池不可用时由 AccountPool 自动落到备池。
        """
        excluded: Set[str] = set()
        last_result: Optional[Tuple[str, Dict[str, Any]]] = None

        while True:
            selected = self._pool.select(exclude=excluded)
            if selected is None:
                break
            account = selected
            provider = self._providers.get(account.config.name)
            if provider is None:
                excluded.add(account.config.name)
                continue

            logger.info(
                f"账号池选择账号: name={account.config.name}, pool={account.config.pool}, "
                f"provider={account.config.provider}, model={account.config.model}, "
                f"weight={account.weight:.2f}, success_rate={account.success_rate():.2f}, "
                f"degraded={self._pool.is_degraded()}"
            )

            try:
                result = provider._send_with_context(messages, doc_context, session_id)  # noqa: SLF001
            except DocIndexingInProgressError:
                # 文档索引更新中，属于上游延迟重试信号，不换账号、原样上抛
                raise
            except Exception as e:
                error_type = classify_exception(e)
                self._pool.record_failure(account, error_type)
                logger.warning(
                    f"账号池调用异常: name={account.config.name}, error={type(e).__name__}, "
                    f"classified={error_type}"
                )
                if error_type in RETRYABLE_ERROR_TYPES:
                    excluded.add(account.config.name)
                    last_result = (
                        friendly_api_error_message(error_type, f"{type(e).__name__}"),
                        {
                            "mode": "unknown",
                            "error": error_type,
                            "error_detail": f"{type(e).__name__}: {str(e)[:200]}",
                            "account": account.config.name,
                            "pool": account.config.pool,
                        },
                    )
                    continue
                raise

            reply, metadata = self._split_result(result)
            error_type = metadata.get("error") if isinstance(metadata, dict) else None

            if not error_type:
                self._pool.record_success(account)
                metadata["account"] = account.config.name
                metadata["pool"] = account.config.pool
                return reply, metadata

            if error_type in RETRYABLE_ERROR_TYPES:
                self._pool.record_failure(account, str(error_type))
                metadata["account"] = account.config.name
                metadata["pool"] = account.config.pool
                last_result = (reply, metadata)
                excluded.add(account.config.name)
                logger.warning(
                    f"账号池调用失败，尝试切换账号: name={account.config.name}, error={error_type}, "
                    f"degraded={self._pool.is_degraded()}"
                )
                continue

            # refusal / api / exception：与账号无关，不切换
            metadata.setdefault("account", account.config.name)
            metadata.setdefault("pool", account.config.pool)
            return reply, metadata

        if last_result is not None:
            return last_result

        # 池中没有任何可用账号
        logger.error("账号池无可用账号（全部处于冷却/禁用状态）")
        return _ALL_UNAVAILABLE_MESSAGE, {
            "mode": "unknown",
            "error": "api",
            "error_detail": "账号池无可用账号（全部处于冷却/禁用状态）",
            "pool_stats": self._pool.stats(),
        }

    @staticmethod
    def _split_result(result: Any) -> Tuple[str, Dict[str, Any]]:
        """兼容底层 Provider 返回 str 或 (str, dict) 两种形式"""
        if isinstance(result, tuple) and len(result) == 2:
            reply, metadata = result
            return reply, metadata if isinstance(metadata, dict) else {}
        return result, {}

    # ===== 健康检查与子调用 =====

    def check_health(self) -> bool:
        """任选可用账号探测；账号池有可用账号且至少一个底层 Provider 健康即返回 True"""
        selected = self._active_provider()
        if selected is None:
            logger.warning("账号池健康检查: 无可用账号")
            return False
        account, provider = selected
        try:
            healthy = bool(provider.check_health())
        except Exception as e:
            healthy = False
            logger.warning(f"账号池健康检查异常: name={account.config.name}, {type(e).__name__}")
        if not healthy:
            logger.warning(f"账号池健康检查失败: name={account.config.name}")
        return healthy

    # ----- 子调用账号池（ai.secondary_account_pool） -----

    def _run_subcall_pool(
        self,
        subcall: str,
        call: Callable[[AIProvider], Any],
        fallback: Callable[[], Any],
    ) -> Any:
        """
        从子调用账号池选账号执行子调用，失败按错误类型记录健康度。

        策略：
        - 成功 → record_success，返回结果；
        - 账号级快速失败错误（429/401/402/403）→ 记录失败（冷却/禁用）并换下一个账号重试；
        - 超时/连接/5xx → 记录失败（降权，不禁用），不换账号重试（子调用超时预算小），
          返回 Provider 降级值或原样上抛异常；
        - 其他错误（解析失败等，与账号无关）→ 不记录健康度，返回降级值或原样上抛；
        - 池中无可用账号 → 返回 fallback 降级值。

        底层 Provider 可能吞掉异常返回降级值（如 extract_keywords），因此用
        ContextVar 钩子捕获真实异常类型，据此记录健康度并决定是否换账号重试。
        """
        excluded: Set[str] = set()
        last_outcome: Optional[Tuple[bool, Any]] = None  # (是否异常, 异常或降级结果)
        pool = self._subcall_pool
        providers = self._subcall_providers
        assert pool is not None  # 调用方已保证 _has_subcall_pool()

        while True:
            account = pool.select(exclude=excluded)
            if account is None:
                break
            provider = providers.get(account.config.name)
            if provider is None:
                excluded.add(account.config.name)
                continue

            logger.info(
                f"[secondary-pool] 子调用选择账号: subcall={subcall}, name={account.config.name}, "
                f"pool={account.config.pool}, provider={account.config.provider}, "
                f"model={account.config.model}, weight={account.weight:.2f}, "
                f"success_rate={account.success_rate():.2f}, degraded={pool.is_degraded()}"
            )

            reported: List[BaseException] = []
            token = set_subcall_error_hook(reported.append)
            result: Any = None
            raised: Optional[BaseException] = None
            try:
                result = call(provider)
            except Exception as e:
                raised = e
            finally:
                reset_subcall_error_hook(token)

            error: Optional[BaseException] = raised or (reported[-1] if reported else None)
            if error is None:
                pool.record_success(account)
                return result

            error_type = classify_exception(error)
            if error_type in RETRYABLE_ERROR_TYPES:
                pool.record_failure(account, error_type)
            logger.warning(
                f"[secondary-pool] 子调用失败: subcall={subcall}, name={account.config.name}, "
                f"pool={account.config.pool}, error={type(error).__name__}, "
                f"classified={error_type}, degraded={pool.is_degraded()}"
            )
            last_outcome = (raised is not None, raised if raised is not None else result)

            if error_type in _SUBCALL_RETRY_ERROR_TYPES:
                excluded.add(account.config.name)
                logger.warning(
                    f"[secondary-pool] 子调用账号不可用，切换账号重试: subcall={subcall}, "
                    f"name={account.config.name}, error={error_type}"
                )
                continue

            # 非账号级快速失败错误：不换账号（避免子调用超时翻倍），直接返回/上抛
            if raised is not None:
                raise raised
            return result

        # 没有可用账号（或全部尝试失败）
        if last_outcome is not None:
            was_raised, outcome = last_outcome
            if was_raised:
                raise outcome
            return outcome
        logger.warning(f"[secondary-pool] 子调用账号池无可用账号（全部处于冷却/禁用状态）: subcall={subcall}")
        return fallback()

    def extract_keywords(self, query_text: str) -> KeywordExtractionResult:
        if self._has_subcall_pool():
            return self._run_subcall_pool(
                "extract_keywords",
                lambda p: p.extract_keywords(query_text),
                lambda: KeywordExtractionResult(keywords=[], is_generic_tech=False),
            )
        selected = self._active_provider()
        if selected is None:
            return KeywordExtractionResult(keywords=[], is_generic_tech=False)
        account, provider = selected
        logger.info(
            f"子调用选择账号: subcall=extract_keywords, name={account.config.name}, "
            f"pool={account.config.pool}, provider={account.config.provider}, model={account.config.model}"
        )
        try:
            return provider.extract_keywords(query_text)
        except Exception as e:
            error_type = classify_exception(e)
            logger.warning(
                f"子调用失败: subcall=extract_keywords, name={account.config.name}, "
                f"error={type(e).__name__}, classified={error_type}"
            )
            raise

    def classify_prompt_safety(self, query_text: str) -> PromptSafetyResult:
        if self._has_subcall_pool():
            return self._run_subcall_pool(
                "classify_prompt_safety",
                lambda p: p.classify_prompt_safety(query_text),
                lambda: PromptSafetyResult(is_attack=False, attack_type="none", reason=""),
            )
        selected = self._active_provider()
        if selected is None:
            return PromptSafetyResult(is_attack=False, attack_type="none", reason="")
        account, provider = selected
        logger.info(
            f"子调用选择账号: subcall=classify_prompt_safety, name={account.config.name}, "
            f"pool={account.config.pool}, provider={account.config.provider}, model={account.config.model}"
        )
        try:
            return provider.classify_prompt_safety(query_text)
        except Exception as e:
            error_type = classify_exception(e)
            logger.warning(
                f"子调用失败: subcall=classify_prompt_safety, name={account.config.name}, "
                f"error={type(e).__name__}, classified={error_type}"
            )
            raise

    def filter_docs_by_relevance(
        self, query: str, candidates: List[Dict[str, Any]], max_docs: int = 3
    ) -> List[int]:
        if self._has_subcall_pool():
            return self._run_subcall_pool(
                "filter_docs_by_relevance",
                lambda p: p.filter_docs_by_relevance(query, candidates, max_docs=max_docs),
                lambda: [],
            )
        selected = self._active_provider()
        if selected is None:
            return []
        account, provider = selected
        logger.info(
            f"子调用选择账号: subcall=filter_docs_by_relevance, name={account.config.name}, "
            f"pool={account.config.pool}, provider={account.config.provider}, model={account.config.model}"
        )
        try:
            return provider.filter_docs_by_relevance(query, candidates, max_docs=max_docs)
        except Exception as e:
            error_type = classify_exception(e)
            logger.warning(
                f"子调用失败: subcall=filter_docs_by_relevance, name={account.config.name}, "
                f"error={type(e).__name__}, classified={error_type}"
            )
            raise

    def _call_relevance_subcall(
        self,
        system_prompt: str,
        messages: List[Dict[str, Any]],
        model: Optional[str] = None,
    ) -> str:
        if self._has_subcall_pool():
            # 子调用池模式下由所选中账号自己的 model 决定模型，忽略调用方传入的
            # secondary_model（它来自子调用池第一个账号，换账号后可能不匹配）。
            return self._run_subcall_pool(
                "recent_history_relevance",
                lambda p: p._call_relevance_subcall(system_prompt, messages, model=None),  # noqa: SLF001
                lambda: '{"related": []}',
            )
        selected = self._active_provider()
        if selected is None:
            return '{"related": []}'
        account, provider = selected
        logger.info(
            f"子调用选择账号: subcall=recent_history_relevance, name={account.config.name}, "
            f"pool={account.config.pool}, provider={account.config.provider}, model={account.config.model}"
        )
        try:
            return provider._call_relevance_subcall(system_prompt, messages, model=model)  # noqa: SLF001
        except Exception as e:
            error_type = classify_exception(e)
            logger.warning(
                f"子调用失败: subcall=recent_history_relevance, name={account.config.name}, "
                f"error={type(e).__name__}, classified={error_type}"
            )
            raise

    def _call_subcall(
        self,
        system_prompt: str,
        messages: List[Dict[str, Any]],
        max_tokens: int,
        subcall: str,
        model: Optional[str] = None,
    ) -> str:
        """转发子调用（AnthropicProvider 专有，工单字段提取等场景直接调用）"""
        if self._has_subcall_pool():
            return self._run_subcall_pool(
                subcall,
                lambda p: self._invoke_provider_subcall(
                    p, system_prompt, messages, max_tokens, subcall, None
                ),
                lambda: "",
            )
        selected = self._active_provider()
        if selected is None:
            raise RuntimeError("账号池无可用账号")
        provider = selected[1]
        return self._invoke_provider_subcall(
            provider, system_prompt, messages, max_tokens, subcall, model
        )

    @staticmethod
    def _invoke_provider_subcall(
        provider: AIProvider,
        system_prompt: str,
        messages: List[Dict[str, Any]],
        max_tokens: int,
        subcall: str,
        model: Optional[str],
    ) -> str:
        method = getattr(provider, "_call_subcall", None)
        if method is None:
            raise AttributeError(f"{type(provider).__name__} 不支持 _call_subcall")
        return method(
            system_prompt=system_prompt,
            messages=messages,
            max_tokens=max_tokens,
            subcall=subcall,
            model=model,
        )

    # ===== 监控 =====

    def account_pool_stats(self) -> Dict[str, Any]:
        """账号池状态快照（供监控/运维接口使用）"""
        return self._pool.stats()

    def subcall_pool_stats(self) -> Optional[Dict[str, Any]]:
        """子调用账号池状态快照；未启用子调用池时返回 None"""
        if not self._has_subcall_pool():
            return None
        assert self._subcall_pool is not None
        return self._subcall_pool.stats()

    def record_internal_failure(self, account_name: str, error_type: str) -> None:
        """供外部（如子调用）按账号名手动记录失败（可选扩展点）"""
        for account in self._pool._all_accounts():  # noqa: SLF001
            if account.config.name == account_name:
                self._pool.record_failure(account, error_type)
                return
        logger.warning(f"未知账号名，忽略失败记录: {account_name}")
