# 主模型超时重试与二级模型回退

## 背景

以前主模型失败后会在主模型上重试，或先重试再回退二级模型。现在改为：主模型失败后直接切到二级模型，重试一律走二级模型。

## 行为（`AnthropicProvider._call_with_retry_core`）

**核心规则（主模型失败后不再原地重试，重试一律走二级模型）：**

1. **主模型遇到 timeout（APITimeoutError）**：直接切到二级模型，在二级模型上最多重试 `timeout_retries` 次（默认 2）
2. **主模型遇到其他任何错误（403、429、5xx、连接失败、400 等）**：直接切到二级模型，重试 1 次

**没配二级模型，或二级模型和主模型相同时：**
- timeout：在主模型上重试 `timeout_retries` 次
- 其他错误：在主模型上重试 1 次

| 场景 | 配了二级模型 | 没配二级模型 |
|---|---|---|
| APITimeoutError | 主模型 1 次 → 二级模型最多 `timeout_retries` 次 | 主模型最多 `1 + timeout_retries` 次，每次间隔 2s |
| 403/429/5xx/连接失败 | 主模型 1 次 → 二级模型 1 次 | 主模型最多 2 次，间隔 2s |
| 400/auth/quota 等 | 主模型 1 次 → 二级模型 1 次（如果 400 相关） | 主模型 1 次，不重试 |

**其他规则：**
- 二级模型也失败时，以主模型的原错误结束，不级联
- 熔断计数：每条请求只在放弃主模型时记 1 次失败，不随重试次数累加
- 熔断期直接走二级模型；二级失败后回到常规路径
- 图片被拒（400 且错误信息含图片关键字）：先把图片换成说明文字再重试，这条在上面规则之前执行
- 告警只在二级模型也失败后才发，主模型第一次失败不告警

## 配置

```yaml
ai:
  timeout: 30  # 单次请求超时（秒）
  timeout_retries: 2   # timeout 后在二级模型上的重试次数，默认 2
```

- 不配这个键时默认为 2，现场旧的 `config.yaml` 不用改
- 值不合法或为负数时回落到 2
- **现场 timeout=30 时最坏延迟**：30 (主模型) + 2×30 (二级重试) = **90 秒**
- 旧配置 `timeout: 90, timeout_retries: 2` 时最坏：90 + 2×90 = 270 秒

## 涉及文件

- `src/ai_assistant/core/config.py`：`ai_timeout_retries`
- `config.example.yaml`：`ai.timeout_retries`
- `src/ai_assistant/main.py`：构造 AnthropicProvider 时传入
- `src/ai_assistant/providers/anthropic_provider.py`：构造参数 + 重试循环

## 防回归（复现步骤）

测试文件：`tests/unit/test_model_mutual_fallback.py`

1. **主模型 403，二级模型 1 次成功**（`test_main_answer_primary_fails_falls_back_to_secondary`）：主模型调 1 次，二级模型调 1 次。
2. **主模型 403，二级模型也失败**（`test_main_answer_primary_403_secondary_also_fails`）：主模型调 1 次，二级模型调 1 次，metadata 里有 `primary_error` 和 `secondary_error`。
3. **主模型 timeout，二级模型第 1 次 timeout、第 2 次成功**（`test_main_answer_timeout_primary_then_secondary_succeeds`）：主模型调 1 次，二级模型调 2 次。
4. **主模型 timeout，二级模型 2 次都 timeout**（`test_main_answer_timeout_all_retries_fail`）：主模型调 1 次，二级模型调 2 次，返回 timeout 错误。
5. **没配二级模型时**（`test_main_answer_no_secondary_timeout_retries_on_primary`）：timeout 在主模型上重试 2 次（共 3 次调用），403 重试 1 次（共 2 次调用）。
6. **主模型第一次失败时不发告警**（`test_main_answer_primary_first_failure_no_alert`）：主模型失败、二级成功时，metadata 中没有 error。
7. **子调用回退**（`test_subcall_secondary_fails_falls_back_to_primary`）：二级模型超时 → 用主模型重试一次成功。

## 回退请求清理（`sanitize_for_secondary` / `prepare_secondary_kwargs`）

