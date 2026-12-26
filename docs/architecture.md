# 架构设计

## 1. 组件

```text
┌────────────────────────────── Web 工作台 ──────────────────────────────┐
│ 对话 / 结果表 / SQL / 引用 / 分析 / 轨迹 / 指标                      │
└───────────────────────────────┬────────────────────────────────────────┘
                                │ HTTP
┌───────────────────────────────▼────────────────────────────────────────┐
│ FastAPI                                                                │
│  ├─ 中间件：request_id、耗时、日志                                     │
│  ├─ 限流 + 并发门（429/503）                                           │
│  └─ 路由：chat / cache / kb / sql / system                            │
└───────────────────────────────┬────────────────────────────────────────┘
                                │
                     ┌──────────▼──────────┐
                     │   Orchestrator      │
                     │ 意图→缓存→模板→执行 │
                     └──┬────┬────┬────┬───┘
                        │    │    │    │
          ┌─────────────┘    │    │    └──────────────┐
          ▼                  ▼    ▼                   ▼
  IntentClassifier    SemanticCache  TemplateSelector  KnowledgeBase
  rule + DeepSeek     vector+sqlite  usage+semantic    chunk + hybrid search
                                     + DeepSeek
          │                  │             │                │
          ▼                  ▼             ▼                ▼
  SQLGenerator        Chroma/SQLite  TemplateRegistry  Chroma/SQLite
          │                              │
          ▼                              ▼
  Agent Runner ── tools ────────────► SQLExecutor ── SQLGuard ── Business DB
          │                              │
          ▼                              ▼
     DeepSeek API                 SQLOptimizer (EXPLAIN)
```

模板路径是数据查询的第一优先级：`TemplateSelector` 选择模板，`TemplateRegistry` 校验/渲染，
渲染后的 SQL 与手写 SQL 一样经过 `SQLExecutor` / `SQLGuard`。Agent 也可通过工具调用模板。

## 2. 一次数据查询时序

```mermaid
sequenceDiagram
    participant U as 用户
    participant A as FastAPI
    participant O as Orchestrator
    participant I as 意图分类器
    participant C as 语义缓存
    participant S as SchemaIndex
    participant T as TemplateSelector/Registry
    participant G as SQLGenerator/Agent
    participant E as SQLExecutor
    participant P as SQLOptimizer
    participant M as 指标库

    U->>A: POST /api/chat
    A->>A: 限流/排队
    A->>O: handle(question)
    O->>I: classify
    I-->>O: data_query / knowledge_qa / ...
    alt data_query
        O->>C: lookup(question, category)
        alt 命中且签名/版本/TTL 通过
            C-->>O: SQL + 结果快照 + 节省 token
        else 未命中
            O->>S: resolve tables
            O->>T: 选择模板并校验参数
            alt 命中模板且渲染成功
                T-->>O: 模板 SQL
                O->>E: execute_sql
            else 无模板 / 执行失败
                O->>G: Agent 工具循环或流水线
                G->>G: 工具调用/校验（可使用模板工具）
                G->>E: execute_sql
            end
            E-->>O: columns/rows/duration
            O->>P: explain + analyze
            O->>C: store(question, sql, result)
        end
    else knowledge_qa
        O->>O: KnowledgeBase.search
        O->>G: 基于引用生成回答
    end
    O->>M: record_event
    O-->>A: ChatResult
    A-->>U: answer + sql + rows + trace + analysis
```

## 3. 应用状态库

| 表 | 作用 |
| --- | --- |
| `query_cache` | 缓存条目：问题、SQL、结果 JSON、TTL、数据版本、命中/节省 token |
| `cache_meta` | `data_version`、最近失效原因 |
| `query_events` | 请求级指标：意图、缓存命中、token、延迟、错误 |
| `kb_retrieval_stats` | 知识片段检索频率 |
| `chat_messages` | 会话历史（按用户 + 会话隔离） |
| `app_users` | 内部账号、scrypt 密码哈希、角色 |
| `auth_tokens` | Bearer Token 哈希、过期时间、吊销状态 |
| `write_proposals` | 写操作提案、参数、目标快照、基线表版本、状态 |
| `write_audit` | 写操作审计：操作人、前后值、影响行数、版本、错误 |
| `table_versions` | 每张业务表的数据版本号 |
| `template_usage` | 模板成功使用次数，用于每表 Top10 候选召回 |
| `vectors` | Chroma 不可用时的 SQLite 向量兜底 |

