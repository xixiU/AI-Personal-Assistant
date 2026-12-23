"""
1. 主模型熔断
   原 bug：ai.primary.model 被注释，回落到默认 gpt-4-vision-preview，发往 Anthropic 网关必报 5xx；
   每条消息都先等主模型失败再回退二级模型。
   复现：primary 段不配 model，连续发消息，日志每条都有 fallback_from=gpt-4-vision-preview。
   约束：连续失败达阈值后冷却期内不再调用主模型；主模型成功即清零。
2. search_code 防护
   原 bug：PCRE 探测对整个暂存区跑 (?i)\\d(?:x)*?，大仓库 10 秒超时且不缓存，每次搜索白等；
   超时只抛原始异常，AI 不知道要缩小范围。
   约束：过宽正则被拒并带 notice；普通关键词走 -F；超时返回明确 notice。
"""

import subprocess
import sys
import time
import types
from unittest.mock import MagicMock, Mock

import pytest

try:
    import anthropic  # noqa: F401
except ImportError:
    sys.modules['anthropic'] = MagicMock()
    sys.modules['anthropic.types'] = MagicMock()

import ai_assistant.providers.anthropic_provider as ap  # noqa: E402
from ai_assistant.providers.anthropic_provider import AnthropicProvider  # noqa: E402


@pytest.fixture
def git_tools_cls(monkeypatch):
    """
    延迟导入 GitTools。

    防回归：不要在文件顶层导入 GitTools，也不要在顶层往 sys.modules 塞 paramiko 桩。
    顶层导入会连带 tools/__init__ -> paramiko，未安装时收集用例阶段就报错；
    顶层桩会污染全局 sys.modules，影响其他用例文件。这里只在本 fixture 内临时注入，结束后自动还原。
    """
    try:
        import paramiko  # noqa: F401
    except ImportError:
        stub = types.ModuleType("paramiko")
        stub.__getattr__ = lambda _attr: Mock()  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "paramiko", stub)
    from ai_assistant.tools.git_tools import GitTools
    return GitTools


@pytest.fixture
def real_exc(monkeypatch):
    names = ("APITimeoutError", "APIConnectionError", "APIStatusError")
    for name in names:
        exc = getattr(ap.anthropic, name, None)
        if not (isinstance(exc, type) and issubclass(exc, BaseException)):
            monkeypatch.setattr(ap.anthropic, name, type(name, (Exception,), {}), raising=False)
    return types.SimpleNamespace(**{n: getattr(ap.anthropic, n) for n in names})


def _make_timeout(exc_cls):
    try:
        return exc_cls(request=MagicMock())
    except TypeError:
        return exc_cls("timeout")


def _msgs():
    """
    合法的最小 messages。

    防回归：不要再传 messages=[]。回退前 audit_api_messages 会把空数组判为非法，
    直接拦截、不调用二级模型（anthropic_provider._call_secondary_fallback 的自检），
    熔断/回退类用例会因此误失败。每次返回新列表，避免被原地改写后串用。
    """
    return [{"role": "user", "content": "你好"}]


def _provider():
    p = AnthropicProvider(
        model="primary-model", api_key="test-key", base_url="https://gateway.example", timeout=90,
        secondary_config={"model": "secondary-model", "base_url": "https://sec.example", "timeout": 30},
    )
    p.client = MagicMock(name="primary_client")
    p.secondary_client = MagicMock(name="secondary_client")
    return p


def test_circuit_opens_after_consecutive_primary_failures(real_exc):
    p = _provider()
    p._cb_threshold = 2
    p.client.messages.create.side_effect = _make_timeout(real_exc.APITimeoutError)
    sec_create = p.secondary_client.with_options.return_value.messages.create
    sec_create.return_value = MagicMock(stop_reason="end_turn")

    for _ in range(2):
        resp, err = p._call_with_retry(mode="rag", model="primary-model", messages=_msgs())
        assert err is None
    # 新逻辑：timeout 直接切二级模型，主模型只调 1 次（不重试）
    # 2 个请求，主模型各调 1 次 = 2 次
    assert p.client.messages.create.call_count == 2
    # 二级模型各调 1 次 = 2 次
    assert sec_create.call_count == 2
    assert p._primary_circuit_open()

    resp, err = p._call_with_retry(mode="rag", model="primary-model", messages=_msgs())
    assert err is None
    # 熔断期主模型不再被调用，直接走二级模型
    assert p.client.messages.create.call_count == 2
    assert sec_create.call_count == 3
    assert sec_create.call_args.kwargs["model"] == "secondary-model"
    assert p.model == "primary-model"


