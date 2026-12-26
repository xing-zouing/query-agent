"""离线 Mock 引擎：没有 API Key 时也能演示完整链路。

只覆盖种子数据集的常见问题，用于开发联调与端到端测试；
真实效果请配置 DEEPSEEK_API_KEY。
"""
from __future__ import annotations

import re

from app.agent.intent import classify_intent_rules
from app.llm.types import RetrievedContext, SQLDraft, Usage


def _time_filter(question: str, dialect: str, alias: str = "o") -> str:
    """Mock 模式的时间过滤，便于演示“2025 年/最近 12 个月”等口径。"""
    q = question.lower().replace(" ", "")
    if any(k in q for k in ("最近12个月", "近12个月", "最近一年", "近一年", "过去一年")):
        if dialect == "mysql":
            return f" AND {alias}.order_date >= DATE_SUB(CURDATE(), INTERVAL 12 MONTH)"
        return f" AND {alias}.order_date >= date('now', '-12 months')"
    if "去年" in q or "上年" in q:
        if dialect == "mysql":
            return f" AND YEAR({alias}.order_date) = YEAR(CURDATE()) - 1"
        return f" AND strftime('%Y', {alias}.order_date) = strftime('%Y', 'now', '-1 year')"
    if "今年" in q or "本年" in q:
        if dialect == "mysql":
            return f" AND YEAR({alias}.order_date) = YEAR(CURDATE())"
        return f" AND strftime('%Y', {alias}.order_date) = strftime('%Y', 'now')"
    match = re.search(r"(20\d{2})\s*年", question)
    if match:
        year = match.group(1)
        if dialect == "mysql":
            return f" AND YEAR({alias}.order_date) = {year}"
        return f" AND strftime('%Y', {alias}.order_date) = '{year}'"
    return ""


def _month_expr(dialect: str) -> str:
    if dialect == "mysql":
        return "DATE_FORMAT(o.order_date, '%Y-%m')"
    return "strftime('%Y-%m', o.order_date)"


def _year_expr(dialect: str) -> str:
    if dialect == "mysql":
        return "YEAR(o.order_date)"
    return "strftime('%Y', o.order_date)"


