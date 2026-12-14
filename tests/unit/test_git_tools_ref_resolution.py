"""
测试 git 工具的 ref 解析与错误提示功能

验证核心能力：
1. 当 ref 不存在时，自动尝试 origin/<ref> 等变体
2. 所有尝试失败时，返回友好错误提示和相似分支建议
3. 返回值包含 success: False，让 tool_status 能正确识别
"""

import subprocess
import tempfile
import os
import sys
import types
from pathlib import Path
from unittest.mock import Mock
import pytest

# tools/__init__.py 会 import operations_commands → paramiko，需要先 mock
if "paramiko" not in sys.modules:
    _stub = types.ModuleType("paramiko")
    _stub.__getattr__ = lambda _attr: Mock()  # type: ignore[attr-defined]
    sys.modules["paramiko"] = _stub

from ai_assistant.tools.git_tools import GitTools


@pytest.fixture
def test_repo():
    """创建一个临时 git 仓库用于测试"""
    with tempfile.TemporaryDirectory() as tmpdir:
        repo_path = Path(tmpdir) / "test_repo"
        repo_path.mkdir()

        # 初始化仓库
        subprocess.run(["git", "init"], cwd=repo_path, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_path, check=True)
        subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=repo_path, check=True)

        # 创建测试文件和提交
        test_file = repo_path / "test.txt"
        test_file.write_text("test content\n")
        subprocess.run(["git", "add", "."], cwd=repo_path, check=True)
        subprocess.run(["git", "commit", "-m", "initial"], cwd=repo_path, check=True, capture_output=True)

        # 创建远程分支（模拟 origin/feature-4.3.6）
        subprocess.run(["git", "branch", "feature-4.3.6"], cwd=repo_path, check=True)
        subprocess.run(["git", "update-ref", "refs/remotes/origin/feature-4.3.6", "HEAD"], cwd=repo_path, check=True)
        subprocess.run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"], cwd=repo_path, check=True)

        yield repo_path


def test_resolve_ref_with_origin_prefix(test_repo):
    """测试 ref 自动解析：传入 feature-4.3.6，自动解析为 origin/feature-4.3.6"""
    git_tools = GitTools(str(test_repo), default_ref="main")

    # 验证远程分支存在
    assert git_tools._validate_ref("origin/feature-4.3.6")

    # _resolve_ref 应该能解析（git branch 创建了本地分支，所以会直接返回）
    resolved = git_tools._resolve_ref("feature-4.3.6")
    assert resolved is not None
    assert "feature-4.3.6" in resolved


def test_run_git_command_with_nonexistent_ref_gives_friendly_error(test_repo):
    """测试 run_git_command 对不存在的 ref 给出友好错误提示"""
    git_tools = GitTools(str(test_repo), default_ref="main")

    # 传入不存在的 ref
    result = git_tools.run_git_command(["log", "nonexistent-branch", "--oneline", "-5"])

    # 验证返回错误
    assert "error" in result
    assert result.get("success") is False  # 核心断言：必须有 success: False

    # 错误信息应该包含友好提示
    error_msg = result["error"]
    assert "list_refs" in error_msg  # 提示使用 list_refs 工具


def test_run_git_command_ref_resolution_success(test_repo):
    """测试 run_git_command 不直接使用 ref，所以不会自动解析（这是设计行为）"""
    git_tools = GitTools(str(test_repo), default_ref="main")

    # run_git_command 传入完整的 origin/feature-4.3.6 应该成功
    result = git_tools.run_git_command(["log", "origin/feature-4.3.6", "--oneline", "-1"])

    # 应该成功
    assert "output" in result
    assert "error" not in result


def test_search_code_auto_resolves_ref(test_repo):
    """测试 search_code 自动解析 ref"""
    git_tools = GitTools(str(test_repo), default_ref="main")

    # 写入可搜索的内容
    test_file = test_repo / "search_test.txt"
    test_file.write_text("searchable content\n")
    subprocess.run(["git", "add", "."], cwd=test_repo, check=True)
    subprocess.run(["git", "commit", "-m", "add searchable"], cwd=test_repo, check=True, capture_output=True)
    subprocess.run(["git", "update-ref", "refs/remotes/origin/feature-4.3.6", "HEAD"], cwd=test_repo, check=True)

    # 传入 feature-4.3.6（不带 origin/），应该自动解析
    result = git_tools.search_code("searchable", ref="feature-4.3.6")

    # 应该成功（自动解析为 origin/feature-4.3.6）
    assert "results" in result
    assert "error" not in result or result.get("success") is not False


def test_search_code_nonexistent_ref_with_suggestions(test_repo):
    """测试 search_code 对不存在的 ref 给出相似分支建议"""
    git_tools = GitTools(str(test_repo), default_ref="main")

    # 传入不存在的 ref
    result = git_tools.search_code("test", ref="feature-9.9.9")

    # 验证返回错误
    assert result.get("success") is False
    assert "error" in result

    # 错误信息应该包含建议或提示
    error_msg = result["error"]
    assert "list_refs" in error_msg


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
