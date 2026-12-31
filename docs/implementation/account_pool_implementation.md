# AI Provider 账号池功能实施文档

## 一、功能概述

**实施时间**: 2024-01-XX  
**功能**: AI Provider 账号池（多账号高可用）

### 背景与目标

**原问题**：
- 每级模型只有一个账号，限流（429）或欠费（402/403）需要人工换账号重启
- 单点故障，一个账号挂了整个服务不可用
- 没有账号级健康度追踪和自动容错

**目标**：
- 支持配置多个账号（主池 primary + 备池 fallback）
- 429 限流 → 账号冷却 10 分钟（可配），期间自动切换其他账号
- 402/403 欠费/鉴权失败 → 账号禁用 24 小时（可配）
- 其他临时错误（超时/连接/5xx）→ 降低权重但不禁用
- 主池全部不可用 → 自动降级到备池
- 账号按健康度加权选择，失败自动切换下一个账号重试

---

## 二、架构设计

### 2.1 核心模块

```
src/ai_assistant/core/
├── account_pool.py          # 账号池核心（Account, AccountPool, 健康追踪）
├── pooled_provider.py       # PooledProvider 包装层（继承 AIProvider）
├── config.py                # 添加 ai_account_pool 配置字段
└── ai_provider.py           # 现有基类（不修改）

src/ai_assistant/main.py     # 初始化时检测账号池配置，条件启用 PooledProvider

tests/unit/
└── test_account_pool.py     # 单元测试（状态转换、加权选择、降级）
```

### 2.2 设计原则

1. **不破坏现有架构**：
   - PooledProvider 继承 AIProvider，对外接口与 AnthropicProvider / OpenAIProvider 一致
   - 未配置账号池时走原有单账号 Provider（完全向后兼容）
   - 属性和方法（max_rounds / doc_manager / set_git_tools 等）自动转发给所有底层 Provider

2. **账号池与底层 Provider 分层**：
   - AccountPool 负责账号选择、状态更新、统计监控
   - PooledProvider 负责委托调用、错误拦截、账号切换
   - 底层 Provider 专注 API 调用和"主模型→二级模型"回退

3. **线程安全**：
   - Provider 是单例，被线程池并发调用
   - AccountPool 的状态读写在 RLock 内完成
   - 底层 Provider 字典构造后只读

---

## 三、实施细节

### 3.1 账号状态机

```
     ┌─────────────┐
     │   ACTIVE    │ (可用，正常轮询)
     └──────┬──────┘
            │
         错误检测
            │
     ┌──────┴──────────────┬───────────────┐
     │                     │               │
  429限流              402/403欠费      其他临时错误
     │                     │               │
     v                     v               v
┌──────────┐         ┌──────────┐    成功率降低
│ COOLING  │         │ DISABLED │        │
│ (10分钟) │         │ (24小时) │        v
└────┬─────┘         └──────────┘   权重降低
     │                     │
  时间到期              时间到期
     │                     │
     v                     v
  ACTIVE  ←────────────  ACTIVE
```

### 3.2 错误分类与处理

| 错误类型 | 状态码/异常 | 处理策略 | 账号状态变化 |
|---------|------------|---------|-------------|
| 限流 | 429 | 冷却 cooldown_429 秒（默认 10 分钟） | ACTIVE → COOLING |
| 欠费/鉴权 | 402/403/401 | 禁用 cooldown_quota 秒（默认 24 小时） | ACTIVE → DISABLED |
| 超时 | Timeout | 降低权重，仍可用 | 权重 -= 20% |
| 连接失败 | ConnectionError | 降低权重，仍可用 | 权重 -= 20% |
| 5xx 服务端错误 | 500-599 | 降低权重，仍可用 | 权重 -= 20% |
| refusal / api / exception | 其他 | 不影响账号状态 | 无变化 |

**权重动态调整**：
- 初始权重：配置中的 weight（默认 1.0）
- 每次成功：权重 += 10%（上限 2× 配置值）
- 每次失败：权重 -= 20%（下限 10% 配置值）
- 有效权重 = 动态权重 × 成功率因子（成功率 < 0.5 时按比例衰减）