class MockEngine:
    name = "mock"

    # ------------------------------------------------------------- intent
    def classify_intent(self, question: str) -> dict:
        result = classify_intent_rules(question)
        return result.to_dict()

    # ------------------------------------------------------------- SQL
    def generate_sql(
        self,
        question: str,
        schema: str = "",
        category: str = "general",
        dialect: str = "sqlite",
        history: str = "",
        error_feedback: str | None = None,
    ) -> SQLDraft:
        q = question.lower()
        month = _month_expr(dialect)
        year = _year_expr(dialect)

        if error_feedback:
            return SQLDraft(
                sql=(
                    "SELECT o.order_no, o.order_date, c.name AS customer_name, o.status "
                    "FROM orders o JOIN customers c ON c.id = o.customer_id "
                    "ORDER BY o.order_date DESC LIMIT 20"
                ),
                explanation="Mock 修复：回退到订单明细查询",
                tables_used=["orders", "customers"],
                confidence=0.4,
            )

        tf = _time_filter(question, dialect)
        base = (
            "FROM orders o JOIN order_items oi ON oi.order_id = o.id "
            f"WHERE o.status = 'completed'{tf}"
        )
        revenue = "ROUND(SUM(oi.quantity * oi.unit_price * (1 - oi.discount)), 2)"

        # 明细
        if "明细" in q or ("订单" in q and any(k in q for k in ("最近", "列出", "查看"))):
            return SQLDraft(
                sql=(
                    "SELECT o.order_no, o.order_date, c.name AS customer_name, "
                    "e.name AS sales_rep, o.status, o.channel, "
                    "ROUND(SUM(oi.quantity * oi.unit_price * (1 - oi.discount)), 2) AS amount "
                    "FROM orders o "
                    "JOIN customers c ON c.id = o.customer_id "
                    "JOIN employees e ON e.id = o.employee_id "
                    "JOIN order_items oi ON oi.order_id = o.id "
                    f"WHERE 1=1{tf} "
                    "GROUP BY o.id, o.order_no, o.order_date, c.name, e.name, o.status, o.channel "
                    "ORDER BY o.order_date DESC LIMIT 20"
                ),
                explanation="最近订单明细（含客户、销售代表与订单金额）",
                tables_used=["orders", "customers", "employees", "order_items"],
                confidence=0.9,
            )

        # 库存
        if "库存" in q:
            return SQLDraft(
                sql=(
                    "SELECT p.name AS product_name, cat.name AS category, p.stock, p.unit_price "
                    "FROM products p JOIN categories cat ON cat.id = p.category_id "
                    "WHERE p.status = 'active' ORDER BY p.stock ASC LIMIT 20"
                ),
                explanation="按库存从低到高列出在售产品",
                tables_used=["products", "categories"],
                confidence=0.9,
            )

        # 员工/部门
        if "员工" in q or "部门" in q or "薪资" in q:
            return SQLDraft(
                sql=(
                    "SELECT department, COUNT(*) AS employee_count, "
                    "ROUND(AVG(salary), 2) AS avg_salary "
                    "FROM employees GROUP BY department ORDER BY employee_count DESC"
                ),
                explanation="按部门统计员工人数与平均薪资",
                tables_used=["employees"],
                confidence=0.9,
            )

        # 支付/回款
        if "支付" in q or "回款" in q:
            return SQLDraft(
                sql=(
                    "SELECT method, COUNT(*) AS payment_count, "
                    "ROUND(SUM(amount), 2) AS total_amount "
                    "FROM payments WHERE status = 'success' "
                    "GROUP BY method ORDER BY total_amount DESC"
                ),
                explanation="按支付方式统计成功回款金额",
                tables_used=["payments"],
                confidence=0.9,
            )

        # 客户数量 / 行业分布
        if "客户" in q:
            if any(k in q for k in ("行业", "分布", "等级")):
                return SQLDraft(
                    sql=(
                        "SELECT industry, COUNT(*) AS customer_count "
                        "FROM customers GROUP BY industry ORDER BY customer_count DESC"
                    ),
                    explanation="按行业统计客户数量",
                    tables_used=["customers"],
                    confidence=0.9,
                )
            if any(k in q for k in ("多少", "数量", "几个", "总数", "统计")):
                return SQLDraft(
                    sql="SELECT COUNT(*) AS customer_count FROM customers",
                    explanation="统计客户总数",
                    tables_used=["customers"],
                    confidence=0.95,
                )
            if "地区" in q or "区域" in q:
                return SQLDraft(
                    sql=(
                        "SELECT r.name AS region, COUNT(*) AS customer_count "
                        "FROM customers c JOIN regions r ON r.id = c.region_id "
                        "GROUP BY r.name ORDER BY customer_count DESC"
                    ),
                    explanation="按大区统计客户数量",
                    tables_used=["customers", "regions"],
                    confidence=0.9,
                )

        # 订单数 / 客单价
        if "订单" in q and not any(k in q for k in ("销售", "营收", "收入", "趋势")):
            if "客单价" in q or "平均" in q:
                return SQLDraft(
                    sql=(
                        "SELECT ROUND(SUM(oi.quantity * oi.unit_price * (1 - oi.discount)) "
                        "/ COUNT(DISTINCT o.id), 2) AS avg_order_value, "
                        "COUNT(DISTINCT o.id) AS order_count "
                        f"{base}"
                    ),
                    explanation="统计已完成订单的客单价与订单数",
                    tables_used=["orders", "order_items"],
                    confidence=0.9,
                )
            if any(k in q for k in ("多少", "数量", "几笔", "统计", "总数", "订单数", "订单量")):
                if any(k in q for k in ("大区", "区域", "地区")):
                    return SQLDraft(
                        sql=(
                            "SELECT r.name AS region, COUNT(DISTINCT o.id) AS order_count "
                            "FROM orders o "
                            "JOIN customers c ON c.id = o.customer_id "
                            "JOIN regions r ON r.id = c.region_id "
                            f"WHERE o.status = 'completed'{tf} "
                            "GROUP BY r.name ORDER BY order_count DESC"
                        ),
                        explanation="按大区统计已完成订单数",
                        tables_used=["orders", "customers", "regions"],
                        confidence=0.9,
                    )
                if "品类" in q or "分类" in q:
                    return SQLDraft(
                        sql=(
                            "SELECT cat.name AS category, COUNT(DISTINCT o.id) AS order_count "
                            "FROM orders o "
                            "JOIN order_items oi ON oi.order_id = o.id "
                            "JOIN products p ON p.id = oi.product_id "
                            "JOIN categories cat ON cat.id = p.category_id "
                            f"WHERE o.status = 'completed'{tf} "
                            "GROUP BY cat.name ORDER BY order_count DESC"
                        ),
                        explanation="按品类统计已完成订单数",
                        tables_used=["orders", "order_items", "products", "categories"],
                        confidence=0.9,
                    )
                return SQLDraft(
                    sql=(
                        "SELECT COUNT(*) AS order_count FROM orders WHERE status = 'completed'"
                        + _time_filter(question, dialect, "orders")
                    ),
                    explanation="统计已完成订单数",
                    tables_used=["orders"],
                    confidence=0.95,
                )

        # Top 产品
        if ("产品" in q or "商品" in q) and any(
            k in q for k in ("top", "排行", "排名", "前", "畅销", "销量")
        ):
            return SQLDraft(
                sql=(
                    f"SELECT p.name AS product_name, cat.name AS category, "
                    f"SUM(oi.quantity) AS total_quantity, {revenue} AS revenue "
                    "FROM order_items oi "
                    "JOIN orders o ON o.id = oi.order_id "
                    "JOIN products p ON p.id = oi.product_id "
                    "JOIN categories cat ON cat.id = p.category_id "
                    f"WHERE o.status = 'completed'{tf} "
                    "GROUP BY p.id, p.name, cat.name "
                    "ORDER BY revenue DESC LIMIT 10"
                ),
                explanation="按销售额对产品排行（Top 10）",
                tables_used=["order_items", "orders", "products", "categories"],
                confidence=0.92,
            )

        # 品类
        if "品类" in q or "分类" in q:
            if "利润" in q or "毛利" in q:
                return SQLDraft(
                    sql=(
                        "SELECT cat.name AS category, "
                        f"{revenue} AS revenue, "
                        "ROUND(SUM(oi.quantity * (oi.unit_price * (1 - oi.discount) - p.cost)), 2) "
                        "AS gross_profit "
                        "FROM order_items oi "
                        "JOIN orders o ON o.id = oi.order_id "
                        "JOIN products p ON p.id = oi.product_id "
                        "JOIN categories cat ON cat.id = p.category_id "
                        f"WHERE o.status = 'completed'{tf} "
                        "GROUP BY cat.name ORDER BY gross_profit DESC"
                    ),
                    explanation="按品类统计销售额与毛利",
                    tables_used=["order_items", "orders", "products", "categories"],
                    confidence=0.9,
                )
            return SQLDraft(
                sql=(
                    f"SELECT cat.name AS category, {revenue} AS revenue, "
                    "SUM(oi.quantity) AS total_quantity "
                    "FROM order_items oi "
                    "JOIN orders o ON o.id = oi.order_id "
                    "JOIN products p ON p.id = oi.product_id "
                    "JOIN categories cat ON cat.id = p.category_id "
                    f"WHERE o.status = 'completed'{tf} "
                    "GROUP BY cat.name ORDER BY revenue DESC"
                ),
                explanation="按产品品类统计销售额",
                tables_used=["order_items", "orders", "products", "categories"],
                confidence=0.9,
            )

        # 大区
        if "地区" in q or "区域" in q or "大区" in q:
            if "利润" in q or "毛利" in q:
                return SQLDraft(
                    sql=(
                        "SELECT r.name AS region, "
                        f"{revenue} AS revenue, "
                        "ROUND(SUM(oi.quantity * (oi.unit_price * (1 - oi.discount) - p.cost)), 2) "
                        "AS gross_profit "
                        "FROM orders o "
                        "JOIN order_items oi ON oi.order_id = o.id "
                        "JOIN products p ON p.id = oi.product_id "
                        "JOIN customers c ON c.id = o.customer_id "
                        "JOIN regions r ON r.id = c.region_id "
                        f"WHERE o.status = 'completed'{tf} "
                        "GROUP BY r.name ORDER BY gross_profit DESC"
                    ),
                    explanation="按大区统计销售额与毛利",
                    tables_used=["orders", "order_items", "products", "customers", "regions"],
                    confidence=0.9,
                )
            return SQLDraft(
                sql=(
                    f"SELECT r.name AS region, {revenue} AS revenue, "
                    "COUNT(DISTINCT o.id) AS order_count "
                    "FROM orders o "
                    "JOIN order_items oi ON oi.order_id = o.id "
                    "JOIN customers c ON c.id = o.customer_id "
                    "JOIN regions r ON r.id = c.region_id "
                    f"WHERE o.status = 'completed'{tf} "
                    "GROUP BY r.name ORDER BY revenue DESC"
                ),
                explanation="按大区统计销售额与订单数",
                tables_used=["orders", "order_items", "customers", "regions"],
                confidence=0.9,
            )

        # 月度趋势
        if any(k in q for k in ("月", "趋势", "每月", "同比", "环比")):
            if "利润" in q or "毛利" in q:
                return SQLDraft(
                    sql=(
                        f"SELECT {month} AS month, {revenue} AS revenue, "
                        "ROUND(SUM(oi.quantity * (oi.unit_price * (1 - oi.discount) - p.cost)), 2) "
                        "AS gross_profit "
                        "FROM orders o "
                        "JOIN order_items oi ON oi.order_id = o.id "
                        "JOIN products p ON p.id = oi.product_id "
                        f"WHERE o.status = 'completed'{tf} "
                        f"GROUP BY {month} ORDER BY month"
                    ),
                    explanation="按月统计销售额与毛利",
                    tables_used=["orders", "order_items", "products"],
                    confidence=0.9,
                )
            return SQLDraft(
                sql=(
                    f"SELECT {month} AS month, {revenue} AS revenue, "
                    "COUNT(DISTINCT o.id) AS order_count "
                    f"{base} GROUP BY {month} ORDER BY month"
                ),
                explanation="按月统计已完成订单销售额与订单数",
                tables_used=["orders", "order_items"],
                confidence=0.9,
            )

        # 收入 / 利润总览
        if any(k in q for k in ("销售额", "营收", "收入", "gmv", "利润", "毛利")):
            if "利润" in q or "毛利" in q:
                return SQLDraft(
                    sql=(
                        "SELECT ROUND(SUM(oi.quantity * oi.unit_price * (1 - oi.discount)), 2) "
                        "AS revenue, "
                        "ROUND(SUM(oi.quantity * (oi.unit_price * (1 - oi.discount) - p.cost)), 2) "
                        "AS gross_profit "
                        "FROM orders o "
                        "JOIN order_items oi ON oi.order_id = o.id "
                        "JOIN products p ON p.id = oi.product_id "
                        "WHERE o.status = 'completed'"
                    ),
                    explanation="统计总销售额与毛利",
                    tables_used=["orders", "order_items", "products"],
                    confidence=0.9,
                )
            return SQLDraft(
                sql=f"SELECT {revenue} AS revenue, COUNT(DISTINCT o.id) AS order_count {base}",
                explanation="统计已完成订单总销售额",
                tables_used=["orders", "order_items"],
                confidence=0.9,
            )

        # 兜底：给出订单明细，并提示 mock 模式限制
        return SQLDraft(
            sql=(
                "SELECT o.order_no, o.order_date, c.name AS customer_name, o.status, "
                "o.channel FROM orders o JOIN customers c ON c.id = o.customer_id "
                "ORDER BY o.order_date DESC LIMIT 20"
            ),
            explanation="Mock 模式未能识别具体指标，返回最近订单明细",
            tables_used=["orders", "customers"],
            confidence=0.3,
        )

    # ------------------------------------------------------------- answer
    def summarize_result(self, question: str, sql: str, columns: list[str],
                         rows: list[list], row_count: int, truncated: bool,
                         preview_n: int = 20) -> str:
        if row_count == 0:
            return "查询执行成功，但没有匹配的数据。可以检查时间范围或筛选条件。"
        head = f"查询完成，共返回 {row_count} 行"
        if truncated:
            head += "（结果已截断）"
        if columns and rows:
            first = rows[0]
            pairs = []
            for col, value in list(zip(columns, first))[:5]:
                pairs.append(f"{col}={value}")
            head += "。首行结果：" + "，".join(pairs)
        return head + "。"

    def answer_with_context(self, question: str, contexts: list[RetrievedContext]) -> str:
        if not contexts:
            return "知识库中未找到相关依据，建议补充文档或换个问法。"
        lines = ["根据知识库资料："]
        for i, ctx in enumerate(contexts[:3], start=1):
            snippet = ctx.text.strip().replace("\n", " ")
            if len(snippet) > 180:
                snippet = snippet[:180] + "…"
            lines.append(f"- {snippet} [{i}]")
        lines.append("\n以上内容来自企业知识库，可查看下方引用来源。")
        return "\n".join(lines)

    def chitchat(self, question: str) -> str:
        return (
            "你好，我是 AISQL 数据智能体。你可以用自然语言查询销售、客户、产品等业务数据，"
            "也可以问我公司制度与产品资料。"
        )

    def analyze_sql(self, *args, **kwargs) -> dict | None:
        return None


def mock_usage() -> Usage:
    return Usage()
