"""
AI Provider 账号池（多账号健康追踪 + 加权选择 + 冷却/禁用）

背景
----
原来每级模型只有一个账号（一个 api_key），限流(429)或欠费(402/403)时只能人工改配置
重启进程。本模块把"一个账号"扩展为"一个账号池"：

- 每个账号独立维护健康状态（available / cooling / disabled）和动态权重；
- 429 限流 → 冷却 cooldown_429 秒（默认 10 分钟），期间不参与选择；
- 402/403/401（额度不足/鉴权失败）→ 禁用 cooldown_quota 秒（默认 24 小时）；
- 其他临时错误（超时/连接失败/5xx）→ 降低权重但不禁用；
- 选择策略：健康账号按「基础权重 × 动态权重 × 近期成功率」加权随机；
- 主池（primary）全部不可用时自动降级到备用池（fallback）。

设计约束
--------
1. 所有状态读写都在 AccountPool 的锁内完成（Provider 是单例，会被线程池并发调用）；
2. 时间通过注入的 clock 获取，便于单测模拟冷却期到期（不 sleep）；
3. 账号密钥绝不进日志，只打账号名/池名/状态码。
"""

from __future__ import annotations

import json
import os
import random
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Deque, Dict, List, Optional, Set, Tuple

from loguru import logger

# 账号级错误：会导致账号状态变化（冷却/禁用）
ACCOUNT_ERROR_TYPES = frozenset({"rate_limit", "quota", "auth"})

# 可换账号重试的错误：账号级错误 + 临时性错误（超时/连接/5xx）
RETRYABLE_ERROR_TYPES = frozenset({
    "rate_limit", "quota", "auth", "server", "timeout", "connection",
})

# 环境变量：整份账号池配置（JSON）的备用入口
ENV_ACCOUNT_POOL_JSON = "AI_ACCOUNT_POOL_JSON"

# 账号配置里这些字段支持 "env:VAR_NAME" 写法，避免把密钥写进 config.yaml
_ENV_PREFIX = "env:"


class AccountState(str, Enum):
    """账号健康状态"""

    ACTIVE = "active"        # 可用，参与轮询
    COOLING = "cooling"      # 限流冷却中（429），冷却期内不参与选择
    DISABLED = "disabled"    # 欠费/鉴权失败，长期禁用（默认 24 小时）


def resolve_env_value(value: Any) -> Any:
    """
    解析 "env:VAR_NAME" 形式的值（密钥等敏感配置可从环境变量读取）。

    未设置的环境变量返回空串并打 WARNING（不带原文）。非 "env:" 开头原样返回。
    """
    if isinstance(value, str) and value.startswith(_ENV_PREFIX):
        var_name = value[len(_ENV_PREFIX):].strip()
        if not var_name:
            return ""
        resolved = os.environ.get(var_name)
        if resolved is None:
            logger.warning(f"账号池配置引用的环境变量未设置: {var_name}")
            return ""
        return resolved.strip()
    return value


@dataclass
class AccountConfig:
    """单个账号的静态配置"""

    name: str                       # 账号标识（日志/统计用，不含密钥）
    provider: str = "anthropic"     # anthropic / openai
    api_key: str = ""
    model: str = ""
    base_url: str = ""
    weight: float = 1.0             # 基础权重（越大越优先被选中）
    pool: str = "primary"           # primary / fallback

    def __post_init__(self) -> None:
        # 去首尾空白：配置拷贝常带前导空格/换行（见 anthropic_provider.normalize_base_url）
        self.name = str(self.name).strip()
        self.provider = (str(self.provider).strip() or "anthropic").lower()
        self.api_key = str(self.api_key).strip() if isinstance(self.api_key, str) else ""
        self.model = str(self.model).strip() if isinstance(self.model, str) else ""
        self.base_url = str(self.base_url).strip() if isinstance(self.base_url, str) else ""
        try:
            self.weight = max(0.01, float(self.weight))
        except (TypeError, ValueError):
            self.weight = 1.0


