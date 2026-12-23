# 相邻 User 消息与 Refusal 二级回退修复

## 问题现象

**时间**：2026-12-22  
**请求 ID**：35d880d9a36c、d869741df326

### 现象一：相邻 user 导致二级回退失败

RAG 降级到 agentic 失败，错误提示"⏱️ AI 服务响应超时"，但实际二级模型从未被调用。

**关键日志**：
```
audit_api_messages 报错：msg[1] 与 msg[0] 同为 user，角色必须交替
主模型正常处理并返回 tool_use
主模型第 3 轮超时（APITimeoutError，约 90s）
_call_secondary_fallback 自检发现 [user, user]，raise primary_error
二级模型从未被调用
用户拿到超时错误，原 RAG 回答被丢弃
```

### 现象二：refusal 未走二级回退

请求 d869741df326，agentic 模式第 4 轮主模型返回 `stop_reason=refusal`，`_retry_on_refusal` 尝试截断文档后重试，仍 refusal，直接返回 error，没有切换到二级模型。用户拿到 refusal 错误提示。

### 现象三：降级失败丢弃原 RAG 回答

RAG 返回了回答但质量不足，降级到 agentic（代码排查），agentic 调用失败（超时/连接/异常），旧逻辑只返回 agentic 的错误提示，丢弃了原 RAG 回答。

## 根因分析

### 根因一：相邻 user 消息的四条产生路径

#### 1. 飞书忙碌暂存+补跑（main.py 690-728行）
```
M1 处理期间，M2 命中忙碌分支（session_id in _processing_sessions）
旧逻辑：M2 在 line 690 被写入 context_key，同时登记为 deferred
M1 处理完成后 finally 补跑 M2，line 845 再次写入同一 context_key
结果：context 变成 [M1_user, M1_assistant, M2_user, M2_user]
```

#### 2. _rebuild_context_from_chain 历史重建（main.py 1115-1217行）
```
用户在飞书发消息 Q1，机器人回答 A1
Q1 处理中出现异常（如主模型超时），A1 写入 chat_history 时 answer 字段为空
用户引用 Q1 追问 Q2
_rebuild_context_from_chain 从 jsonl 读取 Q1（有 query 无 answer），然后读 Q2
旧逻辑：rebuilt = [Q1_user, Q2_user]（相邻 user）
```

#### 3. Web 同 session 重发（webhook_server.py 1037行）
```
Web 端用户在会话 sess1 发送消息 M1
M1 请求因网络/超时失败，assistant 消息未写入上下文
用户点击重发或再次发送同一问题
_prepare_web_chat_request 构造新 user_message，line 1037 add_message
旧逻辑：context = [M1_user, M1_user]（相邻 user）
```

#### 4. Session.add_message 无去重（models.py 78-98行）
旧逻辑直接 `self.messages.append(message)`，不检查末条是否也是 user。

### 根因二：refusal 路径未实现二级回退

`_call_with_retry_core` 对 timeout、connection、5xx、400 实现了二级回退，但 refusal 路径缺失：

```python
# 旧逻辑（_call_with_retry_core 主循环）
response = client.messages.create(**api_kwargs)
if response.stop_reason == "refusal":
    # 只尝试截断文档重试主模型，不切二级
    retried = self._retry_on_refusal(response, mode, doc_context, ...)
    if retried is not None:
        return retried
    # 截断后仍 refusal 时，直接返回（没有切二级）
    return response, None
```

### 根因三：降级错误处理不完善

`_fallback_to_operations` 旧逻辑：

```python
response_text, metadata = self._send_with_context_agentic(...)
if metadata.get("no_tools"):
    # 无可用工具时返回原 RAG 回答
    return (original_rag_answer, ...)
# 其他错误（超时/连接/异常）直接返回 agentic 的结果
return (response_text, metadata)
```

问题：`metadata.get("error")` 时（agentic 失败），`response_text` 是错误提示（如"⏱️ AI 服务响应超时"），不是原 RAG 回答。

## 修复内容

### 修复一：统一消息规范化机制

#### A. Provider 层规范化（anthropic_provider.py）

新增 `normalize_api_messages()` 函数（line 255-317）：
1. 合并相邻同角色消息（拼接 content blocks）
2. 丢弃完全相同的连续纯文本 user 消息
3. 合并 user 消息时把 tool_result 块前移到开头（满足 Anthropic API "tool_result 必须在 user 消息开头"约束）
4. 不修改入参，返回新列表

