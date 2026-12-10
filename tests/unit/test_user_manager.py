"""
UserManager 单元测试

测试用户管理器的核心能力（工具方法）
"""

import pytest
from src.ai_assistant.core.user_manager import UserManager


class TestUserManager:
    """UserManager 测试类"""

    def test_generate_random_password_default_length(self):
        """测试生成随机密码（默认 8 位）"""
        password = UserManager.generate_random_password()
        assert len(password) == 8
        # 验证只包含字母和数字
        assert password.isalnum()

    def test_generate_random_password_custom_length(self):
        """测试生成随机密码（自定义长度）"""
        password = UserManager.generate_random_password(12)
        assert len(password) == 12
        assert password.isalnum()

    def test_generate_random_password_uniqueness(self):
        """测试生成的密码具有唯一性"""
        passwords = [UserManager.generate_random_password() for _ in range(100)]
        # 100 个密码应该都不相同
        assert len(set(passwords)) == 100