业务库与状态库分离，业务库可切 MySQL，状态库默认本地 SQLite，便于端侧缓存与指标独立演进。

MySQL 状态库的所有 epoch 时间字段使用 `DOUBLE`，不要用 `FLOAT`：`FLOAT` 只有约 7 位有效数字，
2026 年时间戳会被截断数十秒，可能导致写提案/TTL/Token 被误判过期。启动时 `_migrate_timestamp_columns`
会自动把已有 MySQL 表的 `FLOAT` 时间列升级为 `DOUBLE`。

## 4. 语义缓存决策树

```text
lookup(question, category)
├─ 缓存关闭？ → miss
├─ 归一化问题精确匹配？
│  ├─ TTL 有效且 data_version 一致 → hit (similarity=1)
│  └─ 否则删除条目，继续
├─ 向量检索 Top5（按 category 过滤）
│  ├─ similarity < threshold → 跳过
│  ├─ 签名（指标/维度/时间/过滤）不一致 → 跳过
│  ├─ 条目过期/版本不一致 → 删除，跳过
│  └─ 通过 → hit（累加命中次数与节省 token）
└─ miss
```

问题签名示例：

| 问题 | 指标 | 维度 | 时间 | 过滤 |
| --- | --- | --- | --- | --- |
| 统计 2025 年各大区销售额并排序 | revenue | region | 2025 | — |
| 2025年各区域销售额排名 | revenue | region | 2025 | — |
| 2025年各品类销售额 | revenue | category | 2025 | — |
| 2025年各大区利润 | profit | region | 2025 | — |
| 2025年各大区销售额Top3 | revenue | region | 2025 | top:3 |
| 统计一下每个大区销售额 | revenue | region | — | — |
| 华东大区销售额 | revenue | region | — | region:华东大区 |
| 华南大区销售额 | revenue | region | — | region:华南大区 |

前两者签名一致 → 可复用；其余均不可复用。最后两者维度/指标相同，但过滤值不同，
签名会额外记录 `filters`（大区/品类/产品/客户/等级等），避免张冠李戴。

## 5. SQL 模板

模板优先决策：

```text
question
├─ 语义缓存命中 → 复用
├─ 相关表召回
├─ 每张相关表按 template_usage 取使用次数前 10 个模板
├─ 候选池做语义相似度排序 → 取 Top N 给 DeepSeek
├─ DeepSeek 选择模板并填参；返回 null 表示模板不合适
├─ 参数/渲染校验通过 → 只读执行 → template_usage +1
└─ 无候选 / 模型返回 null / 校验失败 → Agent 基于表元数据生成 SQL
   （Agent 必须 finalize_answer 提交最终 SQL）
```

模板定义不在代码中：`data/templates/library.json`。代码只负责加载、参数校验、渲染和候选召回。
换表或新增模板只改 JSON；`template_usage` 记录每个模板的成功使用次数。

渲染流程：

1. 按名称取模板，未知模板直接拒绝。
2. 参数校验与强制类型转换：
   - `enum`：白名单校验；
   - `int`：上下限裁剪（TopN / LIMIT / 库存阈值）；
   - `year`：2000-2100；
   - `date`：`YYYY-MM-DD`，起止必须成对且 start < end；
   - `recent_days`：1-3650，派生 `start_date/end_date`；
   - `string`：长度限制、去控制字符、单引号转义，只作为 SQL 字面量。