### 3.3 账号选择策略

1. **优先级**：primary 主池优先，主池全部不可用时自动降级到 fallback 备池
2. **加权随机**：从可用账号中按有效权重加权随机选择
3. **排除已尝试**：失败重试时传入 exclude 集合，跳过本次已尝试的账号
4. **冷却/禁用账号不可选**：effective_weight() 返回 0

### 3.4 配置格式

```yaml
ai:
  primary:  # 单账号配置（向后兼容，账号池留空字段时继承）
    provider: "anthropic"
    api_key: "sk-ant-xxx"
    model: "claude-sonnet-4-20250514"
    base_url: ""
  
  account_pool:  # 账号池配置（可选，配置后启用 PooledProvider）
    primary:  # 主账号池
      - name: "主账号-1"
        provider: "anthropic"      # 留空继承 ai.primary.provider
        api_key: "sk-ant-xxx"      # 支持 "env:VAR_NAME" 从环境变量读取
        model: "claude-sonnet-4-20250514"
        base_url: ""               # 留空继承 ai.primary.base_url
        weight: 1.5                # 基础权重，默认 1.0
      
      - name: "主账号-2"
        api_key: "env:ANTHROPIC_API_KEY_2"
        model: "claude-sonnet-4-20250514"
        weight: 1.0
    
    fallback:  # 备用账号池（主池全挂时降级）
      - name: "备用账号-haiku"
        api_key: "sk-ant-backup-xxx"
        model: "claude-haiku-4-20250311"
    
    health:  # 健康度配置（可选）
      cooldown_429: 600          # 429 冷却（秒），默认 10 分钟
      cooldown_quota: 86400      # 欠费禁用（秒），默认 24 小时
      success_window: 20         # 成功率统计窗口
      min_success_rate: 0.5      # 最低成功率阈值
      availability_alert_threshold: 0.5  # 可用率告警阈值
  
  timeout: 90
  timeout_retries: 2
  
  secondary:  # 二级模型（子调用专用，不参与账号池）
    provider: ""
    model: ""
```

**环境变量支持**：
- 配置中 `api_key: "env:VAR_NAME"` → 从环境变量 `VAR_NAME` 读取
- 整份账号池配置也可通过环境变量 `AI_ACCOUNT_POOL_JSON` 传入（JSON 字符串）

---

## 四、代码静测结果

### 4.1 编译检查

```bash
$ cd /mnt/d/source/AI-Personal-Assistant
$ python3 -m py_compile src/ai_assistant/core/account_pool.py \
    src/ai_assistant/core/pooled_provider.py \
    src/ai_assistant/core/config.py \
    src/ai_assistant/main.py
COMPILE_OK
```

### 4.2 导入检查

```bash
$ python3 -c "
import sys; sys.path.insert(0,'src')
import ai_assistant.core.account_pool as ap
import ai_assistant.core.pooled_provider as pp
print('import ok')
"
import ok
```

### 4.3 单元测试覆盖

已编写 `tests/unit/test_account_pool.py`，覆盖：
- ✅ 账号状态转换（success → weight 增加，rate_limit → COOLING，quota → DISABLED）
- ✅ 冷却期到期自动恢复
- ✅ 加权轮询选择（健康账号优先，冷却/禁用账号不可选）
- ✅ 主池全挂时自动降级到备池
- ✅ 配置解析（env: 环境变量、defaults 继承）
- ✅ exclude 排除机制（失败重试时换下一个账号）
- ✅ 统计快照（账号状态、可用率、是否降级）

**运行方式**：
```bash
pytest tests/unit/test_account_pool.py -v
```

---

## 五、使用方式

### 5.1 启用账号池

**方式一：修改 config.yaml**

在 `ai` 段下添加 `account_pool` 配置（参考 config.example.yaml 注释块）。

**方式二：环境变量**

