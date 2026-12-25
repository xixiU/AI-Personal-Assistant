"""
防回归：多仓库下"问题点名某版本客户端"必须落到对应客户端仓库，不能静默落到配置第一个仓库。

=== 现场 bug ===
飞书群问"3.5.5 客户端,输入案号本地开庭,会通过什么接口创建排期?"，RAG 判不足降级到
代码排查后，模型 list_refs(pattern=3.5.5) / search_code(ref=origin/dev-4.3.6) 全部打在
配置第一个仓库 ts-service（后端）上，搜出来的是后端代码。

=== 根因 ===
1. 所有 git 工具没有 repo 参数，只作用于进程级"当前活跃仓库"，初始值是配置第一项；
2. 换仓库只能靠模型自发先调 switch_repo，提示词没有这条首步规则 -> 有时对有时错；
3. 活跃仓库是单例上的共享可变状态，并发请求会互相串仓库。

=== 复现步骤（修复前必现）===
1. 配置多仓库：第一个 ts-service（后端），另有 icourt5.2（描述含"也叫3.5.5客户端"）
2. 提问含"3.5.5 客户端"，模型第一轮直接 search_code(query=本地开庭)，不带任何仓库信息
3. 修复前：工具作用在 ts-service；修复后：代码预路由到 icourt5.2，且用它自己的默认分支

=== 回归关注点 ===
1. 多仓库下不得出现"没指定 repo 就静默用第一个仓库"
2. 仓库作用域只能是每次请求的局部值，禁止挂回 provider / RepoManager（单例并发串仓库）
3. 没有 aliases 键的旧 config.yaml 仍要靠描述里的"也叫/常说"路由（默认 ∪ 配置追加）
"""

import sys
import types
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

try:
    import anthropic  # noqa: F401
except ImportError:
    sys.modules["anthropic"] = MagicMock()
    sys.modules["anthropic.types"] = MagicMock()

# tools/__init__.py 会 import operations_commands -> paramiko；未安装时挂桩（import 前必须就位）
try:
    import paramiko  # noqa: F401
except ImportError:
    _stub = types.ModuleType("paramiko")
    _stub.__getattr__ = lambda _attr: MagicMock()  # type: ignore[attr-defined]
    sys.modules["paramiko"] = _stub

from ai_assistant.core.models import Content, Message
from ai_assistant.providers.anthropic_provider import AnthropicProvider
from ai_assistant.tools.repo_manager import RepoManager

QUESTION = "3.5.5 客户端,输入案号本地开庭,会通过什么接口创建排期?"


def _names(mgr):
    # 只用新旧代码都有的接口，红灯才是"行为缺失"而不是"方法不存在"
    return [r["name"] for r in mgr.list_repos()]


def _git(mgr, name):
    return mgr._repos[name]


def _repo_cfg(tmp_path, name, ref, desc, **extra):
    path = tmp_path / name
    (path / ".git").mkdir(parents=True)  # GitTools 只校验 .git 目录存在
    return SimpleNamespace(name=name, repo_path=str(path), default_ref=ref, description=desc, **extra)


@pytest.fixture
def manager(tmp_path):
    """现场配置的缩影：后端排第一，客户端描述里写着"也叫3.5.5客户端"（旧配置，无 aliases 键）"""
    mgr = RepoManager([
        _repo_cfg(tmp_path, "ts-service", "origin/dev-4.3.6", "后端。没有指定背景时均指本工程"),
        _repo_cfg(tmp_path, "icourt5.2", "origin/dev", "windows客户端,也叫3.5.5客户端,庭审桌面应用入口"),
        _repo_cfg(tmp_path, "meet", "origin/master", "会议服务，常说meet或meet-secretary"),
    ])
    for name in _names(mgr):
        git = _git(mgr, name)
        git.search_code = MagicMock(return_value={"success": True, "matches": [], "from": name})
    return mgr


def _provider(manager):
    p = AnthropicProvider(model="claude-sonnet-5-5", api_key="k", base_url="https://api.anthropic.com")
    p.repo_manager = manager
    p.git_tools = manager.current  # 与 set_repo_manager 一致：默认指向配置第一个仓库
    p.git_tools_enabled = True
    p.doc_manager = None
    p.branch_hint = ""
    p.timeout_mode = "rounds"
    p.max_rounds = 3
    return p


