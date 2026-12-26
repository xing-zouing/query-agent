# AISQL · 轻量企业数据查询与知识问答智能体

在同一个 FastAPI 工作台中用自然语言查询业务指标，检索企业文档并查看引用。默认使用 SQLite 和字符 n-gram 哈希向量，不下载模型权重。配置云端 API 后，可为复杂查询启用 Text-to-SQL 与工具调用。

离线模式执行受控 SQL 模板，并用检索片段回答知识问题。Chroma 和 MySQL 都是可选后端。项目定位及简历文案见 [项目介绍](docs/project_introduction.md)。

---

## 1. 能力概览

| 能力 | 实现 |
| --- | --- |
| 意图识别与路由 | 本地规则和会话上下文区分数据查询、知识问答、受控修改、闲聊和澄清。云端模式下低置信问题交给模型分类 |
| SQL 模板优先 | 离线规则匹配常用报表并填参。云端模式在候选模板中选模板和填参，模板未覆盖时进入 Agent / Text-to-SQL |
| 数据查询 | Agent 自主调用 `search_schema` / `execute_sql` / `explain_sql` / `search_knowledge` 与模板工具；失败可自动修复 SQL；确定性流水线兜底 |
| 认证与权限 | 公司内部账号 + Bearer Token；角色 `viewer` / `editor` / `admin`；scrypt 密码哈希；查询默认开放，写操作必须 editor/admin |
| 受控写操作 | 4 个白名单动作（订单状态、产品价格、产品库存、客户等级）；提案 → 人工确认 → 参数绑定执行；写操作审计 |
| 读写一致性 | 写操作串行化，查询通过 WAL/MVCC 读取。读写连接分开，应用内写操作递增相关表版本，写期间的读取结果不进入共享缓存 |
| SQL 安全 | 仅允许单条 `SELECT/WITH`；屏蔽 DML/DDL、系统表、文件读写、危险函数；自动补 `LIMIT`；SQLite 超时中断 / MySQL `MAX_EXECUTION_TIME`；强制只读连接 |
| 语义缓存 | SQLite 向量检索或 Chroma 召回候选，状态库与类别目录保存结果。问题签名、TTL、数据版本校验通过才复用。离线模式额外比对生成的模板 SQL |
| RAG 知识库 | Markdown 分块 + 目录摘要块 + 向量召回 + IDF 词面混合重排；回答带来源引用；检索频率统计与定期清洗 |
| SQL 优化 | `EXPLAIN` 计划解析 + 全表扫描识别 + 索引建议（自动排除已有索引）+ 改写建议；可选 LLM 深度分析 |
| 多用户并发 | 按用户令牌桶限流、全局信号量 + 有界排队、数据库连接池、请求超时；429/503 快速失败 |
| 可观测性 | 请求记录包含意图、缓存命中、token、耗时和错误。离线请求的模型 token 为零，缓存开关对照由独立评测脚本运行 |
| 前端 | 无构建依赖的单页工作台：对话列表/新建/切换/删除、登录/角色、结构化结果表、CSV 导出、SQL、引用、写提案确认、执行轨迹、SQL 优化建议、实时指标 |

---

## 2. 架构

```mermaid
flowchart LR
    UI[Web 工作台] --> API[FastAPI]
    API --> RL[按用户限流 + 有界排队]
    RL --> IR[意图分类器<br/>规则 + DeepSeek]
    IR -->|data_query| SC{语义缓存}
    SC -->|命中| API
    SC -->|未命中| TS[模板选择器<br/>按表高频 + 语义召回<br/>+ DeepSeek 填参]
    TS -->|匹配模板| TR[Template Registry<br/>参数校验 / 渲染]
    TR --> G[SQL Guard]
    TS -->|无匹配/失败| AG[Agent / Text-to-SQL]
    AG -->|模板工具| TR
    AG -->|工具调用| LLM[DeepSeek API]
    AG --> VDB[(SQLite 向量检索 / Chroma)]
    G --> BDB[(业务库<br/>SQLite / MySQL)]
    IR -->|knowledge_qa| RAG[RAG 检索]
    RAG --> VDB
    TS --> OPT[SQL 开销分析]
    AG --> OPT
    API --> M[(指标 / 会话 / 缓存索引)]
```

离线数据请求先解析模板，确定查询口径后查缓存。未命中时校验参数并生成 SQL，经只读执行器查询数据库，再展示表格、结果摘要和 EXPLAIN 建议。无法完整解析的请求会反问。

云端模式在缓存未命中后检索候选模板并调用模型填参。模板覆盖不到时进入有限步数的工具循环，或直接走 Text-to-SQL 流水线。Agent 提交最终 SQL 后，系统根据该 SQL 的实际结果总结。

更详细的设计说明见 [`docs/plan.md`](docs/plan.md) 与 [`docs/architecture.md`](docs/architecture.md)。

---

## 3. 快速开始

### 3.1 环境

- Python 3.10+
- 无需安装 MySQL（默认 SQLite）
- 可选：Docker（用于 MySQL）

