"""外部化 SQL 模板库、语义候选召回与模板选择。

设计原则：
- 模板 SQL 与参数定义存放在 data/templates/library.json，代码不含具体业务 SQL；
- 按表统计使用次数，每个表只取最常用的前 10 个模板作为候选；
- 用语义相似度对候选排序，再交给 DeepSeek 选择模板并填参；
- 没有候选或模型认为模板不合适时，返回 None，走 Agent / Text-to-SQL 自由生成，
  由 Prompt 中的表结构元数据兜底。
"""
from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from app.core.config import BASE_DIR
from app.core.exceptions import TemplateError
from app.core.logging import get_logger

logger = get_logger(__name__)

_IF_RE = re.compile(r"\{\{#if\s+(\w+)\s*\}\}(.*?)\{\{/if\}\}", re.S)
_VAR_RE = re.compile(r"\{\{\s*(\w+)\s*\}\}")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_RANK_EXPRESSIONS = {
    "revenue": "revenue",
    "gross_profit": "gross_profit",
    "order_count": "order_count",
    "avg_order_value": "avg_order_value",
    "quantity": "quantity",
}


@dataclass(frozen=True)
class TemplateParam:
    name: str
    type: str  # enum | int | date | year | recent_days | string
    description: str = ""
    required: bool = False
    default: Any = None
    enum: tuple[str, ...] | None = None
    minimum: int | None = None
    maximum: int | None = None
    max_length: int = 64

    def to_dict(self, values: list[str] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": self.name,
            "type": self.type,
            "description": self.description,
            "required": self.required,
        }
        if self.default is not None:
            payload["default"] = self.default
        if self.enum:
            payload["enum"] = list(self.enum)
        if self.minimum is not None:
            payload["minimum"] = self.minimum
        if self.maximum is not None:
            payload["maximum"] = self.maximum
        if values:
            sample = values if len(values) <= 12 else values[:10]
            payload["values"] = sample
            if len(values) > len(sample):
                payload["values_note"] = f"共 {len(values)} 个可选值，这里仅展示部分"
        return payload


@dataclass(frozen=True)
class SQLTemplate:
    name: str
    title: str
    description: str
    keywords: tuple[str, ...]
    params: tuple[TemplateParam, ...]
    sql: str | dict[str, str] | None = None
    variants: dict[str, str | dict[str, str]] | None = None
    variant_param: str | None = None
    tables: tuple[str, ...] = ()
    examples: tuple[str, ...] = ()
    output: str = ""

    def param(self, name: str) -> TemplateParam | None:
        return next((p for p in self.params if p.name == name), None)

    def to_dict(
        self,
        filter_values: dict[str, list[str]] | None = None,
        usage: int = 0,
        score: float | None = None,
    ) -> dict[str, Any]:
        filter_values = filter_values or {}
        payload = {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "tables": list(self.tables),
            "params": [p.to_dict(filter_values.get(p.name)) for p in self.params],
            "examples": list(self.examples),
            "output": self.output,
            "usage_count": usage,
        }
        if score is not None:
            payload["score"] = round(score, 4)
        return payload


@dataclass
class RenderedTemplate:
    template: SQLTemplate
    sql: str
    params: dict[str, Any]
    variant: str | None = None


@dataclass
class TemplateSelection:
    template: str
    params: dict[str, Any]
    confidence: float = 0.9
    method: str = "llm"
    reason: str = ""


@dataclass
class TemplateCandidate:
    template: SQLTemplate
    score: float = 0.0
    usage: int = 0


def load_filter_values(engine) -> dict[str, list[str]]:
    """从业务库加载过滤参数可选值，供 Prompt 和参数校验使用。"""
    from sqlalchemy import text

    specs = {
        "region": "SELECT name FROM regions ORDER BY id LIMIT 500",
        "category": "SELECT name FROM categories ORDER BY id LIMIT 500",
        "industry": "SELECT DISTINCT industry FROM customers WHERE industry IS NOT NULL LIMIT 500",
        "channel": "SELECT DISTINCT channel FROM orders WHERE channel IS NOT NULL LIMIT 500",
        "customer_level": "SELECT DISTINCT level FROM customers WHERE level IS NOT NULL LIMIT 500",
        "department": "SELECT DISTINCT department FROM employees WHERE department IS NOT NULL LIMIT 500",
        "employee_name": "SELECT name FROM employees ORDER BY id LIMIT 500",
        "product": "SELECT name FROM products ORDER BY id LIMIT 500",
        "customer": "SELECT name FROM customers ORDER BY id LIMIT 500",
    }
    values: dict[str, list[str]] = {}
    with engine.connect() as conn:
        for key, sql in specs.items():
            try:
                values[key] = [str(row[0]) for row in conn.execute(text(sql)) if row[0]]
            except Exception as exc:  # pragma: no cover - 表不存在时忽略
                logger.debug("加载模板过滤值失败 %s: %s", key, exc)
    return values