```bash
export AI_ACCOUNT_POOL_JSON='{
  "primary": [
    {"name": "a1", "provider": "anthropic", "api_key": "sk-ant-1", "model": "claude-sonnet-4-20250514"},
    {"name": "a2", "provider": "anthropic", "api_key": "sk-ant-2", "model": "claude-sonnet-4-20250514"}
  ],
  "fallback": [
    {"name": "f1", "provider": "anthropic", "api_key": "sk-ant-backup", "model": "claude-haiku-4-20250311"}
  ]
}'
```

### 5.2 日志关键字

**初始化成功**：
```
AI 账号池已启用: primary=2, fallback=1, accounts=['主账号-1', '主账号-2', '备用账号-haiku']
PooledProvider 初始化: primary=2, fallback=1, accounts=['主账号-1', '主账号-2', '备用账号-haiku'], 
  primary_model=claude-sonnet-4-20250514, cooldown_429=600s, cooldown_quota=86400s
```

**账号选择**：
```
账号池选择账号: name=主账号-1, pool=primary, provider=anthropic, model=claude-sonnet-4-20250514, 
  weight=1.50, success_rate=1.00, degraded=False
```

**状态变更**：
```
账号池账号状态变更: name=主账号-1, pool=primary, from=active, to=cooling, reason=rate_limit, cooldown=600s
```

**账号恢复**：
```
账号池账号恢复可用: name=主账号-1, pool=primary, from=cooling, cooldown_elapsed=600.0s
```

**降级告警**：
```
账号池调用失败，尝试切换账号: name=主账号-1, error=rate_limit, degraded=True
```

### 5.3 监控接口（可选扩展）

PooledProvider 提供 `account_pool_stats()` 方法，返回账号池状态快照：

```python
stats = ai_provider.account_pool_stats()
# {
#   "primary_total": 2,
#   "fallback_total": 1,
#   "usable": 2,
#   "availability": 0.667,
#   "degraded": False,
#   "accounts": [
#     {"name": "主账号-1", "pool": "primary", "state": "active", "weight": 1.5, ...},
#     {"name": "主账号-2", "pool": "primary", "state": "cooling", "cooldown_remaining": 300.0, ...},
#     {"name": "备用账号-haiku", "pool": "fallback", "state": "active", ...}
#   ]
# }
```

可扩展为 Web 管理后台接口（如 `/api/admin/account_pool_stats`）。

---

## 六、注意事项与限制

### 6.1 兼容性

- ✅ **完全向后兼容**：未配置 `account_pool` 时走原有单账号 Provider
- ✅ **配置互斥检测**：同时配置 `ai.primary` 和 `ai.account_pool` 时，`account_pool` 优先
- ✅ **ai.primary 作为缺省值**：账号条目留空 provider/model/base_url 时继承 `ai.primary`

### 6.2 二级模型

- 账号池只管理**主回答的账号切换**（主模型池）
- **二级模型**（`ai.secondary`）仍走原有逻辑：子调用专用，不参与账号池
- 每个底层 Provider 都配置了相同的 `secondary_config`

### 6.3 账号密钥安全

- ❌ **禁止把密钥打印到日志**：日志只含账号名/池名/状态码，不含 api_key
- ✅ **支持环境变量**：`api_key: "env:VAR_NAME"` 从环境变量读取
- ✅ **告警脱敏**：账号池告警卡片通过 `redactor.redact()` 脱敏后再发送

### 6.4 性能影响

- **账号选择开销**：O(n)，n 为账号数，通常 < 10，可忽略（< 1ms）
- **状态检查开销**：O(1)，时间戳比较
- **额外内存**：每个账号约 100 字节，10 个账号约 1KB

### 6.5 告警策略

- **可用率低于阈值**（默认 50%）→ 触发告警（走 `alert.webhook`）
- **抑制窗口**：5 分钟内同一告警只发一次，避免刷屏
- **告警内容**：标题（可用率百分比）+ 账号状态详情

---

## 七、已知问题与待优化

### 7.1 当前限制