3. 根据 `year` / `recent_days` / 显式日期生成时间过滤值；`status=any` 时移除状态条件。
4. 选择方言变体（如 SQLite `strftime` / MySQL `DATE_FORMAT`）。
5. 处理条件块 `{{#if key}}...{{/if}}`，再替换变量；缺变量直接抛 `TemplateError`。
6. 渲染后的 SQL 仍交给 `SQLExecutor` → `SQLGuard` → 只读执行，模板不能绕过安全策略。

模板文件：`data/templates/library.json`；`GET /api/templates` 返回模板、使用次数与每表 Top 10。

Agent 侧：

- `list_sql_templates(query)` 按当前相关表召回候选，返回参数定义、使用次数与示例；
- `run_sql_template(template, params)` 校验、渲染、执行并累加使用次数；
- Prompt 包含相关表结构/字段/枚举值、业务口径与会话历史；模板目录不整段注入；
- `finalize_answer(final_sql)` 提交最终 SQL，系统重新执行并生成结论。

## 6. Agent 工具循环

```text
messages = [system, user(问题 + 表结构 + 业务口径)]
for step in 1..6:
    resp = LLM.chat(messages, tools)
    if resp.tool_calls:
        messages.append(assistant(tool_calls))
        for call in resp.tool_calls:
            result = runtime.call(call.name, call.arguments)
            messages.append(tool(tool_call_id, result))
            if call.name == "finalize_answer": break
    else:
        break
```

工具：`list_sql_templates` / `run_sql_template` / `search_schema` / `execute_sql` /
`explain_sql` / `search_knowledge`。

约束：

- 优先使用模板；模板无法覆盖时才手写 SQL。
- `execute_sql` 与 `run_sql_template` 内部都经过 SQLGuard，Agent 无法绕过只读限制。
- 工具结果最多返回 20 行，避免上下文膨胀。
- 达到最大步数或 Agent 未成功执行查询时，回退到确定性流水线。
- 最终回答只展示结论，SQL 与结果由 UI 单独展示，避免模型篡改数据。
- Agent 的自由文本结论不会直接返回给用户；编排层会用最终 SQL 的实际结果重新生成结论，
  防止模型引用中间诊断查询、导致回答数字与结果表不一致。

## 7. 失败与降级

| 失败点 | 行为 |
| --- | --- |
| Chroma 不可用 | 自动降级 SQLite 向量存储（`VECTOR_BACKEND=auto`） |
| Embedding 模型加载失败 | 回退 hash embedder 并告警 |
| LLM 超时/限流/余额不足 | 重试 → 明确错误；数据问题返回可读失败信息 |
| 模板无匹配 | 进入 Agent 工具循环 / 确定性流水线 |
| 模板参数非法 | 拒绝并提示允许值；可回退 Agent |
| 模板执行失败 | 记录轨迹并回退 Agent / 手写 SQL |
| 未登录/viewer 写请求 | 拒绝，不产生提案；只读查询不受影响 |
| 写提案过期/重复/非本人 | 410/409/403 拒绝 |
| 基线表版本变化 | 提案标记 stale，要求重新发起，避免覆盖 |
| 写队列满/超时 | 503，快速失败 |
| 写后缓存失效失败 | 表版本仍阻止复用；记录告警 |
| SQL 执行失败 | 携带错误信息修复一次 → 仍失败则返回错误与轨迹 |
| Agent 未执行查询 | 确定性 Text-to-SQL 流水线兜底 |
| 缓存条目过期/版本变化 | 惰性删除并重新查询 |
| 服务并发过载 | 队列满/排队超时返回 503 |
| 单用户过频 | 429 + Retry-After |

## 8. 认证、写操作与一致性

### 认证

- `app_users` 保存 scrypt 密码哈希与角色；`auth_tokens` 只保存 Token 的 SHA-256 哈希。
- 查询默认允许匿名；写操作通过 `require_editor` 强制 editor/admin。
- 管理接口通过 `X-Admin-Token` 或 admin Bearer Token 鉴权。
- 登录失败有进程内节流（5 次/5 分钟）；Token 默认 12 小时过期。

### 写操作流程