调用点：
- `_call_with_retry_core` 入口处（line 1430）：所有主回答调用（RAG/agentic/operations）发请求前规范化
- `prepare_secondary_kwargs` / `_call_secondary_fallback`（line 1012, 1389）：二级回退前规范化
- `_send_with_context_agentic` / `_send_with_context_operations`：回传 tool_result 后规范化
- `_send_with_context_standard`（line 4511）：构建 api_messages 后规范化

#### B. 上下文层修复（models.py, context_manager.py, main.py, webhook_server.py）

**Session.add_message 兜底去重**（models.py 90-94）：
```python
if self.messages and message.role == "user" and self.messages[-1].role == "user":
    last_text = message_plain_text(self.messages[-1])
    current_text = message_plain_text(message)
    if last_text and last_text == current_text:
        return  # 静默跳过相同文本的连续 user
```

**飞书忙碌分支优化**（main.py 696-728）：
- 带文字的消息在忙碌分支不再提前写入上下文，只在补跑时统一写入（`if not text: add_message`）
- 无文字消息（如纯图片）仍在忙碌分支写入（不补跑）
- 补跑时从 event_data 恢复暂存附件（`_deferred_pending_image/_deferred_pending_logs`）

**_rebuild_context_from_chain 合并逻辑**（main.py 1138-1207）：
- 历史 record 的 answer 为空时，检测上一条是否也是 user，若是则合并文本
- 当前 user_message 追加前同样检测末尾，若为 user 则合并 content

**Web 路径合并与乐观锁**（webhook_server.py 1076-1109）：
- `_prepare_web_chat_request` 在 add_message 前检查上下文末尾
- 若末尾是 user，与本轮消息合并后 `replace_last_message`（带乐观锁 `expected_last`）
- 并发下末条已变则退化为正常追加

**新增接口**：
- `ContextManager.replace_last_message(session_id, message, expected_last=None)`：替换会话末条消息，带乐观锁
- `message_plain_text(message: Message) -> str`：提取消息纯文本用于去重判定
- `_merge_unreplied_user_message(previous, current) -> Message`：合并未回复 user 消息

### 修复二：refusal 实现二级回退

#### A. 主模型 refusal 切二级（anthropic_provider.py）

`_call_with_retry_core` 主循环（line 1500-1519）：
```python
response = client.messages.create(**api_kwargs)
retried = self._retry_on_refusal(response, mode, doc_context, ...)
if retried is not None:
    return retried

# refusal 且文档截断后仍失败：主模型切换到二级模型重试一次
if getattr(response, "stop_reason", None) == "refusal":
    if not on_secondary and use_secondary:
        return self._handle_refusal_secondary_fallback(mode, response, api_kwargs)
    # 无二级模型，或已在二级模型上仍 refusal：返回 refusal 错误
    ...
```

新增 `_handle_refusal_secondary_fallback()` 方法（line 653-721）：
- 调用 `_call_secondary_fallback` 切换到二级模型
- 二级模型成功（非 refusal）：返回正常响应
- 二级模型也 refusal：返回 error_result，metadata 区分 primary_error 与 secondary_error
- 二级模型异常（timeout/connection/audit 拦截）：返回 error_result，记录具体异常

#### B. metadata 如实记录

新增 `_refusal_error_result()` 方法（line 608-651）：
```python
meta: Dict[str, Any] = {
    "mode": mode_lower,
    "error": "refusal",
    "error_detail": f"stop_reason=refusal, input_tokens={input_tokens}",
    "primary_error": primary_err_label,
    "refusal_input_tokens": input_tokens,
}
if secondary_error_override is not None:
    meta["secondary_error"] = secondary_error_override
```

`_fallback_error_meta` 增加 `secondary_error_override` 参数（line 732）：
- 被 audit 拦截时传 `"skipped(audit)"`，不读取主模型异常的 `__cause__`（通常是 httpx.ReadTimeout，误导排查）

#### C. 告警统一在最终失败时发送

三条路径（agentic/operations/rag）检测到 `error_meta.get("error") == "refusal"` 时发送告警（line 804-816, 866-881, 4578-4590），不在 `_call_with_retry_core` 内部发送。

**告警去重优化**（本次审查中发现并修复）：
RAG 降级到 agentic 且 agentic 也 refusal 时，agentic 内部已发告警，RAG 路径不再重复发：

