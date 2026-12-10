# 主模型超时重试与二级模型回退

## 背景

以前主模型 `APITimeoutError` 后会立即回退到二级模型（DeepSeek）。偶发超时也会让请求转到二级模型，而二级模型在请求带图片块时可能直接报 BadRequest（根因尚待现场日志确认）。

## 行为（`AnthropicProvider._call_with_retry_core`）

| 错误类型 | 配了二级模型 | 没配二级模型 |
|---|---|---|
| APITimeoutError | 主模型重试 `timeout_retries` 次，仍超时才回退二级 1 次 | 主模型重试 `timeout_retries` 次，每次间隔 2s |
| APIConnectionError / 5xx | 直接回退二级 1 次（不变） | 2s 后主模型重试 1 次（不变） |
| 其他（auth/quota/400 等） | 不重试，直接抛出 | 不重试，直接抛出 |

- 二级模型也失败时，以主模型的原错误结束，不级联。
- 熔断计数：每条请求只在放弃主模型时记 1 次失败，不随重试次数累加。
- 熔断期直接走二级模型；二级失败后回到常规路径。

## 配置

```yaml
ai:
  timeout: 90
  timeout_retries: 2   # 默认 2；0 等价旧行为（超时立即回退）
```

- 不配这个键时默认为 2，现场旧的 `config.yaml` 不用改。
- 值不合法或为负数时回落到 2 / 0。
- 最坏延迟：`(1 + timeout_retries) × timeout` 后才回退二级（默认 270s），嫌慢可以调低。
- 现场配置 `timeout: 30`、`timeout_retries: 2`：主模型最多调 3 次，最坏 3×30=90 秒后才切到二级模型。

## 涉及文件

- `src/ai_assistant/core/config.py`：`ai_timeout_retries`
- `config.example.yaml`：`ai.timeout_retries`
- `src/ai_assistant/main.py`：构造 AnthropicProvider 时传入
- `src/ai_assistant/providers/anthropic_provider.py`：构造参数 + 重试循环

## 防回归（复现步骤）

1. **超时过早回退**：主模型返回 `APITimeoutError`，配置了二级模型 → 主模型应调用 3 次，然后二级 1 次（`test_main_answer_primary_fails_falls_back_to_secondary`）。
2. **重试成功不应回退**：主模型前 2 次超时、第 3 次成功 → 二级调用 0 次，熔断计数为 0（`test_main_answer_timeout_retry_succeeds_on_primary_without_secondary`）。
3. **兼容旧行为**：`timeout_retries=0` → 主模型 1 次后立即回退（`test_main_answer_timeout_retries_zero_falls_back_immediately`）。
4. **熔断按请求计数**：阈值 2，2 条全超时的请求 → 主模型共调 6 次，熔断打开；第 3 条请求不再调主模型（`test_circuit_opens_after_consecutive_primary_failures`）。
5. **不会死循环**：超时次数由 `timeout_retries` 限制；连接错误和 5xx 由 `generic_retried`/`on_secondary` 限制，最多再试 1 次。

## 回退请求清理（`sanitize_for_secondary`）

回退到二级模型前不再原样转发 `api_kwargs`，常规回退（`_call_secondary_fallback`）和熔断期直连二级都先清理：

- `image` 块（含 `tool_result.content` 内嵌的）→ 占位文本 `[图片：当前回退模型不支持图片输入，已省略]`
- `thinking` / `redacted_thinking` 块 → 丢弃
- 清理后 content 为空 → 补占位文本，避免空 content 400
- 不修改入参（深拷贝）；常规回退还会过 `audit_api_messages` 自检，不通过就不发二级，抛回主模型原错误
- 日志字段 `sanitized_image` / `sanitized_thinking` 记录清理数量

6. **回退原样转发图片**：回退请求里不能有 `image`/`thinking` 块，入参不能被改（`tests/unit/test_sanitize_for_secondary.py`）。

## 工具日志 status 判定

统一由 `src/ai_assistant/utils/tool_log.py` 的 `tool_status`（第 35–49 行）判定，按以下优先级：

1. `timed_out=True` → `timeout`
2. 抛了异常：`TimeoutError` / `concurrent.futures.TimeoutError` → `timeout`，其他异常 → `error`
3. `failed=True` → `error`
4. 结果是 dict 且 `success is False` → `error`
5. 其余情况 → `ok`

**重点：结果里带 `error` 业务字段不算失败。** `tool_status` 不看 `"error"` 键，像 `{"error": "未找到匹配", ...}` 这样的结果仍判为 `ok`。很多工具的正常返回本来就带 error 字段，算不算失败只看异常、超时和明确的失败标志。