```text
POST /api/chat（editor/admin）
  → 意图 DATA_UPDATE
  → WriteRegistry.rule_select：白名单动作 + 参数提取
  → 目标行读取 + 基线表版本 → 写入 write_proposals
  → 返回提案（参数、目标当前值、SQL 预览）
POST /api/write/confirm
  → 校验归属/状态/有效期/基线版本
  → AsyncRWLock.write（独占）
  → VersionManager.bump（写前递增）
  → 业务库事务：SELECT ... FOR UPDATE → 绑定参数 UPDATE → COMMIT
  → cache.invalidate_tables
  → write_audit + 提案状态 executed
```

- 写 SQL 全部由服务端动作定义，AI 不生成写 SQL。
- 提案只能执行一次；重复确认返回 409；基线版本变化返回 409 并标记 stale。
- 写失败不会更新业务数据；版本可能已递增，缓存多失效一次是安全的。
- 写成功后的缓存失效是尽力而为；即使失效失败，表版本也会让旧缓存无法命中。

### 写锁与连接池

- 写操作通过 `AsyncRWLock.write` 独占串行；**读请求不取应用层锁**，依赖 InnoDB MVCC / SQLite WAL 快照读。
- 读的缓存一致性由“执行前表版本快照 + 写操作递增版本”保证，避免写压力下读者被写锁饿死。
- 写锁只覆盖行级冲突检查、版本递增、业务事务和提案状态；缓存清理/审计在锁释放后执行。
- 写提案用行级目标快照做乐观冲突检查：不同产品/订单可并发，只有目标行变化才 409。
- 读写使用独立 SQLAlchemy Engine：读连接设置 SQLite `query_only` / MySQL 只读会话；写连接池不复用只读会话。
- 单实例写串行由进程锁保证；多实例依赖行锁、版本与提案目标快照，建议再叠加 Redis 分布式锁。

### 表级版本

- 缓存 payload 增加 `tables` 与 `table_versions`。
- 命中时同时校验全局 `data_version` 和相关表版本。
- 写只递增受影响表的版本；其他表的缓存继续复用。
- 旧缓存没有表版本时，`invalidate_tables` 按 SQL 解析表名删除相关条目。
- 提案创建时记录基线表版本，确认前再次比较，防止覆盖别人刚提交的修改。

## 9. 扩展点

| 扩展 | 位置 |
| --- | --- |
| 微调意图分类器（本地小模型） | 实现 `BaseIntentClassifier.classify()`，替换 `HybridIntentClassifier` |
| 中文/领域 Embedding | `app/vector/embeddings.py` 新增实现，`EMBEDDING_PROVIDER` 切换 |
| 其它向量库 | 实现 `VectorStore` 协议并在 `get_vector_store` 注册 |
| 表结构优化建议 | `SQLOptimizer._table_suggestions` 扩展全文索引/汇总表/分区等规则 |
| 新增 SQL 模板 | 直接编辑 `data/templates/library.json`：增加 name/title/description/tables/params/sql/examples，无需改代码 |
| 模板候选策略 | 修改 `TemplateRegistry.candidates`（每表 Top10、语义排序、usage 权重） |
| 新增写操作 | 在 `WriteRegistry._build_actions()` 增加动作/参数，在 `WriteService._execute_action_sync` 增加事务处理，补测试 |
| 分布式写锁 | 在 `AsyncRWLock.write` 外叠加 Redis 锁或 MySQL `GET_LOCK` |
| 多租户权限 | 角色/动作加入租户维度，并在 SQL 执行前注入行级过滤 |
| 其它 LLM 提供商 | 替换 `DeepSeekClient` 的 OpenAI 兼容实现 |
| 数据源 | 修改 `BUSINESS_DB_URL` 或扩展 `SQLExecutor` dialect 分支 |
| 分布式限流 | 替换 `TokenBucketRateLimiter` / `ConcurrencyGate` 为 Redis 实现 |
| 评测 | 在 `tests/` 基础上增加固定问题集与指标断言 |