回退到二级模型前不再原样转发 `api_kwargs`，常规回退（`_call_secondary_fallback`）和熔断期直连二级都先清理：

- `image` 块（含 `tool_result.content` 内嵌的）→ 占位文本 `[图片：当前回退模型不支持图片输入，已省略]`
- `thinking` / `redacted_thinking` 块 → 丢弃
- 带 `tools` 时固定显式设置 `thinking={"type": "disabled"}`（无配置开关）
- 清理后 content 为空 → 补占位文本，避免空 content 400
- 不修改入参（深拷贝）；常规回退还会过 `audit_api_messages` 自检，不通过就不发二级，抛回主模型原错误
- 日志字段 `sanitized_image` / `sanitized_thinking` / `thinking_disabled` 记录清理与 thinking 策略

## 二级模型 thinking 模式 400（2026-12-21 现场 request_id=c0c41ec5b475）

### 现象
Agentic 模式主模型 claude-sonnet-5-5 超时（APITimeoutError，约 90s），回退 deepseek-flash（`https://api.deepseek.com/anthropic`）后每次立即 400（elapsed_ms=257 / 123）：
`The content[].thinking in the thinking mode must be passed back to the API.`
重试耗尽后以主模型超时错误结束，用户拿到失败结果。

### 根因
1. DeepSeek Anthropic 兼容端点对 deepseek-flash / deepseek-v4-pro **默认开启 thinking 模式**（请求不传 `thinking` 时也是开启的）。
2. thinking 模式下，请求只要带 `tools`，就要求把历史 assistant 消息的 `thinking` 块原样回传；缺失且无法按工具调用 ID 恢复时直接返回 400。
3. 回退请求复用主模型的 `api_kwargs`（同一份 messages + tools）。主模型路径的历史里本来就没有 thinking 块：`collect_assistant_content` 只回传 text/tool_use，`sanitize_for_secondary` 也会丢弃 thinking 块，因此 `sanitized_thinking=0` 表示“没有可回传的块”，而不是清理掉了。
4. 400 发生在服务端请求校验阶段，所以发出即返回，与网络无关；外层按 timeout 类型反复重试二级仍同样 400。

### 修复
回退到二级模型且请求带 `tools` 时固定显式传 `thinking={"type": "disabled"}`（`prepare_secondary_kwargs`，无配置开关），走非 thinking 模式后不再要求回传 thinking 块。只在深拷贝出的回退参数上设置，主模型请求保持原样；不带 `tools` 的普通问答回退不注入。

### 复现步骤
1. 配置主模型（带 tools 的 Agentic/Operations 模式）与二级模型 deepseek-flash（DeepSeek Anthropic 端点）
2. 构造一轮带 `tools`、历史含 assistant `tool_use` 但无 `thinking` 块的请求
3. 模拟主模型 APITimeoutError，观察回退请求：未关闭 thinking 时二级立即 400；关闭后成功

### 防回归注意点
1. 回退请求带 `tools` 时必须显式关闭 secondary thinking；不带 `tools` 的普通问答回退保持原样
2. 常规回退与熔断期直连二级两条路径共用 `prepare_secondary_kwargs`，不要只改一处
3. 不得给主模型请求注入 `thinking`，也不得修改原始 `api_kwargs`
4. 测试：`tests/unit/test_secondary_thinking_fallback.py`

## 主模型响应含 thinking 块时的处理（日志兼容）

主模型请求未传 `thinking` 参数，但上游（兼容网关/模型默认）仍可能返回 `thinking` 块。`collect_assistant_content` 仍**不回传**这类块（请求体行为不变，主模型历史保持原样），但将 `thinking` / `redacted_thinking` 视为已知不回传块：

- 不再进入“响应内容异常”WARNING（Agentic / Operations 循环的 `collect_notes` 为空）
- 每次调用汇总一条 INFO：`thinking 类块` 数量、`redacted_thinking` 数量、`has_signature` 布尔值（不打印思考正文）
- 真正未知的块类型仍保留 WARNING `block[N] 类型 X 未被处理，不回传`
- 二级回退照旧由 `sanitize_for_secondary` 剥离 thinking 块，并对带 `tools` 请求固定注入 `thinking={"type": "disabled"}`

