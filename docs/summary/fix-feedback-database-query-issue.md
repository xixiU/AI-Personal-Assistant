# 点赞点踩功能修复总结

## 问题描述

**问题1：点赞后只有 toast，原消息下方不显示反馈信息**
- 原有行为：点赞后，在原回复消息下方追加显示"👍 赞同 - 时间"
- 当前行为：只显示 toast"感谢您的反馈"，消息没有任何变化
- 期望：恢复原有行为，消息下方追加反馈信息

**问题2：点踩报错"无法找到原始消息"**
```
ERROR | _async_regenerate_answer | ❌ 原始记录不存在: record_id=f2fdce9a-4231-4bcb-967e-b2bbeb38c130
```
- 原有行为：点踩弹出输入框，填写不准确原因，确认后基于反馈重新生成答案，且在原消息下方显示反馈信息
- 当前行为：点踩直接报错"无法找到原始消息"
- 期望：修复 record_id 查找逻辑，恢复正常流程

## 根本原因分析

### 核心问题：数据只写数据库，但查询方法只读 JSONL 文件

**时间线：**

1. **2026-12-25 提交 `97fc771`**: "消息反馈与对话历史改为仅写数据库，不再写本地 JSONL"
   - `ChatHistoryManager.save()` 改为只写数据库，不再写 JSONL 文件
   - `FeedbackManager.save_feedback()` 改为只写数据库，不再写 JSONL 文件

2. **但是所有读取方法仍然只从 JSONL 文件读取：**
   - `ChatHistoryManager.get_record_by_id()` - 只读 JSONL
   - `ChatHistoryManager.find_record_by_message_id()` - 只读 JSONL
   - `ChatHistoryManager.find_record_by_query()` - 只读 JSONL
   - `FeedbackManager.get_feedbacks_by_record_id()` - 只读 JSONL
   - `FeedbackManager.get_session_negative_feedbacks()` - 只读 JSONL
   - `FeedbackManager.get_all_feedbacks()` - 只读 JSONL

3. **结果：新数据写入数据库后，所有查询都找不到记录！**

### 次要问题：掩盖错误的改动

**2026-12-24 提交 `fc33a9c`**: "修复点赞点踩反馈按钮返回错误提示"
- 把真正的错误提示改成了成功提示
- 用户看到"感谢您的反馈"，但实际上查询失败，卡片没有更新

```python
# 修改前：
if not history_record:
    return {"toast": {"type": "error", "content": "无法找到原始消息"}}

# 修改后：
if not history_record:
    logger.warning(f"⚠️ 点赞反馈已保存但查询历史记录失败: record_id={record_id}")
    return {"toast": {"type": "success", "content": "✅ 感谢您的点赞反馈"}}
```

### 额外发现：ChatHistoryDB.to_dict() 字段名不一致

- 数据库 ORM 模型：`extra_data`（Python 属性）映射到 `metadata`（数据库列名）
- `to_dict()` 方法返回：`"extra_data": self.extra_data`
- 代码期望的字段名：`metadata`
- 结果：即使查询到记录，`metadata` 字段也取不到值

## 修复内容

### 1. ChatHistoryManager 查询方法增加数据库查询（优先）

**文件：`src/ai_assistant/core/chat_history.py`**

修复方法：
- `get_record_by_id()` - 优先查数据库，降级查 JSONL
- `find_record_by_message_id()` - 优先查数据库，降级查 JSONL
- `find_record_by_query()` - 优先查数据库，降级查 JSONL
- `update_message_id()` - 优先更新数据库，降级更新 JSONL

### 2. FeedbackManager 查询方法增加数据库查询（优先）

**文件：`src/ai_assistant/core/feedback_manager.py`**

修复方法：
- `get_feedbacks_by_record_id()` - 优先查数据库，降级查 JSONL
- `get_session_negative_feedbacks()` - 优先查数据库，降级查 JSONL
- `get_all_feedbacks()` - 优先查数据库，降级查 JSONL

### 3. 修复 ChatHistoryDB.to_dict() 字段名

**文件：`src/ai_assistant/models/chat_history_db.py`**

修复前：
```python
"extra_data": self.extra_data,  # 映射：Python属性extra_data，DB列metadata
```

修复后：
```python
"metadata": self.extra_data,  # 返回时使用 metadata 字段名，与 JSONL 格式和代码期望保持一致
```

### 4. 恢复点踩输入框流程

**文件：`src/ai_assistant/adapters/feishu_bot.py`**

**修复前（提交 `1e7a533` 之后）：**
- 点击"不准确" → 直接保存反馈 → 返回 toast → 异步重新生成

**修复后（恢复原有设计）：**
- 点击"不准确" → 返回输入框表单（`_build_dislike_feedback_form`）
- 填写原因 → 点击"✅ 确认" → 保存反馈 → 返回带反馈信息的原消息卡片 → 异步重新生成（新发进度卡片）

### 5. 点赞/点踩表单提交后更新原消息卡片