```bash
cd /home/yxk/AISQL

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 3.2 初始化演示数据与向量库

```bash
python -m scripts.bootstrap
```

该命令会：

- 创建 `data/business.db`（8 张业务表：客户、产品、订单、明细、回款、员工、大区、品类）
- 写入约 900 笔订单、2252 条明细、787 条回款
- 建立业务状态库 `data/app.db`
- 将业务表结构写入向量集合 `schema_tables`
- 摄入 `data/knowledge/*.md` 到向量集合 `knowledge_base`

演示库可用 `--reset` 重建。该操作会重置业务演示数据和缓存，只用于可丢弃的测试库。

```bash
python -m scripts.bootstrap --reset
```

### 3.3 可选的模型和向量后端

```bash
# 可选，仅当需要 Chroma 时安装
pip install -r requirements-chroma.txt
VECTOR_BACKEND=chroma EMBEDDING_PROVIDER=hash bash scripts/start.sh
```

默认的 `auto` 会沿用已有的 Chroma 索引，新环境走 SQLite。指定 `VECTOR_BACKEND=sqlite` 可强制用 SQLite，并从本地 Markdown 重建缺少的知识索引；原 Chroma 文件会保留。

填写 `.env` 中的 `DEEPSEEK_API_KEY` 可启用云端模式，模型和兼容端点由 `DEEPSEEK_MODEL`、`DEEPSEEK_BASE_URL` 配置。若已有 Key 但本次只跑本地，启动时设置 `LLM_OFFLINE=true`。单独的 `LLM_MOCK=true` 用于模拟测试。

### 3.4 启动

```bash
LLM_OFFLINE=true VECTOR_BACKEND=sqlite EMBEDDING_PROVIDER=hash bash scripts/start.sh
```

打开 <http://127.0.0.1:8000>，或查看 API 文档 <http://127.0.0.1:8000/docs>。

首次启动会自动完成 schema 索引；若知识库为空也会自动摄入。

---

## 4. 核心设计

### 4.1 意图路由

- 高置信规则（问候、明确的指标/政策问法）直接返回，避免不必要的大模型调用。
- 云端模式下，低置信问题才交给模型输出 JSON 分类结果；离线模式沿用本地分类，覆盖不了的请求进入澄清。
- 业务域（sales/customer/product/finance/hr/general）同时作为缓存分区键。

实现在 `app/agent/intent.py`。

### 4.2 SQL 模板优先与工具填参

离线模式完整匹配问句后才填参。可试 `2025年各大区销售额`、`销售额Top10的产品有哪些`、`客户总数是多少`、`哪些在售产品库存低于10`。支持自然年和常用日期窗、已知大区、库存阈值等明确参数。复杂多步报表需要云端模式。

自由生成 SQL 对复杂/模糊问题仍有波动。系统把高频、口径固定的查询沉淀为**外部受控模板**，模型只负责“选模板 + 填参数”。

```text
问题
 ├─ 语义缓存命中 → 复用
 ├─ 相关表召回 + 模板语义召回
 │   └─ 每个表按使用次数取前 10 个模板 → 语义排序 → 候选
 ├─ DeepSeek 从候选中选择模板并填参 → 校验 → 渲染 SQL → 只读执行
 ├─ 无候选 / 模型认为不合适 → Agent 手写 SQL（Prompt 注入表元数据）
 └─ Agent 完成后 finalize_answer 提交最终 SQL → 基于实际结果生成结论
```

模板清单（初始 8 个，全部来自 `data/templates/library.json`，修改模板不需要改代码）：

| 模板 | 适用问题 | 关键参数 |
| --- | --- | --- |
| `sales_summary` | 整体销售额、毛利、订单数、客单价、销量 | `status` / `year` / 日期 / `region` / `category` / `industry` / `channel` / `customer_level` / 客户 / 产品 / 销售员 |
| `sales_by_dimension` | 按大区/品类/产品/月份/行业/渠道/等级/销售员/客户分组与排行 | `dimension`（必填）/ `rank_by` / `top_n` / 时间与过滤条件 |
| `order_extremum` | 按单笔订单聚合的销售额/毛利/销量极值与排行 | `metric` / `direction` / `top_n` / 时间与过滤条件 |
| `customer_count` | 客户总数，或按行业/大区/等级分布 | `dimension` / 时间 / 过滤条件 |
| `inventory_low` | 低库存产品清单 | `stock_threshold` / `top_n` / 品类 / 产品 |
| `payment_summary` | 按支付方式统计成功回款 | `year` / 日期 |
| `employee_department_stats` | 部门员工数、平均/最低/最高薪资 | `department` |
| `recent_orders` | 最近订单明细 | `status` / `limit` / 时间 / 大区 / 客户 |

模板参数与安全：

- 参数只允许 `enum` / `int` / `year` / `date` / `recent_days` / 受限字符串；服务端校验类型、枚举、日期区间与上下限。
- 字符串参数做单引号转义，只作为 SQL 字面量，不支持模型传入 SQL 片段；未知参数忽略，必填缺失直接拒绝。
- 模板支持条件块（`{{#if ...}}`）与 SQLite/MySQL 方言变体（例如月份表达式）。
- 渲染后的 SQL 仍必须经过 SQL Guard 与只读执行器。
- 模板 SQL、参数、示例全部在 `data/templates/library.json`；接入新表时只改这个 JSON，不需要改 Python。
- 每个模板用 `tables` 标记涉及表；每次成功执行后 `template_usage` 记录使用次数。
- 召回时对每张相关表按使用次数排序，只取前 10 个模板进入候选池，再做语义排序；不会把所有模板塞进 Prompt。
- 可用 `GET /api/templates` 查看模板、参数、可选值、使用次数与每张表的 Top 10。
- 前端会在回答头部显示本次使用的模板与参数；缓存命中时不重复展示模板。

新增模板：

```json
{
  "name": "sales_by_dimension",
  "title": "按维度经营分析",
  "description": "按大区/品类/月份等分组统计销售额",
  "keywords": ["大区", "品类", "趋势"],
  "tables": ["orders", "order_items", "customers", "regions"],
  "params": [
    {"name": "dimension", "type": "enum", "required": true,
     "enum": ["region", "category", "month"]},
    {"name": "year", "type": "year"}
  ],
  "sql": "SELECT ... {{dimension}} ... ORDER BY revenue DESC",
  "examples": ["2025年各大区销售额"]
}
```

模式选择：

- 默认 `TEMPLATE_SELECTOR_MODE=llm`：语义召回候选后由 DeepSeek 选择模板并填参。
- `TEMPLATE_SELECTOR_MODE=off`：不走模板优先，Agent 仍可调用 `list_sql_templates` / `run_sql_template`。
- `TEMPLATE_FIRST=false`：所有数据问题直接进入 Agent，由 Agent 自主决定是否使用模板。
- `TEMPLATE_FILE` 可指向任意外部模板 JSON；模板在启动时加载，修改 JSON 后重启服务生效。

Agent 使用模板的方式：

1. `list_sql_templates(query)`：按自然语言与当前相关表召回候选模板、参数定义、使用次数与示例。
2. `run_sql_template(template, params)`：填写参数，服务端校验、渲染并只读执行。
3. 模板无法覆盖（同比、复购、留存、复杂多步/分组内极值）时，用 `execute_sql` 基于表元数据手写 SQL。
4. 完成后调用 `finalize_answer(final_sql)` 提交最终 SQL；系统重新执行并以该结果生成结论，避免把中间诊断查询当最终结果。

Agent Prompt 注入：相关表结构与字段注释/枚举值、业务口径、对话历史与用户问题；模板目录不再整段塞入，而是按当前表通过工具召回。

### 4.3 Agent 与 Text-to-SQL

Agent 工具：

| 工具 | 作用 |
| --- | --- |
| `list_sql_templates(query)` | 检索受控 SQL 模板、参数定义与示例 |
| `run_sql_template(template, params)` | 校验参数、渲染并只读执行模板 |
| `search_schema(query)` | 向量召回相关表，返回字段、注释、行数、枚举值 |
| `execute_sql(sql)` | 经过 SQL Guard 的只读执行，返回前 20 行 |
| `finalize_answer(final_sql)` | 提交最终 SQL，系统重新执行并据此生成结论 |
| `explain_sql(sql)` | 执行计划 + 索引/改写建议 |
| `search_knowledge(query)` | 检索指标定义、制度、产品资料 |

- 优先使用模板；模板无法覆盖时才手写 SQL。
- 最多 6 步，模型可根据数据库报错自动修正 SQL。
- **结论强校验**：必须通过 `finalize_answer` 提交最终 SQL，回答一律基于该 SQL 的实际返回结果重新生成，避免 Agent 引用中间诊断查询导致“回答数字与结果表不一致”。
- 若 Agent 未成功执行查询，自动回退到确定性流水线：生成 → 校验 → 执行 → 失败修复一次。
- SQL 生成时会注入表结构、业务口径（销售额、毛利、客单价、默认只统计已完成订单等）。
- Prompt 与解析逻辑在 `app/llm/prompts.py`、`app/text2sql/generator.py`。

### 4.4 只读执行与 SQL Guard

- 仅允许单条 `SELECT` / `WITH ... SELECT`。
- 拒绝 `INSERT/UPDATE/DELETE/DROP/ALTER/CREATE/GRANT/...`、`INTO OUTFILE`、`LOAD DATA`、系统库/系统表、`SLEEP/BENCHMARK/LOAD_FILE` 等。
- 字符串与注释中的关键字不会误伤；多语句直接拒绝。
- 无 `LIMIT` 自动补；超过上限自动改小；驱动层再强制截断行数。
- SQLite 使用 `PRAGMA query_only=ON` + progress handler 中断超时查询；MySQL 设置只读会话与 `MAX_EXECUTION_TIME`。
- **生产环境仍建议使用只读数据库账号**，并将服务部署在内网/网关之后。

实现在 `app/db/executor.py`。

### 4.5 语义缓存

三层校验：

1. **相似度**：问题向量余弦相似度阈值（hash 向量 0.52；BGE 等模型 0.90）。
2. **问题签名**：抽取指标（销售额/利润/订单数…）、维度（大区/品类/月…）、时间（2025/最近 12 个月…）、过滤（TopN、A级、线上…）、**具体过滤值**（华东大区/软件产品/数据中台等）以及**订单级极值标记**（一个订单/最大/最小…），签名不一致即使相似度再高也不复用。
3. **时效**：条目 TTL + 全局 `data_version`；数据变更后递增版本，旧条目惰性失效。

存储分层：

- `query_cache`（SQLite）：SQL、结果快照、命中次数、节省 token。
- SQLite 向量表或 Chroma 集合 `query_cache`：问题向量 + `cache_id` 元数据。
- `data/cache/<category>/<cache_id>.json`：类别目录下的可审计快照。

含相对日期或易变函数的查询、依赖上轮的追问以及写入期间开始的查询跳过缓存。离线复用额外要求模板渲染后的 SQL 一致。向量相似度和签名适用于项目覆盖的报表口径，仍需要对新业务问法做回归。

实现在 `app/cache/semantic_cache.py`。

### 4.6 RAG 知识库

- Markdown 按标题分节，再按句子打包为 ~500 字块，保留标题上下文与 80 字重叠。
- 每篇文档额外生成一个“目录摘要块”，提升“介绍/有哪些/产品体系”等宽泛问题的召回。
- 检索采用「向量召回 + IDF 加权词面检索」混合排序，缓解轻量向量模型对 GMV、部门名等专有词的偏差。
- 离线模式返回带引用的检索片段，云端模式可结合片段生成答案。前端显示来源和相关片段。
- 检索次数落库，`/api/kb/frequent` 可查看高频片段；`/api/kb/cleanup` 清理缺失文件与重复片段。

实现在 `app/rag/`。

### 4.7 SQL 开销分析

- SQLite `EXPLAIN QUERY PLAN` / MySQL `EXPLAIN`（优先 JSON）。
- 识别全表扫描、`SELECT *`、前导通配符 LIKE、列上函数、无 LIMIT 排序、深分页、`NOT IN` 子查询、多表 JOIN 重复计数风险等。
- 根据 WHERE 过滤列与 JOIN 列生成索引 DDL，并排除已有索引（左前缀匹配）。
- 给出表结构/建模建议：全文索引、汇总表/物化视图、分区与归档、宽表拆分等。
- 可选 `ENABLE_LLM_SQL_ANALYSIS=true` 或请求 `/api/sql/analyze?include_llm=true` 获取 LLM 深度建议。

实现在 `app/text2sql/optimizer.py`。

### 4.8 并发与多用户

- 每用户令牌桶（默认 30 RPM，突发 10），超限返回 429 + `Retry-After`。
- 全局并发信号量（默认 8）+ 有界队列（默认 64），排队超时或队列满返回 503。
- 查询**不取应用层读锁**：数据库使用 InnoDB MVCC / SQLite WAL 快照读；写操作只在写者之间串行。
- 读写使用独立连接池：读连接设置 SQLite `query_only` / MySQL 只读会话，写连接池独立。
- 缓存一致性由「执行前表版本 + 写操作递增版本」保证，避免写压力下读请求被写锁饿死。
- 所有请求、会话按 `X-User-ID` 隔离；会话历史用于多轮追问。
- 进程内实现便于单机部署；多实例时可将限流/队列替换为 Redis。

### 4.9 认证、受控写操作与数据版本

#### 角色与认证

| 角色 | 权限 |
| --- | --- |
| `viewer` | 只读查询 |
| `editor` | 查询 + 提交并确认写操作 |
| `admin` | editor + 用户/审计/管理接口 |

- 密码使用 `scrypt` + 随机盐存储；Token 只保存 SHA-256 哈希，默认 12 小时过期。
- 查询默认不需要登录（`AUTH_REQUIRE_READ=false`）；写操作无论配置如何都必须登录且具备 editor/admin 角色。
- 非公司人员无法获得内部 Token，因此无法提交或确认任何写操作。
- 账号通过 `scripts/create_user.py` 或管理员接口创建；首次启动会根据 `.env` 的 `BOOTSTRAP_ADMIN_*` 创建管理员。

#### 受控写操作

支持的动作：

| 动作 | 参数 | 影响表 |
| --- | --- | --- |
| `update_order_status` | 订单编号、状态、原因 | `orders` |
| `update_product_price` | 产品名称、新单价 | `products` |
| `update_product_stock` | 产品名称、调整方式、数量 | `products` |
| `update_customer_level` | 客户名称、等级 | `customers` |

写入流程是**两步式**，不会因为一句自然语言直接修改数据库：

```text
自然语言（editor/admin）
  → 规则识别动作与参数
  → 生成写操作提案（展示参数、目标当前值、SQL 预览）
  → 人工点击「确认执行」
  → 校验提案归属/有效期/基线版本
  → 持独占写锁：递增表版本 → 行锁 + 绑定参数 UPDATE → 审计
  → 失效相关表缓存
```

- 写 SQL 由服务端维护，AI 不能生成写 SQL；参数使用 SQLAlchemy 绑定，不拼接字符串。
- 提案明确展示“表.字段 + 变更对象”（如 `products.unit_price · 产品 数据中台（id=1）`），并说明作用范围。
- 如果产品主数据改价/改库存的命令里出现订单号，会提示该动作不会修改订单成交价（`order_items.unit_price`）；订单级成交价修改需要单独动作。
- 提案只能由发起人（或 admin）确认，默认 15 分钟过期，只能执行一次。
- 提案记录基线表版本；确认时若版本已变化，说明别人先改了数据，提案自动失效，避免覆盖。
- 所有写操作写入 `write_audit`：操作人、动作、参数、SQL 预览、执行前后值、影响行数、表版本、成功/失败。
- 不支持任意 `DELETE/INSERT/DDL`；不支持的动作会被明确拒绝。

#### 读写锁与连接池

- 读请求**不取应用层锁**：数据库使用 InnoDB MVCC / SQLite WAL 快照读；只读连接设置只读会话。
- 写操作持全局独占锁，覆盖“行级冲突检查 + 版本递增 + 数据库事务 + 提案状态”；写者之间串行，读不被阻塞。
- 缓存清理与审计在写锁释放后执行；即使清理失败，递增后的表版本也会阻止旧缓存命中。
- 写等待队列有上限（`WRITE_MAX_WAITING`，默认 32），超时/队列满返回 503，防止写请求无限堆积。
- 写提案使用**行级目标快照**做乐观冲突检查：不同产品/订单可以并发提交，只有目标行变化才返回 409 `conflict`。
- 单实例由进程内写锁串行写；多实例部署时数据库行锁、表版本与提案目标快照仍提供保护，建议再叠加 Redis/MySQL 分布式锁。

#### 表级版本与缓存复用

- `table_versions` 为每张业务表维护版本号；写操作只递增受影响表的版本。
- 缓存条目保存 `tables` + `table_versions`；查询命中时同时比较全局 `data_version` 与相关表版本。
- 写 `orders` 只让依赖 `orders` 的缓存失效，依赖 `products` 且未受影响的缓存仍可复用。
- 写入前先递增版本：即使写事务随后失败，缓存也只会多失效一次，不会出现“写成功但缓存仍旧”的情况。
- 旧缓存条目没有表版本信息时，写操作会按 SQL 解析出的表名清理相关条目，保证兼容。

#### 使用

```bash
# 首次登录管理员（本地 .env 已配置）
curl -s http://127.0.0.1:8000/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"admin","password":"..."}'
```

创建用户：

```bash
python -m scripts.create_user --username alice --role editor
python -m scripts.create_user --username bob --role viewer
```

写操作查询接口：`GET /api/write/actions`。确认写操作：`POST /api/write/confirm`。审计：`GET /api/write/audit`（管理员）。

---

## 5. API

启动后访问 `/docs` 查看 OpenAPI。核心接口：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/chat` | 对话式查询/问答；数据更新意图返回写操作提案 |
| POST | `/api/auth/login` | 登录获取 Bearer Token |
| POST | `/api/auth/logout` | 注销当前 Token |
| GET | `/api/auth/me` | 当前登录用户 |
| GET/POST | `/api/auth/users` | 用户列表/创建账号（管理员） |
| GET | `/api/write/actions` | 可用受控写操作 |
| POST | `/api/write/confirm` | 确认并执行写提案（editor/admin） |
| POST | `/api/write/reject` | 取消写提案（editor/admin） |
| GET | `/api/write/audit` | 写操作审计日志（管理员） |
| GET | `/api/health` | 健康检查（业务库、状态库、向量库、知识库） |
| GET | `/api/meta` | 前端元信息与示例问题 |
| GET | `/api/schema` | 业务表结构目录 |
| GET | `/api/templates` | 受控 SQL 模板、参数定义、可选值与示例 |
| GET | `/api/metrics` | 缓存命中率、token、延迟、意图分布 |
| GET | `/api/sessions/{session_id}` | 会话历史 |
| DELETE | `/api/sessions/{session_id}` | 删除当前用户的会话消息 |
| GET | `/api/cache/stats` | 缓存统计 |
| GET | `/api/cache/entries` | 最近缓存条目 |
| POST | `/api/cache/invalidate` | 全量/按类别失效（可设 `ADMIN_TOKEN` 鉴权） |
| POST | `/api/cache/purge` | 清理过期/孤立缓存 |
| GET | `/api/kb/stats` | 知识库统计 |
| GET | `/api/kb/search?q=` | 知识库检索 |
| GET | `/api/kb/frequent` | 高频检索片段 |
| POST | `/api/kb/ingest` | 重新摄入（限制在 `RAG_DIR` 内） |
| POST | `/api/kb/cleanup` | 清洗缺失/重复片段 |
| POST | `/api/sql/analyze` | SQL 执行计划与优化建议 |

示例：

```bash
curl -s http://127.0.0.1:8000/api/chat \
  -H 'Content-Type: application/json' \
  -H 'X-User-ID: demo' \
  -d '{"message":"统计 2025 年各大区的销售额并排序"}'
```

```bash
curl -s http://127.0.0.1:8000/api/chat \
  -H 'Content-Type: application/json' \
  -d '{"message":"公司的退款政策是什么？"}'
```

```bash
curl -s http://127.0.0.1:8000/api/sql/analyze \
  -H 'Content-Type: application/json' \
  -d '{"sql":"SELECT * FROM orders WHERE status='"'"'completed'"'"'","include_llm":false}'
```

---

## 6. 切换到 MySQL

默认 SQLite 已足够跑通全部功能。项目支持两种切法：

- 只把业务库切 MySQL，状态库（缓存/指标/会话）继续用本地 SQLite；
- 业务库和状态库都切 MySQL（状态库使用独立的 `aisql_app`，避免被 SchemaCatalog 当成业务表）。

### 方式 A：WSL / Ubuntu 本地安装（推荐）

```bash
sudo apt update
sudo apt install -y mysql-server
sudo service mysql start
sudo service mysql status
```

WSL 当前 systemd 为 offline，使用 `service` 而不是 `systemctl`。WSL / Windows 重启后 MySQL 不会自动启动，先执行一次 `sudo service mysql start`。

也可以直接运行封装脚本（需要一次 sudo 密码）：

```bash
sudo bash /home/yxk/AISQL/scripts/install_mysql_wsl.sh
```

创建业务库、状态库和项目账号：

```bash
cd /home/yxk/AISQL
sudo mysql < scripts/setup_mysql.sql
```

`.env` 全部切 MySQL：

```dotenv
BUSINESS_DB_URL=mysql+pymysql://aisql:aisql@127.0.0.1:3306/aisql?charset=utf8mb4
APP_DB_URL=mysql+pymysql://aisql:aisql@127.0.0.1:3306/aisql_app?charset=utf8mb4
```

只切业务库时，保留默认 `APP_DB_URL=sqlite:///./data/app.db` 即可。

初始化表结构与演示数据：

```bash
source .venv/bin/activate
python -m scripts.bootstrap --reset
bash scripts/start.sh
```

说明：

- `aisql` 存 8 张业务表；`aisql_app` 存 `query_cache`、`query_events`、`chat_messages`、`kb_retrieval_stats` 等状态表。
- 本地账号使用 `mysql_native_password`，兼容当前未安装 `cryptography` 的 PyMySQL；生产环境请改强密码并限制来源。
- `scripts/init_mysql.sql` 仍保留为业务表参考 DDL；正常初始化不需要手工执行。

### 方式 B：Docker（可选）

```bash
docker compose up -d mysql
```

然后在 `.env` 中设置 `BUSINESS_DB_URL=mysql+pymysql://aisql:aisql@127.0.0.1:3306/aisql?charset=utf8mb4`，再执行 `python -m scripts.bootstrap --reset`。

compose 中的 app 服务默认仍用 SQLite 存状态库；如需全 MySQL，请同时设置 `APP_DB_URL` 并确保 `aisql_app` 已创建、账号有权限。

> 切换数据库后，SQL 方言会自动变为 MySQL：Prompt 中的日期函数、模板月份表达式、`EXPLAIN`、超时设置都会随之调整。

---

## 7. 测试

```bash
pip install -r requirements-dev.txt
pytest -q
```

并发/连续操作压测（建议对独立测试服务执行，Mock 模式、临时库，不消耗 API 额度）：

```bash
python -m scripts.loadtest --base-url http://127.0.0.1:8010 \
  --concurrency 30 --requests 600 --write-ratio 0.2
```

压测会输出读写延迟分位、HTTP 状态、缓存命中、错误样本与最终指标。写压测只用于临时测试库。

一次隔离环境压测结果（Mock LLM + 临时 SQLite，30 并发 × 600 请求；真实 DeepSeek/MySQL 会不同）：

- 只读：600/600 成功，约 55 req/s，p50 ~0.53s，p99 ~0.69s，缓存命中约 2/3
- 读写混合（20% 写）：390/390 个读请求成功；优化后读 p99 从 7.6s 降到约 0.63s
- 写请求：高并发同产品改价时约 94/210 成功，其余返回 409 `conflict`（目标行已被他人修改）；无 500/503
- 写请求串行，30 并发全写同一批产品时 p95 约 5.6s；这是写队列 + 行级冲突保护的结果
- 初始压测发现的 503（写队列过小）与读饥饿（读写锁策略）已修复

真实 DeepSeek 验收（2026-11-11，预算 10 元，实际消耗 1.04 元）：

- 多表查询：大区/品类/Top 产品/客户等级/销售员+部门/支付方式/大区客户数+订单数+销售额，均用 MySQL 直查复核
- 写操作：产品价格、库存、订单状态、客户等级、不同产品并发确认、同一行冲突、重复确认、越权与零价格校验，测试后全部恢复
- 读写同步：库存修改后缓存命中变为 false、结果更新；真实并发查询+修改均 200，无 500
- 边界：无 2024 数据、2025 同比缺基期、多轮“那华南呢”、空/超长消息、DML 拒绝、RAG 引用、40 次突发限流（30×200 + 10×429）
- 详细报告见 [`docs/real_deepseek_test_report.md`](docs/real_deepseek_test_report.md)

覆盖：

- SQL Guard：DML/多语句/危险函数/系统表拦截，LIMIT 重写，注释与字符串误伤
- 意图规则：数据查询 / 知识问答 / 闲聊 / 澄清
- 语义缓存：精确/改写命中、签名拦截、TTL、数据版本、类别失效
- RAG：分块、GMV/退款/部门问题召回
- SQL 优化：全表扫描、索引建议、已有索引排除
- SQL 模板：外部 JSON 加载、按表使用频次 Top10、语义候选召回、LLM 填参、输出列覆盖校验、参数校验/转义、方言差异、Agent 模板工具与 finalize
- 意图与多轮：数据/知识/写/闲聊/澄清；短追问继承上一轮意图与业务域
- 认证与写操作：登录/Token、viewer 写拒绝、editor 提案/确认、重复确认、行级冲突、审计、表版本缓存失效
- 状态库时间字段：确认使用 `Double`，避免 MySQL `FLOAT` 截断 2026 年 epoch 导致提案假过期
- API：健康检查、数据查询、缓存命中、知识问答、指标、SQL 分析、模板目录、认证、写操作、审计、会话历史

测试使用独立的临时 SQLite 业务库与 SQLite 向量库，不会污染 `data/`。

### 离线评测

```bash
python -m scripts.evaluate_offline
```

评测在临时演示库上对比同一固定问题集的开关缓存两组结果。记录路径、改写复用、结果是否一致、p50/p95 和进程峰值 RSS。默认 SQLite 组会验证未导入模型及可选向量依赖。可加 `--vector-backend chroma` 验证已安装的 Chroma 后端。

---

## 8. 指标与 token 节省

`GET /api/metrics` 返回：

- `overall.cache_hit_rate`：缓存命中率
- `overall.tokens`：真实调用（或 Mock 估算）消耗
- `overall.saved_tokens`：累计同模式命中条目的历史执行 token，用于近似估算
- `overall.token_saving_rate = saved / (used + saved)`
- `overall.avg_latency_ms`、意图分布、最近错误

离线模式的 token 为零。历史数据库可能同时有 Mock 估算和真实模型调用记录。对外报告节省比例时，用相同模型、问题顺序和数据快照，比较真实 API 返回的两组消耗。前端轨迹显示缓存、模板或 Agent 的执行路径。

---

## 9. 目录结构

```text
AISQL/
├── app/
│   ├── main.py                 # FastAPI 入口 / 生命周期 / 静态资源
│   ├── context.py              # 运行时依赖容器
│   ├── core/                   # 配置、日志、异常、限流
│   ├── api/                    # 路由与请求模型
│   ├── agent/                  # 意图、编排、Agent 工具循环
│   ├── auth/                   # 账号、角色、Token 认证
│   ├── write/                  # 受控写动作、提案确认、审计
│   ├── llm/                    # DeepSeek 客户端、Prompt、Mock 引擎
│   ├── db/                     # 引擎、元数据目录、SQL Guard/执行器、版本、模板使用次数、状态表
│   ├── text2sql/               # 模板加载/召回、生成器与优化器
│   ├── cache/                  # 语义缓存
│   ├── rag/                    # 分块、知识库、混合检索
│   ├── vector/                 # Embedding 与 Chroma/SQLite 向量存储
│   ├── observability/          # 指标落库与聚合
│   └── web/static/             # 前端工作台
├── data/
│   ├── templates/library.json  # 外部 SQL 模板库（可直接编辑）
│   ├── knowledge/              # 企业知识库 Markdown
│   ├── business.db             # 演示业务库（bootstrap 生成）
│   ├── app.db                  # 应用状态库（bootstrap 生成）
│   ├── chroma/                 # 本地向量库
│   └── cache/                  # 语义缓存类别目录
├── scripts/
│   ├── bootstrap.py            # 一键初始化
│   ├── seed_demo_data.py       # 确定性演示数据
│   ├── start.sh                # 初始化 + 启动
│   ├── loadtest.py             # 并发/连续操作压测脚本
│   ├── create_user.py          # 创建/更新内部账号与角色
│   ├── install_mysql_wsl.sh    # WSL/Ubuntu MySQL 一键安装与建库
│   ├── setup_mysql.sql         # 创建 aisql / aisql_app 与项目账号
│   └── init_mysql.sql          # MySQL 业务表参考 DDL
├── tests/
├── docs/
│   ├── plan.md                 # 实施计划与阶段验收
│   └── architecture.md         # 详细设计
├── requirements.txt
├── .env.example
├── Dockerfile
└── docker-compose.yml
```

---

## 10. 配置摘要

完整配置见 `.env.example`。

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `DEEPSEEK_API_KEY` | 空 | 为空则离线模式 |
| `DEEPSEEK_MODEL` | `deepseek-chat` | DeepSeek 模型 |
| `LLM_OFFLINE` | `false` | 忽略模型凭据并强制离线 |
| `LLM_MOCK` | `false` | 模拟测试，低于 `LLM_OFFLINE` 优先级 |
| `AGENT_MODE` | `agent` | `agent` / `pipeline` |
| `AUTH_ENABLED` | `true` | 启用内部账号认证 |
| `AUTH_REQUIRE_READ` | `false` | 是否要求登录后才能查询 |
| `AUTH_TOKEN_TTL_HOURS` | `12` | Token 有效期 |
| `BOOTSTRAP_ADMIN_USERNAME` | `admin` | 首次启动创建的管理员 |
| `BOOTSTRAP_ADMIN_PASSWORD` | 空 | 留空则生成随机密码并打印 |
| `WRITE_ENABLED` | `true` | 启用受控写操作 |
| `WRITE_PROPOSAL_TTL_SECONDS` | `900` | 写提案有效期 |
| `WRITE_LOCK_TIMEOUT_SECONDS` | `30` | 写锁排队超时 |
| `WRITE_MAX_WAITING` | `32` | 最大等待写请求数 |
| `TEMPLATE_FIRST` | `true` | 常用查询优先走 SQL 模板 |
| `TEMPLATE_FILE` | `data/templates/library.json` | 外部模板库路径 |
| `TEMPLATE_SELECTOR_MODE` | `llm` | `llm`（语义召回后由大模型选模板填参）/ `off`（不走模板优先） |
| `TEMPLATE_CONFIDENCE_THRESHOLD` | `0.5` | LLM 模板选择的最低置信度 |
| `BUSINESS_DB_URL` | SQLite | 业务库，可改 MySQL |
| `APP_DB_URL` | SQLite | 状态库；可切 MySQL（独立 `aisql_app`） |
| `VECTOR_BACKEND` | `auto` | 有已有 Chroma 索引时尝试沿用，否则 SQLite。也可显式指定后端 |
| `EMBEDDING_PROVIDER` | `hash` | `hash` / `st`（BGE） |
| `CACHE_TTL_SECONDS` | `3600` | 缓存 TTL |
| `CACHE_SIMILARITY_THRESHOLD` | `0.90` | BGE 等模型阈值 |
| `CACHE_SIMILARITY_THRESHOLD_HASH` | `0.52` | hash 向量阈值 |
| `SQL_MAX_ROWS` | `500` | 单次查询最大行数 |
| `SQL_TIMEOUT_SECONDS` | `10` | SQL 超时 |
| `RATE_LIMIT_RPM` | `30` | 每用户每分钟请求数 |
| `LLM_MAX_CONCURRENCY` | `8` | 全局并发 |
| `ADMIN_TOKEN` | 空 | 设置后管理接口需 `X-Admin-Token` |
| `ENABLE_LLM_SQL_ANALYSIS` | `false` | 每次查询额外调用 LLM 分析 |

---

## 11. 已知限制与下一步

**当前限制**

- 默认 `hash` 向量适合小规模索引。切换向量模型时需要重新构建对应向量索引，建议在隔离配置和新目录中试验。
- 离线模式支持明确的报表模板、知识片段检索和有限追问路由。自由 SQL 生成和 Agent 循环需要云端模型。
- 限流/排队为进程内实现，多实例部署需替换为 Redis 或网关限流。
- 内部账号鉴权可按配置启用。示例工程未实现行级权限或跨租户隔离。
- 会话上下文只保留最近若干轮（默认 6 轮），更长的多轮记忆可接摘要或独立记忆库。
- 前端对话列表保存在浏览器 `localStorage`，删除对话会同时调用 `DELETE /api/sessions/{id}` 删除服务端消息；列表暂不跨设备同步。
- 模板覆盖的是高频标准口径；同比、复购、留存、复杂多步分析等仍会回退到 Agent 手写 SQL。
- 模板与业务库表结构/口径绑定，接入新库或改表后维护 `data/templates/library.json` 即可，不需要改 Python；模板/缓存的过滤值在启动时加载，新增或重命名大区、品类等维度值后需重启服务。
- 写操作目前是 4 个白名单动作，不支持任意 `INSERT/DELETE/DDL`；需要新动作时在 `app/write/actions.py` + `WriteService` 扩展并补测试。
- 单实例的写串行依赖进程内读写锁；多实例建议叠加 Redis/MySQL 分布式锁。数据库行锁、表版本、提案基线版本仍能防止大部分覆盖和脏缓存。
- 绕过本系统直接改数据库不会递增表版本；这类变更只能依赖缓存 TTL 或手动 `/api/cache/invalidate`。
- 查询默认开放；若公司要求查询也必须登录，设置 `AUTH_REQUIRE_READ=true`。
- 前端为非流式请求；SSE/WebSocket 流式输出在路线图中。

**下一步**

1. 微调/蒸馏意图分类器：实现 `BaseIntentClassifier` 适配器，接入本地 ONNX 小模型或微调模型。
2. 中文向量模型：默认启用 BGE-small-zh / bge-m3，补充向量与 rerank 评测集。
3. 模板评估：统计模板命中率、参数纠正率、执行成功率与 token 节省；按真实问题补充模板。
4. 缓存评估：按问题分布统计命中率、误命中率与 token 节省，形成自动化评测脚本。
5. 写操作管理 UI：写动作配置、待确认提案、审计查询、用户/角色管理。
6. 分布式写锁（Redis/MySQL GET_LOCK）与多实例一致性压测。
7. 分布式限流与连接池监控；Prometheus/OpenTelemetry 接入。
8. SSE 流式输出与 Agent 步骤实时展示。
9. 多数据源：业务库/数仓 adapter、表级权限与行列权限。
10. CI：lint、类型检查、单元测试、Docker 构建。

---

## 12. 安全说明

- 查询 SQL 经过 `SQLGuard`；默认只读、单语句、限行、限时。
- 写操作走白名单动作 + 提案确认，AI 不能生成写 SQL；参数绑定，不允许任意 DML/DDL。
- 写操作必须 editor/admin Token；Token 只存哈希，密码 scrypt；非公司人员无法获得内部 Token。
- 写提案有归属、有效期、单次执行和基线版本校验；所有写操作落 `write_audit`。
- 生产环境请设置强密码、`AUTH_REQUIRE_READ=true`、`ADMIN_TOKEN`（如使用机器调用），并将服务部署在内网/网关之后。
- 演示库与生产库请分离；生产使用只读账号，并在数据库侧设置查询超时与资源组。
- 知识库摄入接口限制在 `RAG_DIR` 内，避免任意文件读取；设置 `ADMIN_TOKEN` 后管理接口需要令牌。
- 大模型响应中的表格与文本在前端全部转义后渲染，避免 XSS。
- 不要将 `.env`、`data/app.db`、`data/chroma/` 提交到版本库（已在 `.gitignore` 中忽略）。