@dataclass
class PoolHealthConfig:
    """健康度追踪配置"""

    cooldown_429: float = 600.0              # 429 限流冷却（秒），默认 10 分钟
    cooldown_quota: float = 86400.0          # 欠费/鉴权禁用（秒），默认 24 小时
    success_window: int = 20                 # 成功率统计窗口（最近 N 次请求）
    min_success_rate: float = 0.5            # 最低成功率阈值（低于时权重按比例衰减）
    availability_alert_threshold: float = 0.5  # 可用率低于该值时告警

    def __post_init__(self) -> None:
        self.cooldown_429 = max(1.0, float(self.cooldown_429))
        self.cooldown_quota = max(1.0, float(self.cooldown_quota))
        try:
            self.success_window = max(1, int(self.success_window))
        except (TypeError, ValueError):
            self.success_window = 20
        try:
            self.min_success_rate = min(1.0, max(0.0, float(self.min_success_rate)))
        except (TypeError, ValueError):
            self.min_success_rate = 0.5
        try:
            self.availability_alert_threshold = min(
                1.0, max(0.0, float(self.availability_alert_threshold)))
        except (TypeError, ValueError):
            self.availability_alert_threshold = 0.5


class Account:
    """单个账号的运行态（健康度、权重、冷却期）"""

    def __init__(self, config: AccountConfig, success_window: int = 20) -> None:
        self.config = config
        self.state: AccountState = AccountState.ACTIVE
        self.cooldown_until: float = 0.0
        self.weight: float = config.weight  # 动态权重，随成功/失败调整
        self._recent: Deque[bool] = deque(maxlen=max(1, success_window))
        self.total_success: int = 0
        self.total_failure: int = 0
        self.last_error: str = ""
        self.state_changed_at: float = time.time()

    # ===== 健康度 =====

    def success_rate(self) -> float:
        """近期请求成功率；尚无样本时返回 1.0（不惩罚新账号）"""
        if not self._recent:
            return 1.0
        return sum(1 for ok in self._recent if ok) / len(self._recent)

    def effective_weight(self, min_success_rate: float = 0.5) -> float:
        """
        参与加权选择的权重：动态权重 × 成功率因子。

        成功率低于阈值时按 ratio 线性衰减（最低 0.1），让健康账号优先于故障账号；
        高于阈值时保持 1.0，不额外奖励（避免成功账号权重无限膨胀）。
        冷却/禁用账号不可选，直接返回 0。
        """
        if self.state is not AccountState.ACTIVE:
            return 0.0
        rate = self.success_rate()
        if rate >= min_success_rate or min_success_rate <= 0:
            factor = 1.0
        else:
            factor = max(0.1, rate / min_success_rate)
        return max(0.001, self.weight * factor)

    def is_usable(self, now: float) -> bool:
        """当前是否可用（冷却/禁用期已过的账号视为可用，由 refresh 负责恢复）"""
        return self.state is AccountState.ACTIVE or now >= self.cooldown_until

    # ===== 状态变更（由 AccountPool 在锁内调用） =====

    def mark_success(self, now: float) -> None:
        self._recent.append(True)
        self.total_success += 1
        self.last_error = ""
        cap = self.config.weight * 2.0
        self.weight = min(self.weight + 0.1 * self.config.weight, cap)

    def mark_failure(self, error_type: str, now: float, health: PoolHealthConfig) -> bool:
        """
        记录一次失败并更新状态。

        Returns:
            True 表示触发了状态变化（ACTIVE → COOLING/DISABLED），用于告警日志
        """
        self._recent.append(False)
        self.total_failure += 1
        self.last_error = error_type or "unknown"
        floor = self.config.weight * 0.1
        self.weight = max(self.weight - 0.2 * self.config.weight, floor)

        new_state: Optional[AccountState] = None
        if error_type == "rate_limit":
            new_state = AccountState.COOLING
            cooldown = health.cooldown_429
        elif error_type in ("quota", "auth"):
            new_state = AccountState.DISABLED
            cooldown = health.cooldown_quota
        else:
            # 超时/连接/5xx：只降权不禁用
            return False

        if self.state is not new_state:
            self.state = new_state
            self.cooldown_until = now + cooldown
            self.state_changed_at = now
            return True
        # 同状态重复触发：顺延冷却期（持续限流时不要让账号过早恢复）
        self.cooldown_until = max(self.cooldown_until, now + cooldown)
        return False

    def mark_recovered(self, now: float) -> None:
        """冷却/禁用期到期，恢复可用；权重给基础值的一半，靠成功请求逐步恢复"""
        self.state = AccountState.ACTIVE
        self.cooldown_until = 0.0
        self.state_changed_at = now
        self.weight = max(self.weight, self.config.weight * 0.5)

    def snapshot(self, now: float) -> Dict[str, Any]:
        """健康度快照（监控/日志用，不含密钥）"""
        remaining = max(0.0, self.cooldown_until - now)
        return {
            "name": self.config.name,
            "pool": self.config.pool,
            "provider": self.config.provider,
            "model": self.config.model,
            "state": self.state.value,
            "cooldown_remaining": round(remaining, 1),
            "weight": round(self.weight, 3),
            "success_rate": round(self.success_rate(), 3),
            "total_success": self.total_success,
            "total_failure": self.total_failure,
            "last_error": self.last_error,
        }


