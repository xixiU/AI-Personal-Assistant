import os
import tempfile
import yaml
from ai_assistant.core.config import Config


def test_load_config_from_file():
    # 创建临时配置文件
    config_data = {
        "trigger": {"keyword": "【test】"},
        "context": {"max_messages": 5},
        "ai": {
            "primary": {
                "provider": "openai",
                "base_url": "http://localhost:8000"
            }
        }
    }

    with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml', delete=False) as f:
        yaml.dump(config_data, f)
        temp_path = f.name

    try:
        config = Config.load(temp_path)
        assert config.trigger_keyword == "【test】"
        assert config.context_max_messages == 5
        assert config.ai_primary_provider == "openai"
    finally:
        os.unlink(temp_path)


def test_config_default_values():
    config = Config()
    assert config.trigger_keyword == "【ai】"
    assert config.context_max_messages == 10
    assert config.reply_mode == "clipboard"
    assert config.ai_secondary_disable_thinking is True


def test_secondary_disable_thinking_default_true_for_old_config():
    """config.yaml 被 gitignore：旧配置不写 disable_thinking 也必须默认生效。"""
    def _load(secondary):
        with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml', delete=False) as f:
            yaml.safe_dump({"ai": {"secondary": secondary}}, f)
            path = f.name
        try:
            return Config.load(path)
        finally:
            os.unlink(path)

    assert _load({"model": "deepseek-flash"}).ai_secondary_disable_thinking is True
    assert _load({"model": "deepseek-flash", "disable_thinking": False}).ai_secondary_disable_thinking is False