def test_fallback_skipped_when_messages_empty(real_exc):
    """自检兜底：messages 为空时回退请求必被上游 400，必须不调二级模型并返回错误。"""
    p = _provider()
    p.client.messages.create.side_effect = _make_timeout(real_exc.APITimeoutError)
    sec_create = p.secondary_client.with_options.return_value.messages.create
    sec_create.return_value = MagicMock(stop_reason="end_turn")

    resp, err = p._call_with_retry(mode="rag", model="primary-model", messages=[])

    assert err is not None
    assert sec_create.call_count == 0


def test_primary_success_resets_circuit(real_exc):
    p = _provider()
    p._cb_failures = 2
    p.client.messages.create.return_value = MagicMock(stop_reason="end_turn")
    resp, err = p._call_with_retry(mode="rag", model="primary-model", messages=_msgs())
    assert err is None and p._cb_failures == 0 and not p._primary_circuit_open()


def _open_circuit_with_refusal(p, *responses):
    p._cb_failures = p._cb_threshold
    p._cb_open_until = time.time() + 60
    p._truncate_doc_context = MagicMock(return_value="DOC-A")
    sec_create = p.secondary_client.with_options.return_value.messages.create
    sec_create.side_effect = list(responses)
    return sec_create


def _refusal():
    r = MagicMock(stop_reason="refusal")
    r.usage.input_tokens = 999
    return r


def test_circuit_secondary_refusal_truncates_doc_and_retries_once(real_exc):
    """防回归：熔断期二级模型 refusal 也要截断文档重试（曾直接 return 跳过检查）。"""
    p = _provider()
    ok = MagicMock(stop_reason="end_turn")
    sec_create = _open_circuit_with_refusal(p, _refusal(), ok)
    full_doc = "DOC-A\nDOC-B\nDOC-C"

    resp, err = p._call_with_retry(
        mode="rag", doc_context=full_doc, model="primary-model",
        system=f"SYS {full_doc}", messages=_msgs())

    assert err is None and resp is ok
    assert sec_create.call_count == 2
    assert p.client.messages.create.call_count == 0
    assert sec_create.call_args_list[1].kwargs["system"] == "SYS DOC-A"
    p._truncate_doc_context.assert_called_once_with(full_doc, max_docs=2)


def test_circuit_secondary_refusal_retried_at_most_once(real_exc):
    p = _provider()
    second = _refusal()
    sec_create = _open_circuit_with_refusal(p, _refusal(), second)

    resp, err = p._call_with_retry(
        mode="rag", doc_context="DOC-A\nDOC-B\nDOC-C", model="primary-model",
        system="SYS DOC-A\nDOC-B\nDOC-C", messages=_msgs())

    # 重试后仍 refusal：返回 error_result，metadata 区分 primary_error 与 secondary_error
    assert resp is None and err is not None
    error_msg, meta = err
    assert meta["error"] == "refusal"
    assert "primary_error" in meta and "secondary_error" in meta
    assert sec_create.call_count == 2
    p._truncate_doc_context.assert_called_once()


@pytest.fixture
def repo(tmp_path, monkeypatch, git_tools_cls):
    GitTools = git_tools_cls

    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q", ".")
    (tmp_path / "CourtService.java").write_text("class CourtService {\n  getCourtInfo() {}\n}\n", encoding="utf-8")
    git("add", "-A")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
    monkeypatch.setattr(GitTools, "_pcre_supported", None)
    return GitTools(str(tmp_path), default_ref="HEAD")


def test_overly_broad_regex_rejected_with_notice(repo):
    r = repo.search_code(r"(?i)\d(?:x)*?")
    assert r["error"] == "invalid_query" and r["results"] == [] and r["notice"]


def test_plain_keyword_uses_fixed_string(repo):
    r = repo.search_code("getCourtInfo")
    assert r["strategy"] == "fixed"
    assert [x["line"] for x in r["results"]] == [2]


def test_chinese_regex_not_rejected(git_tools_cls):
    assert git_tools_cls._check_query("资.训") is None


def test_timeout_returns_actionable_notice(repo, monkeypatch):
    def boom(*a, **k):
        raise subprocess.TimeoutExpired(cmd="git grep", timeout=30)
    monkeypatch.setattr(repo, "_grep_with_fallback", boom)
    r = repo.search_code("getCourtInfo")
    assert r["error"] == "search_timeout" and "path_filter" in r["notice"]


def test_pcre_probe_is_cached_even_on_timeout(repo, monkeypatch):
    def boom(*a, **k):
        raise subprocess.TimeoutExpired(cmd="git grep", timeout=5)
    monkeypatch.setattr(repo, "_run_git_command", boom)
    assert repo._pcre_available() is False
    assert type(repo)._pcre_supported is False
