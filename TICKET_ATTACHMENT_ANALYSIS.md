# 工单附件未保存问题分析报告

## 问题现象

用户提问带图片，但转工单时附件信息为空：
```
DEBUG - 工单附件信息: record_id=xxx, images=[], log_files=[]
```

## 根本原因

根据代码分析（`main.py:1040`）：

> **chat_history 的 jsonl record 结构里压根不存附件**

当前架构设计：
1. 图片和日志文件仅在引用回查时获取（`_collect_quoted_attachments()`）
2. 对话历史只保存文本问答，不保存附件路径
3. `ChatHistoryManager.save()` 方法的 `metadata` 字段未包含附件信息

## 相关代码位置

### 1. 对话历史保存
- 文件：`src/ai_assistant/core/chat_history.py`
- 方法：`ChatHistoryManager.save()`
- 当前参数：
  ```python
  def save(
      session_id, query, answer, 
      latency_ms, source, metadata,
      context_key, chain_info,
      user_id, user_name, message_id
  )
  ```
- **缺少**：`images` 和 `log_files` 参数

### 2. 数据库模型
- 文件：`src/ai_assistant/models/chat_history_db.py`
- 表：`ChatHistoryDB`
- 字段：`metadata` (JSON 类型)
- **可用于存储附件信息**

### 3. 附件处理
- 文件：`src/ai_assistant/main.py`
- 方法：`_collect_quoted_attachments()`
- 当前行为：仅在引用回查时获取附件
- **未在初次保存时记录**

## 修复方案

### 方案 A：通过 metadata 传递（推荐）

**优点**：不改变方法签名，向后兼容

#### 步骤 1：修改调用方

在 `main.py` 或 `providers/anthropic_provider.py` 中保存对话历史时：

```python
# 构建 metadata
metadata = {
    "mode": mode,
    "tool_rounds": tool_rounds,
    "doc_count": doc_count,
    # 新增：保存附件路径
    "images": image_paths,  # List[str]，相对路径
    "log_files": log_file_paths,  # List[str]，相对路径
}

# 保存对话历史
record_id = self.chat_history.save(
    session_id=session_id,
    query=query_text,
    answer=ai_response,
    metadata=metadata,
    # ...
)
```

#### 步骤 2：修改工单创建查询

在 `feishu_bot.py` 的 `_async_create_ticket()` 方法中：

```python
history_record = chat_history_mgr.get_record_by_id(record_id)

# 从 metadata 中提取附件信息
metadata = history_record.get("metadata", {})
images = metadata.get("images", [])
log_files = metadata.get("log_files", [])

logger.debug(f"工单附件信息: images={images}, log_files={log_files}")
```

### 方案 B：修改方法签名

**优点**：更明确，类型安全

#### 步骤 1：修改 save() 方法

```python
def save(
    self,
    session_id: str,
    query: str,
    answer: str,
    # ...
    images: Optional[List[str]] = None,  # 新增
    log_files: Optional[List[str]] = None,  # 新增
) -> str:
    # 将附件信息存入 metadata
    if images or log_files:
        if not metadata:
            metadata = {}
        metadata["images"] = images or []
        metadata["log_files"] = log_files or []
```

## 附件路径格式

需要确定附件的存储路径：

1. **图片**：通常保存在 `data/images/` 或临时目录
2. **日志文件**：保存在 `data/log_files/{session_id}/`

**建议**：保存相对路径，便于部署迁移

## 实施检查清单

- [ ] 找到图片和日志文件的实际存储位置
- [ ] 确认路径格式（绝对/相对）
- [ ] 修改对话历史保存逻辑（方案 A 或 B）
- [ ] 修改工单创建查询逻辑
- [ ] 测试：带图片提问 → 转工单 → 检查附件
- [ ] 验证：日志显示 `images=['/path/to/image.jpg']`

## 建议

1. **优先使用方案 A**（通过 metadata），改动最小
2. **保存相对路径**，便于容器迁移
3. **增加详细日志**，记录附件路径保存情况
4. **向后兼容**，metadata 中没有附件字段时返回空列表

## 下一步

由于该问题涉及多个模块的调用链路，需要：
1. 详细追踪图片和日志文件的处理流程
2. 确认调用 `ChatHistoryManager.save()` 的所有位置
3. 统一附件路径的存储格式

建议由熟悉代码库的开发者完成此修复。