```python
fallback_meta = fallback_result[1]
# 降级到 agentic/operations 且也是 refusal 时，内部已发告警，不重复发
if fallback_meta.get("error") != "refusal":
    self._send_refusal_alert(...)
return error_result
```

### 修复三：降级失败返回原 RAG 回答

`_fallback_to_operations` 检查返回的 metadata（line 4924-4940）：
```python
if metadata.get("error"):
    # agentic 调用失败（超时 / 连接 / 400 / 异常等）
    logger.warning(
        f"代码排查模式调用失败，降级未完成: reason={reason}, "
        f"error={metadata.get('error')}, detail={metadata.get('error_detail', '-')}"
    )
    failure_meta = {
        **metadata,
        "mode": "rag",
        "fallback": "failed",
        "fallback_from": "rag",
        "reason": reason,
    }
    if original_rag_answer:
        return (original_rag_answer, failure_meta)  # 返回原回答，不丢弃
    return (response_text, failure_meta)
```

### 修复四：超时日志增强

超时日志增加字段（line 1572, 1589, 1595-1600）：
- `timeout=`：配置的超时值（主模型 or 二级模型）
- `elapsed_ms=`：单次调用耗时
- `total_elapsed_ms=`：含重试的总耗时

便于现场核对"日志里写约 90s 而时间戳只差约 51s"的问题（可能是配置口径 vs 实际耗时差异）。

## 复现步骤（防回归）

### 场景一：飞书忙碌暂存+补跑
1. 飞书群聊中 @机器人 发送消息 M1，机器人开始处理（session 加锁）
2. M1 处理期间，同一用户再次 @机器人 发送消息 M2（带文字）
3. M2 命中忙碌分支（session_id in _processing_sessions）
4. **旧逻辑**：M2 在 line 690 被写入 context_key，同时登记为 deferred；M1 处理完成后 finally 补跑 M2，line 845 再次写入同一 context_key；结果：context 变成 [M1_user, M1_assistant, M2_user, M2_user]
5. **新逻辑**：M2 在忙碌分支只登记为 deferred，不写入上下文；补跑时统一写入；验证：引用 M2 追问时，_rebuild_context_from_chain 读取的 messages 应无相邻 user

### 场景二：_rebuild_context_from_chain 历史 answer 为空
1. 用户在飞书发消息 Q1，机器人正常回答 A1
2. Q1 处理中出现异常（如主模型超时、provider 内部错误），A1 写入 chat_history 时 answer 字段为空字符串
3. 用户引用 Q1 追问 Q2
4. **旧逻辑**：rebuilt = [Q1_user, Q2_user]（相邻 user）
5. **新逻辑**：rebuilt = [Q1_user（合并 Q1+Q2 文本）]
6. 验证：anthropic_provider.audit_api_messages(rebuilt) 不应报"角色必须交替"

### 场景三：Web 同 session 重发
1. Web 端用户在会话 sess1 发送消息 M1
2. M1 请求因网络/超时失败，assistant 消息未写入上下文（line 1105 未执行）
3. 用户点击重发或再次发送同一问题
4. **旧逻辑**：context = [M1_user, M1_user]（相邻 user）
5. **新逻辑**：检测到末尾是 user，与本轮合并后 replace_last_message
6. 验证：context_messages 应为 [M1_user（合并后）] 或 [M1_user, M1_assistant, M2_user]

### 场景四：refusal 未走二级回退
1. 请求触发 agentic 模式，第 N 轮主模型返回 stop_reason=refusal
2. `_retry_on_refusal` 尝试减少文档后重试，仍 refusal
3. **旧逻辑**：直接返回 error=refusal，日志显示"文档已经很少或无法截断""refusal 重试后仍失败"，没有切换二级模型
4. **新逻辑**：切换到二级模型，日志显示"主模型 refusal（文档截断后仍失败），切换到二级模型"
5. 二级模型成功 → 返回正常响应
6. 二级模型也 refusal → 返回 error_result，metadata 包含 primary_error 和 secondary_error
7. 告警只在最终失败时发送一次

### 场景五：降级失败返回原 RAG 回答
1. RAG 返回了回答，但质量评估判定不足
2. 降级到 agentic（代码排查）
3. agentic 调用失败（超时 / 连接 / 异常）
4. **旧逻辑**：返回 agentic 的错误提示（如"⏱️ AI 服务响应超时"），丢弃原 RAG 回答
5. **新逻辑**：返回原 RAG 回答，metadata 标记 fallback=failed 和原因
6. 验证：用户拿到的回答是原 RAG 内容，不是错误提示