def _msgs(text):
    return [Message(role="user", content=[Content(type="text", data=text)], timestamp=None)]


def _resp(blocks, stop):
    r = MagicMock()
    r.stop_reason = stop
    r.content = blocks
    r.usage.input_tokens = 1
    r.usage.output_tokens = 1
    return r


def _run(provider, text, tool_input):
    """真实 _send_with_context_agentic：第 1 轮模型发一次 search_code，第 2 轮收尾"""
    tool_use = SimpleNamespace(type="tool_use", id="t1", name="search_code", input=tool_input)
    call = MagicMock(side_effect=[
        (_resp([tool_use], "tool_use"), None),
        (_resp([SimpleNamespace(type="text", text="结论")], "end_turn"), None),
    ])
    with patch.object(provider, "_call_with_retry", call):
        provider._send_with_context_agentic(_msgs(text), "", "s1")
    return call


def test_client_question_routes_to_client_repo_not_first_repo(manager):
    """核心：模型没带 repo，代码也要把"3.5.5 客户端"定位到 icourt5.2 并用它自己的默认分支"""
    provider = _provider(manager)
    call = _run(provider, QUESTION, {"query": "本地开庭"})

    _git(manager, "icourt5.2").search_code.assert_called_once()
    assert _git(manager, "icourt5.2").search_code.call_args.kwargs["ref"] is None  # 仓库内缺省 -> 自己的 default_ref
    _git(manager, "ts-service").search_code.assert_not_called()
    _git(manager, "meet").search_code.assert_not_called()

    first = call.call_args_list[0].kwargs
    assert "【系统已按问题定位仓库】本次问题指向仓库 icourt5.2（默认分支 origin/dev）" in str(first["system"])
    for tool in first["tools"]:
        assert "repo" in tool["input_schema"]["required"], tool["name"]
        assert tool["input_schema"]["properties"]["repo"]["enum"] == _names(manager)
    # 结果回给模型时带实际仓库名
    assert "[当前仓库: icourt5.2]" in str(call.call_args_list[1].kwargs["messages"])
    # 路由结果不得残留在单例上
    assert provider.git_tools is _git(manager, "ts-service")


def test_no_route_and_no_repo_is_rejected_not_defaulted(manager):
    """没命中任何仓库、模型也没带 repo：明确报错，不静默落到第一个仓库；带了 repo 则用指定的"""
    provider = _provider(manager)
    call = _run(provider, "这个接口怎么创建排期?", {"query": "排期"})
    for name in _names(manager):
        _git(manager, name).search_code.assert_not_called()
    assert "missing_repo" in str(call.call_args_list[1].kwargs["messages"])

    call = _run(provider, "这个接口怎么创建排期?", {"query": "排期", "repo": "meet"})
    _git(manager, "meet").search_code.assert_called_once()
    _git(manager, "ts-service").search_code.assert_not_called()


def test_old_config_without_aliases_still_routes_and_aliases_extend(tmp_path):
    """旧配置（无 aliases 键）靠描述派生别名；配置 aliases 是追加而不是覆盖；有歧义不路由"""
    old = RepoManager([
        _repo_cfg(tmp_path, "ts-service", "origin/dev", "后端"),
        _repo_cfg(tmp_path, "icourt5.2", "origin/dev", "windows客户端,也叫3.5.5客户端"),
    ])
    assert old.route("3.5.5 客户端本地开庭怎么建排期") == "icourt5.2"
    assert old.route("13.5.5 客户端怎么建排期") is None  # 版本号要有边界
    assert old.route("你好") is None

    cfg = RepoManager([
        _repo_cfg(tmp_path, "a", "origin/dev", "后端", aliases=["老后端"]),
        _repo_cfg(tmp_path, "b", "origin/dev", "客户端，也叫3.5.5客户端", aliases=["桌面端"]),
    ])
    assert cfg.route("老后端的接口") == "a"
    assert cfg.route("桌面端 3.5.5客户端 怎么建排期") == "b"      # 描述派生的别名没被覆盖
    assert cfg.route("老后端和桌面端有什么区别") is None          # 命中两个仓库：交给模型
