"""
关键词提取结果短时缓存：同一问题（仅空白不同）第二次提取命中缓存，不再调用 LLM
"""
import importlib
import sys
import types
from unittest.mock import Mock

from ai_assistant.core.ai_provider import KeywordExtractionResult


def _import_doc_manager(monkeypatch):
    """feishu_doc_manager 依赖 jieba/chromadb（本地环境不一定装），桩掉检索引擎后导入。

    monkeypatch 在测试结束后会还原 sys.modules，不污染其他测试。
    """
    stub = types.ModuleType("ai_assistant.core.hybrid_search")
    stub.HybridSearchEngine = Mock()
    monkeypatch.setitem(sys.modules, "ai_assistant.core.hybrid_search", stub)
    monkeypatch.delitem(sys.modules, "ai_assistant.core.feishu_doc_manager", raising=False)
    module = importlib.import_module("ai_assistant.core.feishu_doc_manager")
    monkeypatch.setitem(sys.modules, "ai_assistant.core.feishu_doc_manager", module)
    return module


def test_cache_hit_skips_llm(monkeypatch):
    module = _import_doc_manager(monkeypatch)
    manager = module.FeishuDocManager.__new__(module.FeishuDocManager)
    manager._keyword_extractor = None
    manager._keyword_cache = module.KeywordResultCache(ttl_seconds=1800)
    provider = Mock()
    provider.extract_keywords = Mock(
        return_value=KeywordExtractionResult(keywords=["nginx", "502"], is_generic_tech=False)
    )
    manager._ai_provider = provider

    first = manager._extract_keywords("nginx 报 502 怎么办")
    first.keywords.append("被调用方改动")  # 返回副本，改动不能污染缓存
    second = manager._extract_keywords("  nginx 报   502 怎么办\n")

    assert provider.extract_keywords.call_count == 1
    assert second.keywords == ["nginx", "502"]
    assert second.is_generic_tech is False