## 防回归保护

### 1. 代码层防护

#### A. Provider 层规范化
- `normalize_api_messages()` 在所有主回答调用和二级回退前统一规范化
- 相邻同角色合并后，`audit_api_messages()` 通过
- 被 audit 拦截时抛 `_SecondaryFallbackBlocked`，secondary_error 记为 skipped(audit)

#### B. 上下文层防护
- `Session.add_message` 兜底去重：末条与待添加都是 user 且文本相同时静默跳过
- 飞书忙碌分支注释与逻辑：明确 `if not text:` 条件保护，只有无文字消息才在忙碌分支写入
- `_rebuild_context_from_chain` 合并逻辑：两处检测（历史 user 间、历史末尾与当前 user 间）
- Web 路径乐观锁：`replace_last_message` 带 expected_last 参数，并发下末条已变则退化为正常追加

#### C. Refusal 二级回退
- `_call_with_retry_core` 对 refusal 实现与 timeout/connection/5xx 相同的二级回退逻辑
- metadata 如实区分 primary_error 与 secondary_error
- 告警只在最终失败时发送一次（RAG 降级到 agentic 且 agentic 也 refusal 时不重复发）

#### D. 降级错误处理
- `_fallback_to_operations` 检查 `metadata.get("error")`，agentic 失败时返回原 RAG 回答（不丢弃）

### 2. 测试层防护

#### A. 新增专项测试
- `tests/unit/test_adjacent_user_dedup.py`（10 个用例）：Session 去重、ContextManager replace_last_message、message_plain_text 提取
- `tests/unit/test_message_normalization.py`（16 个用例）：规范化核心场景、audit 通过、二级回退前规范化、metadata 准确性、降级错误处理

#### B. 更新既有测试
- `test_primary_circuit_and_search_guard.py::test_circuit_secondary_refusal_retried_at_most_once`：验证熔断期二级模型 refusal 返回 error_result 且区分 primary/secondary

#### C. 既有哨兵测试
- `test_defer_lone_attachment.py::test_concurrent_branch_requires_text_for_deferred_replay`：锁定补跑条件必须是 `if text:`
- `test_quoted_attachment_refetch.py::test_refetch_is_not_gated_on_history_being_empty`：确保 _rebuild_context_from_chain 不依赖其他条件触发回查

### 3. 类型注解与文档

- 所有新增函数有完整类型注解（Optional、Dict、List、Any）
- message_plain_text 函数明确说明用途（相邻重复判定）
- replace_last_message 参数类型完整（Optional[Message]）
- _merge_unreplied_user_message 详细说明合并策略

### 4. 日志可观测性

- 飞书忙碌分支日志从"已入上下文并登记为待处理"改为"已登记为待处理，当前请求结束后补跑并写入上下文"，明确写入时机
- Session.add_message 去重是静默的（预期行为），不打日志避免噪音
- 超时日志增加 timeout=、elapsed_ms=、total_elapsed_ms= 字段
- 二级回退被 audit 拦截时日志明确说明"不可自动修复"
- Refusal 切换到二级模型时日志记录 fallback_from、fallback_to、input_tokens

## 待现场确认项（遗留问题）

### 1. 相邻 user 的真实来源

前序研发已在 main.py 与 core/context 层面修复四条路径，本次修复在 provider 层面通过 `normalize_api_messages()` 兜底。**如现场仍出现相邻 user，需排查是否有新的产生路径**。

可能的隐藏路径：
- 飞书暂存分支的 pending 附件恢复机制：event_data 上挂载的 `_deferred_pending_image/_deferred_pending_logs` 在多轮续跑（depth > 1）时是否有边界 case
- _rebuild_context_from_chain 合并策略：当前合并时保留"历史文本+当前消息全部内容（含附件）"，若历史未答复消息本身也带附件（罕见），合并后附件顺序可能与用户预期不符
- Web 路径并发场景：replace_last_message 带乐观锁，但极端并发下可能出现意外合并顺序

### 2. 二级兼容端点是否接受相邻 user

Anthropic 官方 API 要求角色必须交替，但某些兼容端点（如 DeepSeek Anthropic 端点）可能直接接受相邻 user 并自动合并。**需要在现场验证二级模型端点的实际行为**。

