"""
账号池核心功能单元测试

覆盖：
1. 账号状态转换（success → weight 增加，rate_limit → COOLING，quota → DISABLED）
2. 冷却期到期自动恢复
3. 加权轮询选择（健康账号优先，冷却/禁用账号不可选）
4. 主池全挂时自动降级到备池
5. 配置解析（env: 环境变量、defaults 继承）
"""

import os
import time
from typing import List

import pytest

from ai_assistant.core.account_pool import (
    Account,
    AccountConfig,
    AccountPool,
    AccountState,
    PoolHealthConfig,
    _parse_account,
    load_account_pool_config,
    resolve_env_value,
)


class FakeClock:
    """可控时间源（避免单测 sleep）"""

    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeRandom:
    """固定随机数（让加权轮询结果可预测）"""

    def __init__(self, values: List[float]):
        self.values = list(values)
        self.index = 0

    def uniform(self, a: float, b: float) -> float:
        if self.index >= len(self.values):
            self.index = 0
        val = self.values[self.index]
        self.index += 1
        return a + val * (b - a)


def test_account_success_increases_weight():
    """成功调用 → 权重增加、成功率上升"""
    cfg = AccountConfig(name="test", model="m1", weight=1.0)
    account = Account(cfg, success_window=5)
    clock = FakeClock()

    assert account.weight == 1.0
    assert account.success_rate() == 1.0  # 无样本时默认 1.0

    account.mark_success(clock.now)
    assert account.weight > 1.0
    assert account.success_rate() == 1.0
    assert account.state is AccountState.ACTIVE


def test_account_rate_limit_cooling():
    """429 限流 → COOLING 状态，冷却期内不可用"""
    cfg = AccountConfig(name="test", model="m1", weight=1.0)
    account = Account(cfg, success_window=5)
    health = PoolHealthConfig(cooldown_429=600.0)
    clock = FakeClock(1000.0)

    changed = account.mark_failure("rate_limit", clock.now, health)
    assert changed is True
    assert account.state is AccountState.COOLING
    assert account.cooldown_until == 1000.0 + 600.0
    assert not account.is_usable(clock.now)
    assert account.effective_weight() == 0.0  # 冷却中权重为 0

    # 冷却期到期
    clock.advance(600.0)
    assert account.is_usable(clock.now)


def test_account_quota_disabled():
    """402/403 欠费 → DISABLED 状态，24 小时禁用"""
    cfg = AccountConfig(name="test", model="m1", weight=1.0)
    account = Account(cfg, success_window=5)
    health = PoolHealthConfig(cooldown_quota=86400.0)
    clock = FakeClock(1000.0)

    changed = account.mark_failure("quota", clock.now, health)
    assert changed is True
    assert account.state is AccountState.DISABLED
    assert account.cooldown_until == 1000.0 + 86400.0
    assert not account.is_usable(clock.now)


def test_account_timeout_no_state_change():
    """超时/连接失败 → 只降权，不禁用"""
    cfg = AccountConfig(name="test", model="m1", weight=1.0)
    account = Account(cfg, success_window=5)
    health = PoolHealthConfig()
    clock = FakeClock()

    old_weight = account.weight
    changed = account.mark_failure("timeout", clock.now, health)
    assert changed is False
    assert account.state is AccountState.ACTIVE
    assert account.weight < old_weight


def test_account_pool_select_weighted():
    """加权轮询：权重高的账号被选中概率大"""
    cfg1 = AccountConfig(name="a1", provider="anthropic", model="m1", weight=1.0)
    cfg2 = AccountConfig(name="a2", provider="anthropic", model="m1", weight=3.0)
    a1 = Account(cfg1, success_window=5)
    a2 = Account(cfg2, success_window=5)

    # 权重：a1=1.0, a2=3.0, total=4.0
    # pick 落在 [0, 4.0)，前 1/4 选 a1，后 3/4 选 a2
    rng = FakeRandom([0.1, 0.9])  # 0.1*4=0.4→a1, 0.9*4=3.6→a2
    pool = AccountPool([a1, a2], rng=rng, clock=FakeClock())

    selected = pool.select()
    assert selected.config.name == "a1"
    selected = pool.select()
    assert selected.config.name == "a2"


def test_account_pool_skip_cooling():
    """冷却中的账号不参与选择"""
    cfg1 = AccountConfig(name="a1", provider="anthropic", model="m1")
    cfg2 = AccountConfig(name="a2", provider="anthropic", model="m1")
    a1 = Account(cfg1, success_window=5)
    a2 = Account(cfg2, success_window=5)
    health = PoolHealthConfig(cooldown_429=600.0)
    clock = FakeClock(1000.0)

    pool = AccountPool([a1, a2], health=health, clock=clock)
    a1.mark_failure("rate_limit", clock.now, health)

    # a1 冷却中，只能选 a2
    selected = pool.select()
    assert selected.config.name == "a2"


def test_account_pool_fallback_on_primary_down():
    """主池全挂 → 自动降级到备池"""
    cfg_p1 = AccountConfig(name="p1", provider="anthropic", model="sonnet", pool="primary")
    cfg_f1 = AccountConfig(name="f1", provider="anthropic", model="haiku", pool="fallback")
    p1 = Account(cfg_p1, success_window=5)
    f1 = Account(cfg_f1, success_window=5)
    health = PoolHealthConfig(cooldown_429=600.0)
    clock = FakeClock(1000.0)

    pool = AccountPool([p1], fallback=[f1], health=health, clock=clock)
    p1.mark_failure("rate_limit", clock.now, health)

    # 主池冷却中，降级到备池
    selected = pool.select()
    assert selected.config.name == "f1"
    assert pool.is_degraded() is True