测试：`tests/unit/test_anthropic_api_diagnostics.py::TestCollectAssistantContent`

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

**二级模型日志**：每次调用二级模型都会打日志，包含 call_id、错误类型、elapsed_ms。最终失败时 metadata 里 `primary_error` 和 `secondary_error` 分开记。

日志格式：

```
{mode} 模式 LLM 调用开始: call_id=C, model=..., messages=N, tools=N
{mode} 模式主模型失败，回退二级模型重试 1 次: request_id=R, fallback_from=主模型, fallback_to=二级模型, error=错误类型
{mode} 模式二级模型回退成功: request_id=R, fallback_from=主模型, fallback_to=二级模型, elapsed_ms=M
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

超时到回退的耗时：现场 `timeout=30`、`timeout_retries=2`，同一个 call_id 下主模型 1 次超时（30秒）+ 二级模型最多 2 次超时（2×30=60秒），最坏 90 秒。这期间 LLM 开始和结束日志仍各只有 1 条，结束日志里的耗时约为 90 秒。

## 防回归（日志关联）

7. **call_id 不能在 finally 里还原**：工具是在 `_call_with_retry` 返回之后才执行的，如果在 finally 里还原，工具日志里会是 `call_id=-`（`test_tool_end_call_id_matches_llm_start`、`test_exception_still_logs_end_once`）。
8. **线程池必须用 `contextvars.copy_context().run`**：不用的话，并行工具的 request_id 和 call_id 都会是 `-`（`test_threadpool_request_id_not_dash`；反例是 `test_threadpool_without_copy_context_loses_ids`）。
9. **测试不能传 `messages=[]`**：要传一条非空消息，比如 `[{"role": "user", "content": "hi"}]`，否则覆盖不到真实路径。
10. **新测试文件必须能单独跑通**：anthropic 打桩用 `sys.modules.setdefault`，不要依赖其他测试文件先导入；每个新文件要单独跑 2 次，再跑全量。
11. **`audit_api_messages` 对 tool_use 和 tool_result 两边都要查重**：同一条 assistant 消息里 tool_use id 重复，上游同样会返回 400（`test_audit_reports_duplicate_tool_use_id`、`test_audit_reports_duplicate_tool_result`）。改这段时，用 `# 配对检查：…` 那行注释定位，因为同样的 `use_ids = ...` 在文件里出现了 2 次。
12. **status 不看 error 键**：`{"error": "业务字段"}` 必须判为 ok（`test_tool_status`）。

## Bug 总结

### 现象
主模型偶发超时后会立即回退到二级模型（DeepSeek），二级模型在请求带图片块时可能直接报 BadRequest。

### 根因
1. 旧实现：主模型 `APITimeoutError` 后立即回退二级模型，没有在主模型上重试
2. 偶发的网络抖动导致主模型超时，本来重试就能成功，却切到了不支持图片的二级模型
3. 主模型失败后会在主模型上重试或先重试再回退，增加了延迟和复杂度

### 复现步骤
1. 配置主模型（如 Claude）和二级模型（如 DeepSeek）
2. 发送带图片的请求
3. 模拟主模型超时（如网络抖动）
4. 观察是否切到二级模型并失败

### 防回归注意点
1. **主模型失败后直接切二级**：主模型任何错误都不再在主模型上重试，直接切到二级模型
2. **二级模型日志必须完整**：每次调用都要打 call_id、错误类型、elapsed_ms，失败时 metadata 里分开记 primary_error 和 secondary_error
3. **告警只在二级也失败后才发**：主模型第一次失败不告警，避免误报
4. **timeout_retries 含义改变**：从"主模型上的重试次数"改为"二级模型上的重试次数"
5. **没配二级模型的兼容**：timeout 在主模型上重试 timeout_retries 次，其他错误重试 1 次
6. **图片降级优先执行**：图片被拒时先换成占位文本再重试，这条在主回退规则之前执行

## 遗留

- 现场二级模型 BadRequest 根因已确认并修复（见上文“二级模型 thinking 模式 400”）
- anthropic 打桩分散在多个测试文件里（`sys.modules` 里放 `anthropic` 的写法，本次新增的防回归测试也沿用该方式），后续统一放到 `tests/conftest.py`。