如果二级端点接受相邻 user，规范化逻辑仍然安全（只是做了多余的合并）。如果二级端点也要求交替，规范化逻辑是必要的。

### 3. 主模型超时时长口径

**现象**：请求 35d880d9a36c 日志里主模型超时写"约 90s"，但时间戳只差约 51s。

**可能原因**：
- 日志里的"约 90s"可能是配置的 `ai.timeout=90` 值（配置口径），而不是实际耗时
- 实际耗时 51s 可能是因为网络层面提前断开（如 httpx 读超时、网关超时、反向代理超时等）

**现场核对**：
1. 配置文件 `ai.timeout` 值
2. 新增的日志字段：`timeout=`（配置值）、`elapsed_ms=`（单次调用耗时）、`total_elapsed_ms=`（含重试总耗时）
3. 确认是配置口径问题还是网络层超时

### 4. tool_use id 混用（UUID 风格 vs toolu_ 风格）

请求 d869741df326 日志里第 1 个 tool_use id 是 UUID 风格（20380eff-f955-...），其余是 toolu_ 风格。说明历史里可能混有二级模型或网关生成的 tool_use。

**本次修改影响**：规范化逻辑不改变 tool_use_id，只合并 content blocks，不会引入新问题。

**如需统一 id 风格**：需在工具调用生成侧处理，不在规范化层处理。

### 5. Refusal 的根本原因分析

本次修复解决了 refusal 未走二级回退的问题，但未分析 refusal 本身的根本原因。**建议后续统计**：
1. Refusal 主要发生在哪个模式（agentic/operations/rag）
2. Refusal 时的 input_tokens 分布
3. 截断文档后 refusal 解决率
4. 二级模型的 input_tokens 是否明显低于主模型

这些数据有助于优化文档检索和截断策略。

### 6. Provider 层规范化与上下文层修复的协调

Provider 层的 `normalize_api_messages()` 会合并文本不同的连续 user（保留全部文本，拼接成多个 text block），而上下文层的修复尝试在源头避免产生相邻 user。

**如果上下文层修复完善，provider 层的规范化是否还需要？**
- 答：需要。上下文层无法覆盖所有路径（如直接调用 `_call_with_retry` 的子调用），provider 层规范化是兜底保护。
- 另外，工具回传 tool_result 后也可能产生相邻 assistant（Anthropic API 允许，但某些兼容端点可能不允许），规范化层可以统一处理。

### 7. 性能影响

`Session.add_message` 每次都调用 `message_plain_text` 提取文本比较，对纯图片或大量 content 块的消息有轻微开销。考虑是否需要缓存或懒计算（当前实现简单直接，性能影响微乎其微）。

### 8. 测试覆盖率

`test_adjacent_user_dedup.py` 只覆盖底层逻辑，未端到端测试飞书/Web 路径。**建议后续增加集成测试模拟真实消息流**（需 mock adapter、provider 等）。

## 涉及文件

### 核心改动
- `src/ai_assistant/providers/anthropic_provider.py`：规范化函数、refusal 二级回退、降级错误处理、超时日志增强
- `src/ai_assistant/core/models.py`：Session.add_message 兜底去重、message_plain_text 工具函数
- `src/ai_assistant/core/context_manager.py`：replace_last_message 方法
- `src/ai_assistant/main.py`：飞书忙碌分支优化、_rebuild_context_from_chain 合并逻辑
- `src/ai_assistant/webhook_server.py`：Web 路径合并与乐观锁、_merge_unreplied_user_message 辅助函数

### 新增测试
- `tests/unit/test_message_normalization.py`（16 个用例）
- `tests/unit/test_adjacent_user_dedup.py`（10 个用例）

### 更新测试
- `tests/unit/test_primary_circuit_and_search_guard.py`（1 个用例适配）

## 代码静测结果

- Python 编译检查：通过
- 单元测试：36 个相关测试全部通过（test_adjacent_user_dedup.py 10 个 + test_message_normalization.py 16 个 + test_primary_circuit_and_search_guard.py 10 个）
- 类型注解：完整，无裸 except
- 换行符：保持原样（CRLF）

## 参考

- 请求 ID：35d880d9a36c、d869741df326
- 相关文档：`docs/implementation/model-timeout-retry-fallback.md`（主模型超时重试与二级模型回退）
- 修复时间：2026-12-22