| 调用点 | 位置 | ok | error | timeout |
|---|---|---|---|---|
| agentic 并行 | `anthropic_provider.py` 2495（正常）/ 2498（异常） | 没抛异常，且结果里没有 `success: False` | `_execute_tool` 抛了非超时异常，或结果里 `success is False` | `future.result(timeout=30)`（第 2465 行）超过 30 秒，抛出 `concurrent.futures.TimeoutError` |
| agentic 串行 | `anthropic_provider.py` 2558（正常）/ 2581（异常） | 同上 | 同上 | 只有工具自己抛 `TimeoutError` 时才会是 timeout；串行分支没有外层超时 |
| 运维模式 | `anthropic_provider.py` 3154（正常）/ 3158（异常） | 没抛异常，且结果里没有 `success: False` | 运维工具返回 `success=False`（第 3121 行的连续失败计数也看这个标志），或抛了非超时异常 | 工具抛 `TimeoutError` |
| OpenAI 日志工具循环 | `openai_provider.py` 357–358，标志在 335–347 行赋值 | `log_tools.execute` 正常返回，且结果里没有 `success: False` | 参数解析失败（341–343，`failed=True`）；工具名不在白名单（344–347，`failed=True`）；或结果里 `success is False` | 已超过总时限 `max_time`，本次工具没有执行（338–340，`timed_out=True`） |

注：OpenAI 循环在 timeout 和失败分支里也会往结果里写 `{"error": ...}`。这里的 status 来自上面的显式标志，和 error 键无关。

## 日志关联

关联链：`request_id`(trace_id) → `call_id` → `tool_use_id`

- `request_id`：请求入口设置 trace_id，随后 `set_call_id(None)` 清掉上一条请求的 call_id（`main.py` 524–525，`webhook_server.py` 1182–1183）。
- `call_id`：`_call_with_retry` 每次调 LLM 时生成 8 位 id（`anthropic_provider.py` 1080–1084）。内部重试、二级回退共用同一个 call_id，开始和结束日志各打 1 条。这个值会一直保留，直到下一次 LLM 调用覆盖它，所以之后执行的工具日志能拿到它。
- `tool_use_id`：工具开始和结束日志里都有，用的是短 id。

日志格式：

```
{mode} 模式 LLM 调用开始: call_id=C, model=..., messages=N, tools=N
{mode} 模式 LLM 调用结束: call_id=C, outcome=ok|error|exception, ...
工具调用开始: request_id=R, call_id=C, tool=NAME, tool_use_id=ID
工具调用结束: request_id=R, call_id=C, tool=NAME, tool_use_id=ID, status=ok|error|timeout, result_chars=N, elapsed_ms=M[, error=Type]
```

grep 示例（把 `<R>` / `<C>` / `<ID>` 换成实际值）：

```bash
# 1. 按 request_id 拉出整条链路（所有 LLM 调用和工具调用）
grep "<R>" logs/*.log
# 只看这条请求里有哪些 call_id
grep "request_id=<R>" logs/*.log | grep -o "call_id=[^,]*" | sort -u

# 2. 按 call_id 找这次 LLM 调用的开始/结束日志，以及它触发的工具
grep "call_id=<C>" logs/*.log | grep -E "LLM 调用(开始|结束)"
grep "call_id=<C>" logs/*.log | grep "工具调用"

# 3. 按 tool_use_id 找这个工具的开始/结束日志（同名工具并行时靠它配对）
grep "tool_use_id=<ID>" logs/*.log

# 附：列出所有失败或超时的工具调用
grep "工具调用结束" logs/*.log | grep -E "status=(error|timeout)"
```

超时到回退的耗时：现场 `timeout=30`、`timeout_retries=2`，同一个 call_id 下最多有 3 次主模型超时，最坏 3×30=90 秒才切到二级模型。这期间 LLM 开始和结束日志仍各只有 1 条，结束日志里的耗时约为 90 秒。

## 防回归（日志关联）

7. **call_id 不能在 finally 里还原**：工具是在 `_call_with_retry` 返回之后才执行的，如果在 finally 里还原，工具日志里会是 `call_id=-`（`test_tool_end_call_id_matches_llm_start`、`test_exception_still_logs_end_once`）。
8. **线程池必须用 `contextvars.copy_context().run`**：不用的话，并行工具的 request_id 和 call_id 都会是 `-`（`test_threadpool_request_id_not_dash`；反例是 `test_threadpool_without_copy_context_loses_ids`）。
9. **测试不能传 `messages=[]`**：要传一条非空消息，比如 `[{"role": "user", "content": "hi"}]`，否则覆盖不到真实路径。
10. **新测试文件必须能单独跑通**：anthropic 打桩用 `sys.modules.setdefault`，不要依赖其他测试文件先导入；每个新文件要单独跑 2 次，再跑全量。
11. **`audit_api_messages` 对 tool_use 和 tool_result 两边都要查重**：同一条 assistant 消息里 tool_use id 重复，上游同样会返回 400（`test_audit_reports_duplicate_tool_use_id`、`test_audit_reports_duplicate_tool_result`）。改这段时，用 `# 配对检查：…` 那行注释定位，因为同样的 `use_ids = ...` 在文件里出现了 2 次。
12. **status 不看 error 键**：`{"error": "业务字段"}` 必须判为 ok（`test_tool_status`）。

## 遗留

- 现场二级模型 BadRequest 的根因仍需完整报错正文确认；如果清理后仍然 400，查 `sanitized_*` 日志和上游报错正文。
- anthropic 打桩分散在多个测试文件里（`sys.modules` 里放 `anthropic` 的写法，实际是 15 个文件、17 处，含本次新增的 2 个），后续统一放到 `tests/conftest.py`。