def test_account_pool_recover_after_cooldown():
    """冷却期到期 → 自动恢复可用"""
    cfg = AccountConfig(name="a1", provider="anthropic", model="m1")
    account = Account(cfg, success_window=5)
    health = PoolHealthConfig(cooldown_429=600.0)
    clock = FakeClock(1000.0)

    pool = AccountPool([account], health=health, clock=clock)
    account.mark_failure("rate_limit", clock.now, health)
    assert account.state is AccountState.COOLING

    # 冷却期到期
    clock.advance(600.0)
    selected = pool.select()  # select 触发 refresh
    assert selected is not None
    assert selected.state is AccountState.ACTIVE


def test_account_pool_exclude():
    """排除已尝试的账号（失败重试时换下一个账号）"""
    cfg1 = AccountConfig(name="a1", provider="anthropic", model="m1")
    cfg2 = AccountConfig(name="a2", provider="anthropic", model="m1")
    a1 = Account(cfg1, success_window=5)
    a2 = Account(cfg2, success_window=5)

    pool = AccountPool([a1, a2], rng=FakeRandom([0.1]))
    selected = pool.select(exclude={"a1"})
    assert selected.config.name == "a2"


def test_account_pool_no_available():
    """全部账号冷却/禁用 → select 返回 None"""
    cfg = AccountConfig(name="a1", provider="anthropic", model="m1")
    account = Account(cfg, success_window=5)
    health = PoolHealthConfig(cooldown_429=600.0)
    clock = FakeClock(1000.0)

    pool = AccountPool([account], health=health, clock=clock)
    account.mark_failure("rate_limit", clock.now, health)

    selected = pool.select()
    assert selected is None
    assert pool.has_available() is False


def test_resolve_env_value():
    """env:VAR_NAME 从环境变量读取"""
    os.environ["TEST_KEY"] = "secret123"
    assert resolve_env_value("env:TEST_KEY") == "secret123"
    assert resolve_env_value("plain") == "plain"
    assert resolve_env_value("env:NOT_SET") == ""


def test_parse_account_with_defaults():
    """账号条目缺字段时继承 defaults"""
    raw = {"name": "a1", "model": "m1"}
    defaults = {"provider": "anthropic", "api_key": "key123", "base_url": "https://api"}
    cfg = _parse_account(raw, "primary", 0, defaults)
    assert cfg is not None
    assert cfg.name == "a1"
    assert cfg.provider == "anthropic"
    assert cfg.api_key == "key123"
    assert cfg.model == "m1"
    assert cfg.base_url == "https://api"


def test_parse_account_missing_key_and_model():
    """缺 api_key 和 model 时跳过该账号"""
    raw = {"name": "a1"}
    cfg = _parse_account(raw, "primary", 0, {})
    assert cfg is None


def test_account_pool_from_config():
    """从配置字典构造账号池"""
    raw = {
        "primary": [
            {"name": "p1", "provider": "anthropic", "api_key": "k1", "model": "m1"},
            {"name": "p2", "provider": "anthropic", "api_key": "k2", "model": "m1"},
        ],
        "fallback": [
            {"name": "f1", "provider": "anthropic", "api_key": "k3", "model": "m2"},
        ],
        "health": {
            "cooldown_429": 300.0,
            "cooldown_quota": 3600.0,
        },
    }
    pool = AccountPool.from_config(raw, clock=FakeClock())
    assert len(pool._primary) == 2
    assert len(pool._fallback) == 1
    assert pool.health.cooldown_429 == 300.0
    assert pool.health.cooldown_quota == 3600.0


def test_load_account_pool_config_from_dict():
    """从字典加载账号池配置"""
    raw = {"primary": [{"name": "a1", "provider": "anthropic", "api_key": "k1", "model": "m1"}]}
    result = load_account_pool_config(raw)
    assert result is not None
    assert "primary" in result


def test_load_account_pool_config_from_env():
    """从环境变量加载账号池配置（整份 JSON）"""
    os.environ["AI_ACCOUNT_POOL_JSON"] = '{"primary": [{"name": "a1", "provider": "anthropic", "api_key": "k1", "model": "m1"}]}'
    result = load_account_pool_config(None)
    assert result is not None
    assert "primary" in result


def test_account_pool_stats():
    """账号池统计快照"""
    cfg1 = AccountConfig(name="a1", provider="anthropic", model="m1", pool="primary")
    cfg2 = AccountConfig(name="a2", provider="anthropic", model="m2", pool="fallback")
    a1 = Account(cfg1, success_window=5)
    a2 = Account(cfg2, success_window=5)
    health = PoolHealthConfig()
    clock = FakeClock(1000.0)

    pool = AccountPool([a1], fallback=[a2], health=health, clock=clock)
    a1.mark_failure("rate_limit", clock.now, health)

    stats = pool.stats()
    assert stats["primary_total"] == 1
    assert stats["fallback_total"] == 1
    assert stats["usable"] == 1  # a2 仍可用
    assert stats["degraded"] is True
    assert len(stats["accounts"]) == 2


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