def _parse_account(raw: Any, pool_name: str, idx: int, defaults: Dict[str, Any]) -> Optional[AccountConfig]:
    """把一条配置解析成 AccountConfig；无效条目返回 None 并打 WARNING"""
    if not isinstance(raw, dict):
        logger.warning(f"账号池 {pool_name}[{idx}] 不是字典，已跳过")
        return None

    provider = resolve_env_value(raw.get("provider")) or defaults.get("provider") or "anthropic"
    api_key = resolve_env_value(raw.get("api_key")) or defaults.get("api_key") or ""
    model = resolve_env_value(raw.get("model")) or defaults.get("model") or ""
    base_url = resolve_env_value(raw.get("base_url")) or defaults.get("base_url") or ""

    # 没有 api_key 时，仅允许 OpenAI 兼容本地服务（base_url 非空）
    if not api_key and not (str(provider).lower() == "openai" and base_url):
        logger.warning(f"账号池 {pool_name}[{idx}] 缺少 api_key，已跳过")
        return None
    if not model:
        logger.warning(f"账号池 {pool_name}[{idx}] 缺少 model，已跳过")
        return None

    name = resolve_env_value(raw.get("name")) or f"{pool_name}-{idx + 1}"
    name = str(name).strip()
    return AccountConfig(
        name=name,
        provider=str(provider),
        api_key=str(api_key),
        model=str(model),
        base_url=str(base_url),
        weight=raw.get("weight", 1.0),
        pool=pool_name,
    )