**点赞分支（`feedback_type == "like"`）：**
- 保存反馈
- 查询历史记录和所有反馈
- 构建带反馈信息的卡片
- 返回更新后的卡片（飞书会用它替换原卡片）

**点踩表单提交分支（`action == "submit_dislike_feedback"`）：**
- 保存反馈
- 查询历史记录和所有反馈
- 构建带反馈信息的原消息卡片
- 返回卡片（飞书会用它替换表单卡片，恢复原消息并显示反馈）
- 异步重新生成答案（新发进度卡片）

### 6. 增强健壮性

- 查询失败时降级返回 toast，不阻塞流程
- 检查 `history_record` 是否是有效字典（防止测试环境 MagicMock 导致格式化错误）
- 异常捕获和日志记录

## 受影响的文件

```
src/ai_assistant/models/chat_history_db.py        # 修复 to_dict() 字段名
src/ai_assistant/core/chat_history.py             # 4个查询方法增加数据库查询
src/ai_assistant/core/feedback_manager.py         # 3个查询方法增加数据库查询
src/ai_assistant/adapters/feishu_bot.py           # 恢复点踩输入框流程 + 更新原消息卡片
```

## 重要的复现步骤（后续避免措施）

### Bug 复现步骤

1. **前置条件：**
   - 数据库已启用（`db_manager` 不为 None）
   - 提交 `97fc771` 之后的版本（数据只写数据库）

2. **操作步骤：**
   - 用户向飞书机器人提问
   - AI 回复成功，显示带反馈按钮的卡片
   - 用户点击"👍 赞同"按钮

3. **预期结果：**
   - 原消息下方追加显示"👍 赞同 - 时间"

4. **实际结果：**
   - 只显示 toast"感谢您的反馈"
   - 原消息没有任何变化

5. **日志中的错误：**
   ```
   ⚠️ 点赞反馈已保存但查询历史记录失败: record_id=xxx
   ```

### 根本原因

`ChatHistoryManager.get_record_by_id()` 只从 JSONL 文件读取，但新数据只写入数据库，导致查询不到记录。

### 后续避免措施

**原则：写入和读取必须匹配**

1. **如果数据只写数据库，所有读取方法必须优先查数据库**
   - 查询方法模式：优先数据库 → 降级 JSONL（兼容历史数据）

2. **代码审查检查清单：**
   - [ ] 修改写入逻辑时，检查所有读取方法是否匹配
   - [ ] 新增查询方法时，确认数据来源（数据库优先 or JSONL 优先）
   - [ ] 字段名映射一致性：ORM 属性名 vs JSON 字段名 vs 代码期望字段名

3. **不要掩盖错误：**
   - 查询失败应该记录 WARNING 日志，而不是把错误改成成功提示
   - 降级处理可以接受，但要明确告知用户降级了什么功能

4. **测试覆盖：**
   - 添加集成测试：写入数据 → 查询数据 → 验证可查到
   - 测试数据库启用和未启用两种场景

## 验证方法

### 手动验证

1. **点赞功能：**
   - 提问 → AI 回复 → 点击"👍 赞同"
   - 预期：原消息下方追加显示"👍 赞同 - 时间"

2. **点踩功能：**
   - 提问 → AI 回复 → 点击"👎 不准确"
   - 预期：弹出输入框表单
   - 填写"回答不够详细" → 点击"✅ 确认"
   - 预期：
     - 原消息恢复并下方显示"👎 不准确：回答不够详细 - 时间"
     - 新发一条进度卡片"正在重新生成..."
     - 进度卡片更新为最终答案

3. **数据库验证：**
   ```sql
   -- 查看最近的对话历史
   SELECT record_id, query, answer, timestamp FROM chat_history ORDER BY timestamp DESC LIMIT 5;
   
   -- 查看最近的反馈记录
   SELECT feedback_id, record_id, feedback_type, timestamp FROM feedback ORDER BY timestamp DESC LIMIT 5;
   ```

### 自动化测试

```bash
# 运行相关单元测试（需要更新测试用例以匹配新行为）
pytest tests/unit/test_feishu_dislike_regen.py -v
pytest tests/unit/test_feishu_feedback_fallback.py -v
```

## 修复时间

- 2026-12-25

## 后续改进建议

1. **统一数据访问层：**
   - 创建 `ChatHistoryDBQuery` 和 `FeedbackDBQuery` 统一管理数据库查询
   - `ChatHistoryManager` 和 `FeedbackManager` 委托给 Query 层

2. **废弃 JSONL 存储：**
   - 当前为了兼容历史数据，查询方法都要维护双路径（数据库 + JSONL）
   - 建议：数据迁移完成后，移除 JSONL 读取逻辑

3. **字段名映射标准化：**
   - 统一使用 `metadata` 作为字段名（ORM 属性、JSON 字段、代码期望）
   - 或者在 ORM 层统一映射，避免 `to_dict()` 时转换

4. **增加监控：**
   - 记录查询失败的频率（数据库查询失败 → JSONL 降级查询成功）
   - 当降级查询成功时，说明有历史数据未迁移