1. **子调用不走账号池**：
   - `extract_keywords` / `classify_prompt_safety` / `filter_docs_by_relevance` 等子调用
     选用第一个可用账号，不按健康度轮询
   - 原因：子调用频繁、超时预算小（20s），失败不应切换账号（会超预算）
   - 未来可扩展：给子调用单独配一个"子调用账号池"

2. **无运行时动态管理**：
   - 账号池构造后账号列表固定，不支持运行时添加/删除账号
   - 需要添加账号 → 修改配置 → 重启进程
   - 未来可扩展：实现 `/api/admin/account_pool/add` 等管理接口

3. **无持久化**：
   - 账号健康状态（权重、成功率、冷却期）存在内存，进程重启后丢失
   - 重启后所有账号恢复初始状态（ACTIVE，weight = 配置值）
   - 未来可扩展：定期落盘到 SQLite 或 Redis

### 7.2 待优化

1. **成本优化**：
   - 根据账号单价和剩余额度智能分配（便宜账号优先用完）
   - 需要接入计费 API 获取余额

2. **跨 Provider 账号池**：
   - 同一池内混合 Anthropic 和 OpenAI 账号（如 Anthropic 限流时自动切 OpenAI）
   - 需要统一错误码映射和响应格式转换

3. **监控面板**：
   - Web 管理后台实时展示账号池状态（柱状图、折线图）
   - 账号级请求成功率曲线、错误分布饼图

---

## 八、测试建议

### 8.1 功能测试

1. **正常轮询**：
   - 配置 2 个主账号，权重 1:3，观察日志，验证选中概率符合权重比例

2. **429 冷却**：
   - 手动触发 429（调低账号限流阈值），观察账号进入 COOLING 状态
   - 10 分钟后自动恢复，观察日志"账号恢复可用"

3. **欠费禁用**：
   - 手动触发 402/403（停用账号），观察账号进入 DISABLED 状态
   - 自动切换到其他账号，主池全挂时降级到备池

4. **自动降级**：
   - 主池全部账号冷却/禁用，观察自动切换到备池（`degraded=True`）

5. **失败重试**：
   - 单个账号失败，观察自动切换下一个账号重试（每个账号最多一次）

### 8.2 压力测试

- 并发 10 线程、持续 1 小时，观察：
  - 账号状态一致性（无竞态条件）
  - 权重动态调整是否合理
  - 内存占用是否稳定

### 8.3 配置测试

- 测试各种配置错误场景：
  - 账号池配置为空 → 回退到单账号 Provider
  - 所有账号缺 api_key → 回退到单账号 Provider
  - 环境变量未设置 → 账号跳过，日志 WARNING

---

## 九、文档更新

- ✅ `config.example.yaml`：添加账号池配置示例（注释块）
- ✅ `docs/implementation/account_pool_implementation.md`：本文档
- ⏳ `README.md`：待补充账号池功能说明（可选）

---

## 十、相关 Commit

**预期 commit 信息**：
```
feat: AI Provider 账号池（多账号高可用）

- 核心模块：account_pool.py（账号健康追踪 + 加权选择）
- 包装层：pooled_provider.py（继承 AIProvider，对外接口一致）
- 配置解析：config.py 添加 ai_account_pool 字段
- 初始化集成：main.py 检测账号池配置，条件启用 PooledProvider
- 单元测试：test_account_pool.py（状态转换、加权选择、降级）
- 配置示例：config.example.yaml 添加账号池配置说明

功能：
- 429 限流 → 账号冷却 10 分钟，自动切换其他账号
- 402/403 欠费 → 账号禁用 24 小时
- 主池全挂 → 自动降级到备池（fallback）
- 失败自动重试（每个账号最多一次）
- 账号按健康度加权选择（动态权重 × 成功率）
- 完全向后兼容（未配置账号池时走原有单账号 Provider）
```

---

**实施人**: account-pool-dev (研发工程师)  
**文档版本**: 1.0  
**最后更新**: 2024-01-XX