class AccountPool:
    """账号池：负责账号选择、状态更新、自动降级与监控统计"""

    def __init__(
        self,
        primary: List[Account],
        fallback: Optional[List[Account]] = None,
        health: Optional[PoolHealthConfig] = None,
        rng: Optional[random.Random] = None,
        clock: Callable[[], float] = time.time,
        on_alert: Optional[Callable[[str, str], None]] = None,
    ) -> None:
        self._primary = list(primary)
        self._fallback = list(fallback or [])
        self.health = health or PoolHealthConfig()
        self._rng = rng or random.Random()
        self._clock = clock
        self._on_alert = on_alert
        self._lock = threading.RLock()
        self._last_alert_ts: float = 0.0
        self._alert_suppress_seconds: float = 300.0

    # ===== 构造 =====

    @classmethod
    def from_config(
        cls,
        raw: Dict[str, Any],
        defaults: Optional[Dict[str, Any]] = None,
        health: Optional[PoolHealthConfig] = None,
        rng: Optional[random.Random] = None,
        clock: Callable[[], float] = time.time,
        on_alert: Optional[Callable[[str, str], None]] = None,
    ) -> "AccountPool":
        """
        从配置字典构造账号池。

        raw 结构:
            primary: [ {name, provider, api_key, model, base_url, weight}, ... ]
            fallback: [...]
            health: {cooldown_429, cooldown_quota, success_window,
                     min_success_rate, availability_alert_threshold}
        """
        defaults = defaults or {}
        raw = raw if isinstance(raw, dict) else {}
        health_raw = raw.get("health") if isinstance(raw.get("health"), dict) else {}
        if health is None:
            health = PoolHealthConfig(**{
                k: health_raw[k]
                for k in (
                    "cooldown_429", "cooldown_quota", "success_window",
                    "min_success_rate", "availability_alert_threshold",
                )
                if k in health_raw
            })

        def _build(pool_items: Any, pool_name: str) -> List[Account]:
            accounts: List[Account] = []
            if not isinstance(pool_items, list):
                return accounts
            for idx, item in enumerate(pool_items):
                cfg = _parse_account(item, pool_name, idx, defaults)
                if cfg is not None:
                    accounts.append(Account(cfg, success_window=health.success_window))
            return accounts

        primary = _build(raw.get("primary"), "primary")
        fallback = _build(raw.get("fallback"), "fallback")
        if not primary and not fallback:
            raise ValueError("账号池配置为空：primary 和 fallback 均没有有效账号")
        return cls(primary, fallback, health=health, rng=rng, clock=clock, on_alert=on_alert)

    # ===== 选择 =====

    def _refresh_locked(self, now: float) -> None:
        """恢复冷却/禁用期已到期的账号"""
        for account in self._all_accounts():
            if account.state is not AccountState.ACTIVE and now >= account.cooldown_until:
                old_state = account.state
                account.mark_recovered(now)
                logger.info(
                    f"账号池账号恢复可用: name={account.config.name}, pool={account.config.pool}, "
                    f"from={old_state.value}, cooldown_elapsed={round(now - account.state_changed_at, 1)}s"
                )

    def _all_accounts(self) -> List[Account]:
        return self._primary + self._fallback

    def select(self, exclude: Optional[Set[str]] = None) -> Optional[Account]:
        """
        按加权策略选择一个可用账号。

        - 优先从 primary 池选；primary 全部不可用（冷却/禁用/已尝试/成功率过低）时
          自动降级到 fallback 池；
        - 权重 = effective_weight（动态权重 × 成功率因子），用加权随机；
        - 传入 exclude（已尝试过的账号名）时跳过这些账号，用于失败重试。
        """
        excluded = exclude or set()
        with self._lock:
            now = self._clock()
            self._refresh_locked(now)

            for group in (self._primary, self._fallback):
                candidates = [
                    a for a in group
                    if a.config.name not in excluded and a.state is AccountState.ACTIVE
                    and a.effective_weight(self.health.min_success_rate) > 0
                ]
                if not candidates:
                    continue
                weights = [a.effective_weight(self.health.min_success_rate) for a in candidates]
                total = sum(weights)
                pick = self._rng.uniform(0.0, total)
                acc = 0.0
                for account, w in zip(candidates, weights):
                    acc += w
                    if pick <= acc:
                        return account
                return candidates[-1]
            return None

    def has_available(self) -> bool:
        """是否存在可用账号（不改变状态的只读判断）"""
        with self._lock:
            now = self._clock()
            self._refresh_locked(now)
            return any(a.state is AccountState.ACTIVE for a in self._all_accounts())

    # ===== 结果记录 =====

    def record_success(self, account: Account) -> None:
        with self._lock:
            now = self._clock()
            was_down = account.state is not AccountState.ACTIVE
            account.mark_success(now)
            if was_down:
                # 非活跃账号成功（例如已被外部手动放行），恢复为可用
                account.state = AccountState.ACTIVE
                account.cooldown_until = 0.0
            logger.debug(
                f"账号池记录成功: name={account.config.name}, weight={account.weight:.2f}, "
                f"success_rate={account.success_rate():.2f}"
            )

    def record_failure(self, account: Account, error_type: str) -> None:
        """
        记录一次失败。返回 None；状态变化/可用率告警时打日志并发告警。
        """
        with self._lock:
            now = self._clock()
            old_state = account.state
            changed = account.mark_failure(error_type, now, self.health)
            if changed:
                logger.warning(
                    f"账号池账号状态变更: name={account.config.name}, pool={account.config.pool}, "
                    f"from={old_state.value}, to={account.state.value}, reason={error_type}, "
                    f"cooldown={max(0, int(account.cooldown_until - now))}s"
                )
                self._maybe_alert_locked(now, f"账号 {account.config.name} 进入 {account.state.value} 状态 ({error_type})")
            else:
                logger.info(
                    f"账号池记录失败: name={account.config.name}, error={error_type}, "
                    f"state={account.state.value}, weight={account.weight:.2f}"
                )

    def _maybe_alert_locked(self, now: float, reason: str) -> None:
        """可用率过低时触发告警（带抑制窗口，避免刷屏）"""
        if self._on_alert is None:
            return
        total = len(self._all_accounts())
        if total <= 0:
            return
        rate = self.availability_locked(now)
        if rate > self.health.availability_alert_threshold:
            return
        if now - self._last_alert_ts < self._alert_suppress_seconds:
            return
        self._last_alert_ts = now
        title = f"AI 账号池可用率过低: {rate:.0%}"
        body = f"{reason}\n当前可用账号: {self._usable_count_locked(now)}/{total}\n详情: {self.stats_locked(now)}"
        try:
            self._on_alert(title, body)
        except Exception as e:  # 告警失败绝不能影响主流程
            logger.warning(f"账号池告警发送失败: {type(e).__name__}: {e}")

    # ===== 监控统计 =====

    def _usable_count_locked(self, now: float) -> int:
        return sum(1 for a in self._all_accounts() if a.state is AccountState.ACTIVE)

    def availability_locked(self, now: float) -> float:
        total = len(self._all_accounts())
        if total == 0:
            return 0.0
        return self._usable_count_locked(now) / total

    def availability(self) -> float:
        with self._lock:
            now = self._clock()
            self._refresh_locked(now)
            return self.availability_locked(now)

    def is_degraded(self) -> bool:
        """主池无可用账号、正在使用备池时返回 True"""
        with self._lock:
            now = self._clock()
            self._refresh_locked(now)
            primary_ok = any(a.state is AccountState.ACTIVE for a in self._primary)
            fallback_ok = any(a.state is AccountState.ACTIVE for a in self._fallback)
            return (not primary_ok) and fallback_ok

    def stats_locked(self, now: float) -> Dict[str, Any]:
        return {
            "primary_total": len(self._primary),
            "fallback_total": len(self._fallback),
            "usable": self._usable_count_locked(now),
            "availability": round(self.availability_locked(now), 3),
            "degraded": (
                not any(a.state is AccountState.ACTIVE for a in self._primary)
                and any(a.state is AccountState.ACTIVE for a in self._fallback)
            ),
            "accounts": [a.snapshot(now) for a in self._all_accounts()],
        }

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            now = self._clock()
            self._refresh_locked(now)
            return self.stats_locked(now)

    def account_names(self) -> List[str]:
        return [a.config.name for a in self._all_accounts()]


def load_account_pool_config(
    raw: Optional[Dict[str, Any]],
    env_var: str = ENV_ACCOUNT_POOL_JSON,
) -> Optional[Dict[str, Any]]:
    """
    读取账号池原始配置：优先 config.yaml 的 ai.account_pool，
    其次环境变量 AI_ACCOUNT_POOL_JSON（整份 JSON 字符串）。

    两者都为空时返回 None（调用方走原有单账号 Provider 路径）。
    """
    if isinstance(raw, dict) and (raw.get("primary") or raw.get("fallback")):
        return raw
    env_value = os.environ.get(env_var)
    if env_value and env_value.strip():
        try:
            parsed = json.loads(env_value)
            if isinstance(parsed, dict) and (parsed.get("primary") or parsed.get("fallback")):
                logger.info(f"账号池配置来自环境变量 {env_var}")
                return parsed
            logger.warning(f"环境变量 {env_var} 不是合法的账号池配置，已忽略")
        except (ValueError, TypeError) as e:
            logger.warning(f"环境变量 {env_var} JSON 解析失败，已忽略: {type(e).__name__}")
    return None
