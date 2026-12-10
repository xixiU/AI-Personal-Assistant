"""
文档工具（飞书知识库文档只读读取）

从本地缓存的飞书文档中读取内容。文档路径匹配逻辑：
- 精确匹配：doc.get("path") == path
- 标题匹配：doc.get("title") == path
- 前缀匹配：doc.get("path", "").startswith(path + "/")（子目录）

返回文档的标题和内容（从缓存文件读取）。
"""

import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from loguru import logger

# 与 FeishuDocManager._load_all_local_docs 的扩展名白名单保持一致
DOC_EXTENSIONS = ('.txt', '.md', '.sql', '.json', '.yaml', '.yml', '.csv')


class DocTools:
    """文档只读工具集（从 feishu_docs 缓存中读取）"""

    def __init__(self, cache_dir: str):
        """
        Args:
            cache_dir: feishu_docs 缓存目录（如 "./data/feishu_docs"）
        """
        self._cache_dir = Path(cache_dir)

    @property
    def has_cache(self) -> bool:
        """缓存目录是否存在"""
        return self._cache_dir.exists()

    def _find_doc(self, path: str) -> Optional[Dict[str, Any]]:
        """
        根据路径查找文档（从缓存中）

        Args:
            path: 文档路径（如 "4.dt部署常见问题" 或 "一张网部署文档/4.dt部署常见问题"）

        Returns:
            文档字典 {"title", "path", "content"}，未找到返回 None
        """
        if not self.has_cache:
            return None

        path = path.strip()
        if not path:
            return None

        # 遍历缓存目录查找匹配的文档
        for cache_path in self._cache_dir.rglob("metadata.json"):
            try:
                with open(cache_path, "r", encoding="utf-8") as f:
                    metadata = json.load(f)

                for doc_info in metadata.get("documents", []):
                    doc_path = doc_info.get("path", "")
                    doc_title = doc_info.get("title", "")

                    # 精确匹配 path 或 title
                    if doc_path == path or doc_title == path:
                        # 读取内容文件
                        content_file = cache_path.parent / doc_info.get("filename", "")
                        if content_file.exists():
                            try:
                                content = content_file.read_text(encoding="utf-8")
                                return {
                                    "title": doc_title,
                                    "path": doc_path,
                                    "content": content,
                                }
                            except Exception as e:
                                logger.warning(f"读取文档内容失败: {content_file}, error={e}")
                                continue
                    # 前缀匹配（子目录场景）
                    elif doc_path.startswith(path + "/"):
                        content_file = cache_path.parent / doc_info.get("filename", "")
                        if content_file.exists():
                            try:
                                content = content_file.read_text(encoding="utf-8")
                                return {
                                    "title": doc_title,
                                    "path": doc_path,
                                    "content": content,
                                }
                            except Exception as e:
                                logger.warning(f"读取文档内容失败: {content_file}, error={e}")
                                continue
            except Exception as e:
                logger.warning(f"读取缓存元数据失败: {cache_path}, error={e}")
                continue

        return None

    def read_document(self, path: str) -> Dict[str, Any]:
        """
        读取文档内容

        Args:
            path: 文档路径（文档标题或完整路径）

        Returns:
            文档内容字典
        """
        if not path or not isinstance(path, str):
            return {"error": "path 不能为空"}

        path = path.strip()
        if not path:
            return {"error": "path 不能为空"}

        # 检查缓存
        if not self.has_cache:
            logger.info(f"文档缓存不存在: {self._cache_dir}")
            return {"error": f"文档缓存不存在: {self._cache_dir}"}

        doc = self._find_doc(path)
        if doc is None:
            logger.info(f"未找到文档: path={path}")
            return {"error": f"未找到文档: {path}"}

        content = doc.get("content", "")
        content_len = len(content)

        # 内容太长时截断（与 log_tools 保持一致）
        MAX_CONTENT_CHARS = 20000
        if content_len > MAX_CONTENT_CHARS:
            truncated_content = content[:MAX_CONTENT_CHARS]
            logger.info(
                f"文档内容超长，已截断: title={doc['title']}, "
                f"original={content_len}, truncated={MAX_CONTENT_CHARS}"
            )
            return {
                "title": doc["title"],
                "path": doc["path"],
                "content": truncated_content,
                "truncated": True,
                "original_size": content_len,
                "hint": f"内容过长（{content_len}字符），已截断为前 {MAX_CONTENT_CHARS} 字符",
            }

        logger.info(
            f"文档读取成功: title={doc['title']}, path={doc['path']}, size={content_len}"
        )
        return {
            "title": doc["title"],
            "path": doc["path"],
            "content": content,
        }

    def list_documents(self) -> Dict[str, Any]:
        """
        列出所有已缓存的文档

        Returns:
            文档列表
        """
        if not self.has_cache:
            return {"error": f"文档缓存不存在: {self._cache_dir}", "documents": []}

        docs = []
        for cache_path in self._cache_dir.rglob("metadata.json"):
            try:
                with open(cache_path, "r", encoding="utf-8") as f:
                    metadata = json.load(f)

                for doc_info in metadata.get("documents", []):
                    docs.append({
                        "title": doc_info.get("title", ""),
                        "path": doc_info.get("path", ""),
                        "token": doc_info.get("token", ""),
                    })
            except Exception as e:
                logger.warning(f"读取缓存元数据失败: {cache_path}, error={e}")

        logger.info(f"列出文档: total={len(docs)}")
        return {"documents": docs, "total": len(docs)}

    @staticmethod
    def _log_call(tool_name: str, args: Dict[str, Any], result: Dict[str, Any], elapsed: float) -> None:
        """记录工具调用（不记敏感路径）"""
        parts = [f"tool={tool_name}"]
        if "error" in result:
            parts.append("error=1")
        else:
            if "content" in result:
                content = result.get("content") or ""
                parts.append(f"chars={len(content)}")
            if "truncated" in result:
                parts.append("truncated=1")
        parts.append(f"elapsed_ms={int(elapsed * 1000)}")
        logger.info("文档工具调用: " + ", ".join(parts))

    def execute(self, tool_name: str, tool_input: Any) -> Dict[str, Any]:
        """
        工具分发入口

        Args:
            tool_name: "read_document" 或 "list_documents"
            tool_input: 模型给的参数

        Returns:
            工具结果字典
        """
        started = time.monotonic()
        args = tool_input if isinstance(tool_input, dict) else {}

        try:
            if tool_name == "read_document":
                result = self.read_document(args.get("path"))
            elif tool_name == "list_documents":
                result = self.list_documents()
            else:
                result = {"error": f"未知文档工具: {tool_name}"}
        except Exception as e:
            logger.warning(f"文档工具 {tool_name} 执行异常: {type(e).__name__}")
            result = {"error": f"文档工具执行失败: {type(e).__name__}"}

        self._log_call(tool_name, args, result, time.monotonic() - started)
        return result


# Anthropic tool schema 定义（供 Provider 调用）
DOC_TOOL_NAMES = frozenset({"read_document", "list_documents"})

DOC_TOOLS_SCHEMA = [
    {
        "name": "read_document",
        "description": "按飞书文档路径读取文档内容。可用于读取知识库中的文档，获取配置说明、操作步骤等信息。路径格式如'4.dt部署常见问题'或'一张网部署文档/4.dt部署常见问题'。如果文档内容很长，会自动截断并返回说明。",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "文档路径（文档标题或完整路径）。支持：精确匹配（'4.dt部署常见问题'）、前缀匹配（'一张网部署文档' 会返回该目录下所有文档）"
                }
            },
            "required": ["path"]
        }
    },
    {
        "name": "list_documents",
        "description": "列出所有已缓存的飞书文档。当不确定文档名称时，先调用此工具了解有哪些文档可用。",
        "input_schema": {"type": "object", "properties": {}}
    },
]