def _quote(value: Any) -> str:
    text_value = str(value).replace("'", "''")
    return f"'{text_value}'"


def _sql_literal(value: str) -> str:
    return _quote(value)


def _cosine(left: list[float] | None, right: list[float] | None) -> float:
    if not left or not right:
        return 0.0
    dot = sum(a * b for a, b in zip(left, right))
    norm_left = math.sqrt(sum(a * a for a in left))
    norm_right = math.sqrt(sum(b * b for b in right))
    if norm_left < 1e-12 or norm_right < 1e-12:
        return 0.0
    return dot / (norm_left * norm_right)


def load_template_library(path: str | Path) -> list[SQLTemplate]:
    """从外部 JSON 加载模板；模板文件可独立于代码修改。"""
    file_path = Path(path)
    if not file_path.exists():
        logger.warning("模板文件不存在: %s，模板功能将为空", file_path)
        return []
    try:
        payload = json.loads(file_path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.error("读取模板文件失败 %s: %s", file_path, exc)
        return []
    items = payload.get("templates") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        logger.error("模板文件格式错误：缺少 templates 列表")
        return []

    templates: list[SQLTemplate] = []
    seen: set[str] = set()
    for raw in items:
        if not isinstance(raw, dict) or not raw.get("name"):
            logger.warning("跳过无效模板: %r", raw)
            continue
        name = str(raw["name"])
        if name in seen:
            logger.warning("跳过重复模板: %s", name)
            continue
        try:
            params = tuple(
                TemplateParam(
                    name=str(p["name"]),
                    type=str(p["type"]),
                    description=str(p.get("description") or ""),
                    required=bool(p.get("required", False)),
                    default=p.get("default"),
                    enum=tuple(p["enum"]) if p.get("enum") else None,
                    minimum=p.get("minimum"),
                    maximum=p.get("maximum"),
                    max_length=int(p.get("max_length", 64)),
                )
                for p in raw.get("params", [])
            )
            template = SQLTemplate(
                name=name,
                title=str(raw.get("title") or name),
                description=str(raw.get("description") or ""),
                keywords=tuple(raw.get("keywords") or ()),
                params=params,
                sql=raw.get("sql"),
                variants=raw.get("variants"),
                variant_param=raw.get("variant_param"),
                tables=tuple(raw.get("tables") or ()),
                examples=tuple(raw.get("examples") or ()),
                output=str(raw.get("output") or ""),
            )
            if not template.sql and not template.variants:
                logger.warning("跳过无 SQL 的模板: %s", name)
                continue
            templates.append(template)
            seen.add(name)
        except Exception as exc:
            logger.warning("加载模板 %s 失败: %s", name, exc)
    logger.info("loaded %d SQL templates from %s", len(templates), file_path)
    return templates


class TemplateRegistry:
    def __init__(
        self,
        template_file: str | Path | None = None,
        *,
        templates: list[SQLTemplate] | None = None,
        filter_values: dict[str, list[str]] | None = None,
        embedder=None,
        usage_store=None,
    ):
        self.template_file = Path(
            template_file or (BASE_DIR / "data" / "templates" / "library.json")
        )
        loaded = templates if templates is not None else load_template_library(self.template_file)
        self.templates: dict[str, SQLTemplate] = {t.name: t for t in loaded}
        self.filter_values = filter_values or {}
        self.embedder = embedder
        self.usage_store = usage_store
        self._documents = {
            t.name: self._template_document(t) for t in self.templates.values()
        }
        self._vectors: dict[str, list[float]] = {}
        self._build_vectors()

    @staticmethod
    def _template_document(template: SQLTemplate) -> str:
        return "\n".join(
            [
                f"{template.title}（{template.name}）",
                template.description,
                "关键词：" + "、".join(template.keywords),
                "涉及表：" + "、".join(template.tables),
                "示例：" + "；".join(template.examples),
            ]
        )

    def _build_vectors(self) -> None:
        if not self.embedder or not self._documents:
            return
        try:
            vectors = self.embedder.embed_documents(list(self._documents.values()))
            self._vectors = dict(zip(self._documents.keys(), vectors))
        except Exception as exc:  # pragma: no cover - 向量模型异常时退化为语义不可用
            logger.warning("模板向量构建失败，退化为使用频次召回: %s", exc)

    # ------------------------------------------------------------ usage
    def _usage_counts(self) -> dict[str, int]:
        if self.usage_store is None:
            return {}
        try:
            return self.usage_store.counts()
        except Exception as exc:  # pragma: no cover
            logger.warning("读取模板使用次数失败: %s", exc)
            return {}

    def record_usage(self, name: str) -> None:
        if self.usage_store is None or name not in self.templates:
            return
        try:
            self.usage_store.record(name)
        except Exception as exc:  # pragma: no cover
            logger.warning("记录模板使用次数失败: %s", exc)

    # ------------------------------------------------------------ retrieval
    def candidates(
        self,
        question: str,
        tables: list[str] | tuple[str, ...] | None = None,
        limit: int = 8,
    ) -> list[TemplateCandidate]:
        if not self.templates:
            return []
        counts = self._usage_counts()
        tables = list(tables or [])
        pool: dict[str, SQLTemplate] = {}

        # 每个表按使用次数取前 10 个模板
        for table in tables:
            items = [t for t in self.templates.values() if table in t.tables]
            items.sort(key=lambda t: (counts.get(t.name, 0), t.name), reverse=True)
            for template in items[:10]:
                pool[template.name] = template

        # 没有表上下文时，取全局高频模板作为候选池
        if not pool:
            items = sorted(
                self.templates.values(),
                key=lambda t: (counts.get(t.name, 0), t.name),
                reverse=True,
            )
            for template in items[:20]:
                pool[template.name] = template

        query_vector = None
        if self.embedder:
            try:
                query_vector = self.embedder.embed_query(question)
            except Exception as exc:  # pragma: no cover
                logger.warning("模板查询向量失败: %s", exc)

        scored: list[TemplateCandidate] = []
        for template in pool.values():
            usage = counts.get(template.name, 0)
            similarity = _cosine(query_vector, self._vectors.get(template.name))
            # 使用频次只做轻量加权；语义相似度仍主导候选排序
            score = similarity + min(0.15, math.log1p(usage) * 0.02)
            scored.append(
                TemplateCandidate(template=template, score=score, usage=usage)
            )
        scored.sort(key=lambda c: (c.score, c.usage), reverse=True)
        return scored[: max(1, limit)]

    def summary(
        self,
        query: str | None = None,
        tables: list[str] | tuple[str, ...] | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        if query or tables:
            candidates = self.candidates(query or "", tables, limit=limit)
            return [
                c.template.to_dict(
                    self.filter_values, usage=c.usage, score=c.score
                )
                for c in candidates
            ]
        counts = self._usage_counts()
        items = sorted(
            self.templates.values(),
            key=lambda t: (counts.get(t.name, 0), t.name),
            reverse=True,
        )
        return [
            t.to_dict(self.filter_values, usage=counts.get(t.name, 0))
            for t in items
        ]

    def top_by_table(self, limit: int = 10) -> dict[str, list[dict[str, Any]]]:
        counts = self._usage_counts()
        tables = sorted({table for t in self.templates.values() for table in t.tables})
        result: dict[str, list[dict[str, Any]]] = {}
        for table in tables:
            items = [t for t in self.templates.values() if table in t.tables]
            items.sort(key=lambda t: (counts.get(t.name, 0), t.name), reverse=True)
            result[table] = [
                {
                    "name": t.name,
                    "title": t.title,
                    "usage_count": counts.get(t.name, 0),
                }
                for t in items[:limit]
            ]
        return result

    def catalog_for_candidates(self, candidates: list[TemplateCandidate]) -> str:
        lines = ["只能从以下候选 SQL 模板中选择；模板不合适就返回 null："]
        for candidate in candidates:
            template = candidate.template
            param_bits = []
            for param in template.params:
                bit = f"{param.name}:{param.type}"
                if param.required:
                    bit += "!"
                if param.enum:
                    bit += "[" + "/".join(param.enum) + "]"
                if param.default is not None:
                    bit += f"={param.default}"
                param_bits.append(bit)
            lines.append(
                f"- {template.name} | {template.title} | {template.description}"
                f" | 已使用 {candidate.usage} 次"
            )
            lines.append(f"  参数: {', '.join(param_bits)}")
            if template.tables:
                lines.append(f"  涉及表: {', '.join(template.tables)}")
            if template.examples:
                lines.append(f"  示例: {'；'.join(template.examples)}")
            if template.output:
                lines.append(f"  输出列: {template.output}")
        for key in ("region", "category", "industry", "channel", "customer_level", "department"):
            values = self.filter_values.get(key)
            if values and len(values) <= 12:
                lines.append(f"可选 {key}: {'/'.join(values)}")
        return "\n".join(lines)

    def catalog_for_prompt(self) -> str:
        return self.catalog_for_candidates(self.candidates("", None, limit=20))

    # ------------------------------------------------------------ render
    def get(self, name: str) -> SQLTemplate | None:
        return self.templates.get(name)

    def all(self) -> list[SQLTemplate]:
        return list(self.templates.values())

    def render(self, name: str, params: dict[str, Any], dialect: str) -> RenderedTemplate:
        template = self.get(name)
        if not template:
            raise TemplateError(f"未知 SQL 模板: {name}")
        if not isinstance(params, dict):
            raise TemplateError("模板参数必须是 JSON 对象")

        clean = self._validate(template, params)
        values = self._build_values(clean)
        variant = clean.get(template.variant_param) if template.variant_param else None
        sql_template = self._pick_sql(template, variant, dialect)
        sql = self._render_sql(sql_template, values)
        return RenderedTemplate(
            template=template, sql=sql.strip(), params=clean, variant=variant
        )

    def _validate(self, template: SQLTemplate, raw: dict[str, Any]) -> dict[str, Any]:
        clean: dict[str, Any] = {}
        for param in template.params:
            value = raw.get(param.name)
            if isinstance(value, str):
                value = value.strip()
            if value is None or value == "":
                if param.default is not None:
                    clean[param.name] = param.default
                    continue
                if param.required:
                    raise TemplateError(f"模板参数缺失: {param.name}")
                continue

            if param.type == "enum":
                candidate = str(value).lower()
                allowed = tuple(v.lower() for v in (param.enum or ()))
                if candidate not in allowed:
                    raise TemplateError(
                        f"参数 {param.name} 取值无效: {value}，可选: {', '.join(param.enum or ())}"
                    )
                clean[param.name] = candidate
            elif param.type == "int":
                try:
                    number = int(value)
                except (TypeError, ValueError) as exc:
                    raise TemplateError(f"参数 {param.name} 必须是整数") from exc
                if param.minimum is not None:
                    number = max(int(param.minimum), number)
                if param.maximum is not None:
                    number = min(int(param.maximum), number)
                clean[param.name] = number
            elif param.type == "year":
                try:
                    number = int(value)
                except (TypeError, ValueError) as exc:
                    raise TemplateError(f"参数 {param.name} 必须是年份") from exc
                if not (param.minimum or 2000) <= number <= (param.maximum or 2100):
                    raise TemplateError(f"年份超出范围: {number}")
                clean[param.name] = number
            elif param.type == "recent_days":
                try:
                    number = int(value)
                except (TypeError, ValueError) as exc:
                    raise TemplateError("recent_days 必须是整数") from exc
                number = max(param.minimum or 1, min(param.maximum or 3650, number))
                clean[param.name] = number
            elif param.type == "date":
                text_value = str(value)
                if not _DATE_RE.match(text_value):
                    raise TemplateError(f"参数 {param.name} 必须是 YYYY-MM-DD")
                try:
                    parsed = date.fromisoformat(text_value)
                except ValueError as exc:
                    raise TemplateError(f"参数 {param.name} 日期无效: {value}") from exc
                clean[param.name] = parsed.isoformat()
            elif param.type == "string":
                text_value = str(value).replace("\x00", "").strip()
                if not text_value:
                    continue
                clean[param.name] = text_value[: param.max_length]
            else:
                raise TemplateError(f"不支持的模板参数类型: {param.type}")

        if bool(clean.get("start_date")) != bool(clean.get("end_date")):
            raise TemplateError("start_date 与 end_date 必须同时提供")
        if clean.get("start_date") and clean.get("end_date"):
            if clean["start_date"] >= clean["end_date"]:
                raise TemplateError("start_date 必须早于 end_date")
        return clean

    def _build_values(self, clean: dict[str, Any]) -> dict[str, Any]:
        values: dict[str, Any] = {}

        status = clean.get("status")
        if status and status != "any":
            values["status_value"] = _sql_literal(status)

        start = clean.get("start_date")
        end = clean.get("end_date")
        if not start and clean.get("year"):
            year = int(clean["year"])
            start = f"{year}-01-01"
            end = f"{year + 1}-01-01"
        if not start and clean.get("recent_days"):
            days = int(clean["recent_days"])
            today = date.today()
            start = (today - timedelta(days=days)).isoformat()
            end = (today + timedelta(days=1)).isoformat()
        if start and end:
            values["start_date"] = _sql_literal(start)
            values["end_date"] = _sql_literal(end)

        for name in clean:
            if name in ("status", "year", "start_date", "end_date", "recent_days",
                        "dimension", "rank_by", "metric", "direction"):
                continue
            value = clean[name]
            if isinstance(value, int):
                values[name] = value
            elif isinstance(value, str):
                values[name] = _sql_literal(value)

        if "metric" in clean:
            values["metric_expr"] = str(clean["metric"])
        if "direction" in clean:
            values["direction_expr"] = (
                "ASC" if str(clean["direction"]).lower() == "asc" else "DESC"
            )
        if "rank_by" in clean:
            values["rank_expr"] = _RANK_EXPRESSIONS.get(
                str(clean["rank_by"]), "revenue"
            )
        if "top_n" in clean:
            values["top_n"] = int(clean["top_n"])
        if "limit" in clean:
            values["limit"] = int(clean["limit"])
        if "stock_threshold" in clean:
            values["stock_threshold"] = int(clean["stock_threshold"])
        return values

    def _pick_sql(self, template: SQLTemplate, variant: str | None, dialect: str) -> str:
        if template.variants:
            if not variant or variant not in template.variants:
                raise TemplateError(
                    f"模板 {template.name} 需要有效参数 {template.variant_param}"
                )
            spec = template.variants[variant]
            if isinstance(spec, dict):
                return spec.get(dialect) or spec.get("default") or ""
            return spec
        if isinstance(template.sql, dict):
            return template.sql.get(dialect) or template.sql.get("default") or ""
        return template.sql or ""

    def _render_sql(self, sql: str, values: dict[str, Any]) -> str:
        def replace_if(match: re.Match[str]) -> str:
            key = match.group(1)
            return match.group(2) if values.get(key) not in (None, "", 0) else ""

        previous = None
        while previous != sql:
            previous = sql
            sql = _IF_RE.sub(replace_if, sql)

        def replace_var(match: re.Match[str]) -> str:
            key = match.group(1)
            if key not in values:
                raise TemplateError(f"模板渲染缺少参数: {key}")
            return str(values[key])

        sql = _VAR_RE.sub(replace_var, sql)
        sql = re.sub(r"\n[ \t]*\n(?:[ \t]*\n)+", "\n\n", sql)
        return sql


class TemplateSelector:
    """离线时用规则解析模板，云端模式用语义候选召回并由模型填参。"""

    def __init__(self, registry: TemplateRegistry, llm, settings, dialect: str):
        self.registry = registry
        self.llm = llm
        self.settings = settings
        self.dialect = dialect

    async def select(self, question: str, tables: list[str] | None = None):
        from app.llm.types import Usage

        if (self.settings.template_selector_mode or "llm").lower() == "off":
            return None, Usage()

        if getattr(self.llm, "mode", None) == "offline":
            from app.text2sql.local import match_local_template

            matched = match_local_template(question, self.registry.filter_values)
            if matched:
                name, params = matched
                template = self.registry.get(name)
                if template and self._coverage_ok(question, template, params):
                    return TemplateSelection(
                        template=name, params=params, confidence=1.0, method="rule",
                        reason="完整匹配本地查询模板",
                    ), Usage()
            return None, Usage()

        if not self.llm or self.llm.mock:
            return None, Usage()

        candidates = self.registry.candidates(question, tables, limit=8)
        if not candidates:
            return None, Usage()
        try:
            data, usage = await self.llm.select_template(
                question,
                self.registry.catalog_for_candidates(candidates),
                self.dialect,
            )
        except Exception as exc:  # pragma: no cover - LLM 失败走 Agent
            logger.warning("LLM 模板选择失败，交给 Agent: %s", exc)
            return None, Usage()

        selection = self._from_llm(
            data,
            {candidate.template.name for candidate in candidates},
            question=question,
        )
        if selection and selection.confidence < self.settings.template_confidence_threshold:
            return None, usage
        return selection, usage

    @staticmethod
    def _required_outputs(question: str) -> set[str]:
        """问题要求的关键输出概念。

        这是“模板是否覆盖问题”的通用校验，不是问题到模板的硬编码映射：
        模板仍由 LLM 选择，但如果输出列缺少问题要求的关键字段，就回退 Agent。
        """
        q = (question or "").lower()
        required: set[str] = set()
        if any(k in q for k in ("同比", "环比", "复购", "留存", "增长率", "增幅")):
            required.add("__unsupported__")
        if any(k in q for k in ("客户数", "客户数量", "多少客户", "几个客户")):
            required.add("customer_count")
        if any(k in q for k in ("订单数", "订单量", "多少订单", "几笔订单")):
            required.add("order_count")
        if any(k in q for k in ("毛利", "利润")):
            required.add("gross_profit")
        if "客单价" in q:
            required.add("avg_order_value")
        elif any(k in q for k in ("单价", "价格", "售价")):
            required.add("unit_price")
        if any(k in q for k in ("销量", "销售数量", "件数")):
            required.add("quantity")
        if any(k in q for k in ("销售额", "营收", "收入", "gmv")):
            required.add("revenue")
        if "部门" in q:
            required.add("department")
        if any(k in q for k in ("支付方式", "回款方式")):
            required.add("method")
        if any(k in q for k in ("回款金额", "支付金额", "回款总额")):
            required.add("total_amount")
        if any(k in q for k in ("支付笔数", "回款笔数")):
            required.add("payment_count")
        if "库存" in q:
            required.add("stock")
        if "成本" in q:
            required.add("cost")
        if any(k in q for k in ("平均薪资", "平均工资")):
            required.add("avg_salary")
        if "最高薪资" in q:
            required.add("max_salary")
        if "最低薪资" in q:
            required.add("min_salary")
        if any(k in q for k in ("员工数", "员工人数", "多少员工", "几个人")):
            required.add("employee_count")
        return required

    def _coverage_ok(
        self, question: str, template: "SQLTemplate", params: dict
    ) -> bool:
        required = self._required_outputs(question)
        if not required:
            return True
        if "__unsupported__" in required:
            return False
        output = (template.output or "").lower()
        if not output:
            return False
        for concept in required:
            if concept not in output:
                logger.info(
                    "模板输出未覆盖问题要求: template=%s output=%s required=%s",
                    template.name, template.output, sorted(required),
                )
                return False
        return True

    def _from_llm(
        self,
        data: dict | None,
        allowed_names: set[str] | None = None,
        question: str = "",
    ) -> TemplateSelection | None:
        if not data:
            return None
        name = str(data.get("template") or "").strip()
        if not name:
            return None
        if allowed_names is not None and name not in allowed_names:
            logger.warning("LLM 选择了候选集之外的模板: %s", name)
            return None
        template = self.registry.get(name)
        if not template:
            logger.warning("LLM 选择了不存在的模板: %s", name)
            return None
        params = data.get("params")
        if not isinstance(params, dict):
            params = {}
        try:
            self.registry.render(name, params, self.dialect)
        except TemplateError as exc:
            logger.warning("LLM 模板参数校验失败: %s", exc)
            return None
        if not self._coverage_ok(question, template, params):
            logger.info("模板未完整覆盖问题，回退 Agent: %s", name)
            return None
        try:
            confidence = float(data.get("confidence", 0.8))
        except (TypeError, ValueError):
            confidence = 0.8
        return TemplateSelection(
            template=name,
            params=params,
            confidence=max(0.0, min(1.0, confidence)),
            method="llm",
            reason=str(data.get("reason", "")),
        )
