# 近期历史关联（用户最近 N 分钟提问自动关联）

## 功能

飞书和 web 的登录用户提问时，查询该用户最近 30 分钟的问答，让大模型判定本次提问与哪几轮相关。相关的轮次注入本次回答的上下文，并在回复末尾标注，用户不需要手动引用历史消息。

## 流程（`AIProvider.call()`，提示词攻击检测通过之后）

1. **触发条件**：`source` 为 `feishu` 或 `web`，有 `user_id`，配置开启。
2. **查候选**（`RecentHistoryRelevance.get_recent_candidates`）：
   - 飞书：同一 `user_id` + 同一 `session_id`（chat_id）。用户私聊里问过的内容不能被带进群聊回答，群里其他人会看到。没有 chat_id 时不查。
   - web：只按 `user_id`。web 是个人登录页面，没有旁观者；前端新开会话会换 session_id，按会话过滤会让功能失效。
   - 时间窗口 `time_window_minutes`，取最近 `max_candidates` 条，按时间升序编号。
   - 排除与当前 `context_key` 相同的记录：引用追问时这些轮次已经通过引用链重建进了 messages，不重复注入。
   - 当前这条提问在 `call()` 结束时才入库，不会出现在候选里。
3. **候选为空就结束**，不发任何额外调用。
4. **判定子调用**（`_call_relevance_subcall`）：输入编号候选（问题、回答各截断 150 字）和当前提问，输出 `{"related": [编号]}`。标准从严：同一话题追问、同一系统或报错的继续排查、明确指代（"刚才那个"）才算相关，拿不准判无关。
   - Anthropic：复用 `_call_subcall(subcall="recent_history_relevance", max_tokens=100)`，带 prefill。
   - OpenAI 兼容接口：不发 prefill，返回值用 `_join_prefill` 拼回，兼容网关返回完整 JSON。
5. **注入**（`inject_history_turns`）：相关轮次以 user/assistant 消息对插到最后一条 user 消息之前，回答完整注入，问题+回答总长受 `max_inject_chars` 限制。
   - 不用 system 角色：Anthropic Messages API 不接受 messages 里的 system，会 400。
   - 不拼进当前消息文本：模式判定（`/运维`、斜杠指令）看的是当前消息开头。
   - 插入点前一条不是 assistant 时放弃注入，保证严格交替。
   - 返回新列表，不修改调用方传入的 messages。
6. **标注**：注入成功时，返回给用户的回复末尾追加 `📎 已关联您的历史提问：10:00 智慧法庭部署后页面打不开`。存进 chat_history 的 answer 不带标注，避免标注进入下一次候选。

## 约束（防止已修过的 bug 复发）

- 只影响"注入什么历史"，不影响模式判定，不引入任何按 session 保持的状态。
- 不跨用户取历史。
- 候选和判定结果只放 `call()` 的局部变量；`set_recent_history_relevance` 只注入无状态服务。provider 是单例，被线程池并发调用。
- 任何一步异常、JSON 解析失败、编号越界都当作无关联，正常回答，只打 warning。判定子调用失败不触发 AI 失败告警。
- 日志不打用户提问和回答原文。

## 配置（`config.yaml`）

```yaml
context:
  # ... 其他 context 配置项 ...
  recent_history:
    enabled: true
    time_window_minutes: 30
    max_candidates: 10
    max_inject_chars: 2000
```

`Config` 新增 `context_recent_history` 字段（从 `context.recent_history` 读取），`main.py` 读取后构造 `RecentHistoryRelevance` 并注入 `AIProvider`。

## 覆盖范围

| 入口 | 是否生效 |
|------|----------|
| 飞书 webhook（`main.py:_process_event`） | 生效 |
| web（`webhook_server.py`，本次补传 `user_id`/`user_name`） | 生效 |
| 飞书轮询路径（`main.py:_handle_trigger`，未传 user_id） | 不生效 |
| 微信 | 不生效 |

三个通道（Anthropic RAG、Anthropic Agentic、OpenAI）都经过 `call()`，注入发生在 `send_message` 之前。

## 开销

只有用户在窗口内确实有历史时才多一次判定调用，输入为 10 条以内的截断摘要，输出几十个 token。实际触发率和耗时需要上线后看日志 `近期历史关联: 候选 N 条，判定相关 M 条`。

## 测试

- `tests/unit/test_recent_history_relevance.py`：候选过滤与排除、web 只按用户过滤、解析与 fail-open、注入长度上限。
- `tests/integration/test_recent_history_call_integration.py`：走真实 `call()`，断言判定子调用发出、多段回答完整注入、无 system 且严格交替、回复带标注、入库不带标注；判无关不注入；无候选不发子调用；Anthropic、OpenAI 子调用参数。
- 红灯验证：把 subcall 名改回、去掉注入调用，对应测试变红。

## 需上线实测

1. 模型判定是否准确：同话题追问、换话题、"刚才那个"。
2. 飞书卡片和 web 页面上标注的显示效果。
3. 注入历史后回答质量是否被干扰。
