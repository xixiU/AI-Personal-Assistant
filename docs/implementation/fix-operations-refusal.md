# Operations 模式 Refusal 问题修复

**修复日期**: 2024-01-XX  
**修复版本**: commit 945c2e5  
**严重程度**: 高（导致运维模式完全不可用）

## 问题描述

Operations 模式下，Claude 返回 `stop_reason=refusal`，导致用户收到空回复：

```
Claude 响应: stop_reason=refusal, tokens(input:21453, output:1)
运维第 2 轮响应 content 为空，补占位文本以免下一轮请求 400
```

### 根本原因

1. **输入 token 过多**（21453 tokens，接近模型上下文限制）
2. **工具结果未限制大小**：端口信息、日志内容等可能包含数千字符
3. **文档内容完整注入**：飞书文档检索结果包含完整文档内容，进一步增加 token 消耗
4. **缺少 refusal 处理**：触发 refusal 时未返回友好提示，用户只看到空回复

### 复现步骤

1. 在 operations 模式下查询多台机器的状态或日志
2. 工具返回大量数据（如 959 字符的端口信息）
3. 加上飞书文档内容，总 token 数超过 20000
4. Claude 触发 refusal 机制，返回空回复

## 修复方案

### 1. 限制工具结果大小

**位置**: `_send_with_context_operations` 方法，工具执行后

**修改**:
```python
# 限制工具结果大小（最多 2000 字符），避免 token 超限导致 refusal
if len(result_str) > 2000:
    logger.warning(f"运维工具 {tool_name} 结果过大（{len(result_str)} 字符），截断到 2000 字符")
    # 保留结果的前 1500 字符 + 提示信息
    truncated_result = {
        "summary": "结果过大，已截断",
        "preview": result_str[:1500],
        "total_length": len(result_str),
        "hint": "结果被截断，请使用更精确的查询条件（如指定具体应用名、减少日志行数、使用更精确的过滤模式）"
    }
    # 如果原结果是 dict 且有 success 字段，保留状态信息
    if isinstance(result, dict):
        truncated_result["success"] = result.get("success", True)
        if "error" in result:
            truncated_result["error"] = result["error"]
    result_str = json.dumps(truncated_result, ensure_ascii=False)
```

**效果**:
- 单个工具结果最多 2000 字符
- 保留前 1500 字符供 AI 分析
- 保留成功/失败状态，不影响错误处理
- 提示 AI 引导用户使用更精确的查询

### 2. 减少文档内容传递

**位置**: `_send_with_context_operations` 方法，system prompt 构建

**修改**:
```python
# Operations 模式：只传递文档标题，不传递完整内容，避免 token 超限
if doc_context:
    system_parts.append("")
    # 从 doc_context 中提取文档标题（以 "## " 开头的行）
    doc_titles = []
    for line in doc_context.split('\n'):
        if line.startswith('## '):
            # 提取标题（去掉 "## " 前缀）
            title = line[3:].strip()
            doc_titles.append(title)
    
    if doc_titles:
        system_parts.append("相关文档标题（仅供参考，运维操作以实际查询结果为准）：")
        for idx, title in enumerate(doc_titles[:5], 1):  # 最多显示 5 个标题
            system_parts.append(f"{idx}. {title}")
    else:
        # 如果无法提取标题，添加一个简短说明
        system_parts.append("注：已检索到相关文档，运维操作请以实际查询结果为准。")
```

**效果**:
- 文档内容从数千字符降低到数十字符（仅标题）
- 最多显示 5 个文档标题
- 运维操作以实际查询结果为准，不依赖文档详情

### 3. 处理 refusal 响应

**位置**: `_send_with_context_operations` 和 `_send_with_context_agentic` 方法，响应处理

**修改**:
```python
# 处理 refusal 响应（输入过大或触发安全过滤）
if response.stop_reason == "refusal":
    logger.warning(f"Claude 拒绝响应（refusal），可能是输入过大或触发安全过滤，round={round_num}")
    return (
        "抱歉，当前查询结果过大，请尝试：\n"
        "1. 更具体的查询条件\n"
        "2. 减少查询的机器数量\n"
        "3. 缩小日志查询范围（减少行数或使用更精确的过滤条件）",
        {
            "mode": "operations",
            "error": "refusal",
            "error_detail": f"round={round_num}, stop_reason=refusal, input_tokens={response.usage.input_tokens}"
        }
    )
```

**效果**:
- 检测到 refusal 时返回友好提示
- 引导用户使用更精确的查询条件
- 记录 error metadata 供告警和统计使用
- Agentic 模式同步添加相同处理，保持一致性

## Token 消耗对比

### 修复前
- 工具结果：无限制（实测 959+ 字符）
- 文档内容：完整文档（可能数千字符）
- 总计：21453 tokens → **触发 refusal**

### 修复后
- 工具结果：≤ 2000 字符/工具
- 文档内容：≤ 100 字符（5 个标题）
- **预估降低**：50-70% token 消耗

## 验证方法

1. **正常场景**：查询单台机器状态，应正常返回结果
2. **大结果场景**：查询多台机器或大量日志，工具结果应被截断但仍能正常分析
3. **极限场景**：即使触发 refusal，用户应收到友好提示而非空回复

## 注意事项

### 1. 工具结果截断策略

- **截断阈值**：2000 字符（经验值，平衡 token 消耗和信息完整性）
- **保留策略**：前 1500 字符 + 500 字符提示信息
- **状态保留**：保留 success/error 字段，确保错误处理不受影响

### 2. 文档标题提取

- **标记格式**：依赖 `## ` 开头识别文档标题
- **数量限制**：最多 5 个标题，避免过长
- **降级处理**：无法提取标题时显示简短说明

### 3. 二次 Refusal 风险

如果修复后仍触发 refusal（极端场景）：
- 已有 refusal 检测机制，返回友好提示
- 建议用户进一步细化查询条件
- 记录 error metadata 供后续优化参考

## 后续优化建议

1. **自适应截断**：根据当前 token 消耗动态调整工具结果大小
2. **分页查询**：对大量结果支持分页，每次只返回部分数据
3. **智能摘要**：对日志等长文本内容进行智能摘要而非简单截断
4. **Token 预估**：在工具执行前预估 token 消耗，提前拒绝超限请求

## 相关 Issue

- 现场日志：`Claude 响应: stop_reason=refusal, tokens(input:21453, output:1)`
- 影响范围：所有 operations 模式查询，尤其是多机器/大日志查询
- 修复优先级：P0（阻塞运维功能）

## 测试清单

- [ ] 单机器状态查询
- [ ] 多机器状态查询
- [ ] 大量日志查询（1000+ 行）
- [ ] 端口信息查询（多端口）
- [ ] 带文档检索的运维查询
- [ ] Refusal 场景友好提示验证
- [ ] Agentic 模式 refusal 处理验证
