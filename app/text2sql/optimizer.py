"""SQL 开销分析与优化建议（启发式 + 可选 LLM 增强）。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from app.core.config import Settings, get_settings
from app.db.executor import PlanAnalysis
from app.db.schema import SchemaCatalog

_SQL_KEYWORDS = {
    "select", "from", "where", "join", "left", "right", "inner", "outer", "full",
    "on", "and", "or", "group", "by", "order", "having", "limit", "offset", "as",
    "union", "all", "with", "case", "when", "then", "else", "end", "in", "not",
    "like", "between", "is", "null", "distinct", "asc", "desc",
}

_COMPARISON_RE = re.compile(
    r"(?:\b([A-Za-z_]\w*)\.)?\b([A-Za-z_]\w*)\b\s*"
    r"(=|>=|<=|>|<|LIKE|IN|BETWEEN)(?![A-Za-z0-9_])",
    re.I,
)
_TABLE_REF_RE = re.compile(
    r"\b(?:FROM|JOIN)\s+[`\"\[]?([A-Za-z_]\w*)[`\"\]]?(?:\s+(?:AS\s+)?([A-Za-z_]\w*))?",
    re.I,
)
_FUNC_ON_COLUMN_RE = re.compile(
    r"\b(strftime|date_format|date|year|month|day|substr|substring|lower|upper|cast|coalesce)"
    r"\s*\(\s*[`\"\[]?([A-Za-z_]\w*)",
    re.I,
)


@dataclass
class SQLAnalysis:
    plan_summary: str = ""
    full_scan_tables: list[str] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    index_suggestions: list[dict[str, Any]] = field(default_factory=list)
    rewrite_suggestions: list[str] = field(default_factory=list)
    table_suggestions: list[str] = field(default_factory=list)
    duration_ms: int | None = None
    cost_hint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_summary": self.plan_summary,
            "full_scan_tables": self.full_scan_tables,
            "issues": self.issues,
            "index_suggestions": self.index_suggestions,
            "rewrite_suggestions": self.rewrite_suggestions,
            "table_suggestions": self.table_suggestions,
            "duration_ms": self.duration_ms,
            "cost_hint": self.cost_hint,
        }


class SQLOptimizer:
    def __init__(self, catalog: SchemaCatalog, settings: Settings | None = None):
        self.catalog = catalog
        self.settings = settings or get_settings()

    # ------------------------------------------------------------ helpers
    def _alias_map(self, sql: str) -> dict[str, str]:
        mapping: dict[str, str] = {}
        for match in _TABLE_REF_RE.finditer(sql):
            table = match.group(1)
            alias = match.group(2)
            if table.lower() in _SQL_KEYWORDS:
                continue
            mapping[table] = table
            if alias and alias.lower() not in _SQL_KEYWORDS:
                mapping[alias] = table
        return mapping

    def _predicate_columns(
        self, sql: str, alias_map: dict[str, str]
    ) -> dict[str, set[str]]:
        out: dict[str, set[str]] = {}

        def add(alias: str | None, column: str) -> None:
            if not column or column.lower() in _SQL_KEYWORDS:
                return
            table = alias_map.get(alias) if alias else None
            if table:
                out.setdefault(table, set()).add(column)
                return
            for candidate in self.catalog.table_names:
                if column in self.catalog.column_names(candidate):
                    out.setdefault(candidate, set()).add(column)
                    return

        for match in _COMPARISON_RE.finditer(sql):
            add(match.group(1), match.group(2))
        # 连接条件两侧的列都值得建索引
        for match in re.finditer(
            r"\b([A-Za-z_]\w*)\.([A-Za-z_]\w*)\s*=\s*([A-Za-z_]\w*)\.([A-Za-z_]\w*)",
            sql,
        ):
            add(match.group(1), match.group(2))
            add(match.group(3), match.group(4))
        return out

    def _where_columns(
        self, sql: str, alias_map: dict[str, str]
    ) -> dict[str, set[str]]:
        match = re.search(
            r"\bwhere\b(.*?)(?:\bgroup\s+by\b|\border\s+by\b|\bhaving\b|\blimit\b|$)",
            sql,
            re.I | re.S,
        )
        if not match:
            return {}
        return self._predicate_columns(match.group(1), alias_map)

    @staticmethod
    def _iter_list(value: Any) -> list[str]:
        if isinstance(value, list):
            return [str(v).strip() for v in value if str(v).strip()]
        if isinstance(value, str) and value.strip():
            return [value.strip()]
        return []

    # ------------------------------------------------------------ analyze
    def analyze(
        self,
        sql: str,
        plan: PlanAnalysis | None = None,
        *,
        duration_ms: int | None = None,
        llm_data: dict[str, Any] | None = None,
    ) -> SQLAnalysis:
        analysis = SQLAnalysis(duration_ms=duration_ms)
        lowered = sql.lower()
        masked = re.sub(r"'[^']*'", "''", sql)  # 去掉字符串，避免误判

        if plan:
            analysis.plan_summary = plan.summary[:1000]
            analysis.full_scan_tables = list(plan.full_scan_tables)
            if plan.full_scan_tables:
                analysis.issues.append(
                    "执行计划存在全表扫描：" + "、".join(plan.full_scan_tables)
                )

        if re.search(r"\bselect\s+\*", masked, re.I):
            analysis.rewrite_suggestions.append(
                "避免 SELECT *，只取实际需要的列，可减少 IO 与网络传输。"
            )

        if re.search(r"\blike\s+'%", sql, re.I):
            analysis.issues.append("LIKE 以通配符开头，无法使用普通 B-Tree 索引。")
            analysis.rewrite_suggestions.append(
                "前缀模糊匹配建议使用全文索引（MySQL FULLTEXT / SQLite FTS5），或改为前缀匹配 '关键词%'。"
            )

        if "where" in lowered and _FUNC_ON_COLUMN_RE.search(sql):
            analysis.issues.append("WHERE 中对列使用函数，可能导致索引失效。")
            analysis.rewrite_suggestions.append(
                "把函数从列上移走，例如将 strftime('%Y', order_date) = '2026' "
                "改写为 order_date >= '2026-01-01' AND order_date < '2027-01-01'。"
            )

        if re.search(r"\border\s+by\b", masked, re.I) and not re.search(
            r"\blimit\b", masked, re.I
        ):
            analysis.issues.append("ORDER BY 未配合 LIMIT，排序结果集可能很大。")
            analysis.rewrite_suggestions.append("为排序查询添加 LIMIT，并在排序列上评估索引。")

        offset_match = re.search(r"\blimit\s+(\d+)\s*,\s*(\d+)", masked, re.I)
        if offset_match and int(offset_match.group(1)) >= 500:
            analysis.issues.append(f"深分页 OFFSET={offset_match.group(1)}，扫描成本高。")
            analysis.rewrite_suggestions.append(
                "深分页建议改为 keyset 分页（WHERE id > 上一页最大 id ORDER BY id LIMIT N）。"
            )

        if re.search(r"\bnot\s+in\s*\(\s*select\b", masked, re.I):
            analysis.rewrite_suggestions.append(
                "NOT IN 子查询建议改写为 LEFT JOIN ... WHERE key IS NULL 或 NOT EXISTS，"
                "并注意 NULL 语义差异。"
            )

        if re.search(r"\bcross\s+join\b", masked, re.I):
            analysis.issues.append("存在 CROSS JOIN，可能产生笛卡尔积。")

        join_count = len(re.findall(r"\bjoin\b", lowered))
        if join_count >= 4:
            analysis.issues.append(f"查询包含 {join_count} 个 JOIN，建议评估是否可拆分或使用汇总表。")

        if "count(" in lowered and join_count >= 2:
            analysis.issues.append(
                "多表 JOIN 后聚合 COUNT，需确认是否因一对多关系导致重复计数（优先 COUNT(DISTINCT ...)）。"
            )

        alias_map = self._alias_map(sql)
        predicate_cols = self._predicate_columns(sql, alias_map)
        where_cols = self._where_columns(sql, alias_map)
        analysis.index_suggestions = self._index_suggestions(
            analysis.full_scan_tables, predicate_cols, where_cols, alias_map
        )
        analysis.table_suggestions = self._table_suggestions(
            sql, lowered, alias_map, analysis.full_scan_tables, join_count
        )

        if duration_ms is not None:
            if duration_ms >= self.settings.sql_slow_threshold_ms:
                analysis.cost_hint = f"查询耗时 {duration_ms}ms，超过慢查询阈值，建议优先处理索引问题。"
            else:
                analysis.cost_hint = f"查询耗时 {duration_ms}ms，当前响应可接受。"
        elif analysis.issues:
            analysis.cost_hint = "根据执行计划推断存在可优化点。"

        if llm_data:
            self._merge_llm(analysis, llm_data)
        return analysis

    def _index_suggestions(
        self,
        full_scan_tables: list[str],
        predicate_cols: dict[str, set[str]],
        where_cols: dict[str, set[str]],
        alias_map: dict[str, str],
    ) -> list[dict[str, Any]]:
        suggestions: list[dict[str, Any]] = []
        seen: set[tuple[str, tuple[str, ...]]] = set()
        for table in full_scan_tables:
            real_table = (
                alias_map.get(table)
                or self.catalog.find_table_by_name(table)
                or table
            )
            if real_table not in self.catalog.tables:
                continue
            # 优先 WHERE 过滤列，其次连接列
            cols = sorted(where_cols.get(real_table, set()))[:2]
            if not cols:
                cols = sorted(predicate_cols.get(real_table, set()))[:2]
            if not cols:
                continue
            valid = [c for c in cols if c in self.catalog.column_names(real_table)]
            if not valid or self._has_covering_index(real_table, valid):
                continue
            key = (real_table, tuple(valid))
            if key in seen:
                continue
            seen.add(key)
            index_name = f"idx_{real_table}_{'_'.join(valid)}"[:60]
            ddl = f"CREATE INDEX {index_name} ON {real_table} ({', '.join(valid)});"
            suggestions.append(
                {
                    "table": real_table,
                    "columns": valid,
                    "rationale": f"该表在查询中被全表扫描，为过滤/连接列建立联合索引可减少扫描行数。",
                    "ddl": ddl,
                }
            )
            if len(suggestions) >= 5:
                break
        return suggestions

    def _table_suggestions(
        self,
        sql: str,
        lowered: str,
        alias_map: dict[str, str],
        full_scan_tables: list[str],
        join_count: int,
    ) -> list[str]:
        suggestions: list[str] = []

        if re.search(r"\blike\s+'%", sql, re.I):
            suggestions.append(
                "高频前缀模糊匹配建议使用全文索引（MySQL FULLTEXT / SQLite FTS5），"
                "或把关键词抽取到独立的搜索索引中。"
            )
        if re.search(r"\bselect\s+\*", sql, re.I):
            suggestions.append(
                "宽表只取必要字段；冷热字段差异大时可拆分主表与扩展表，降低单行宽度与 IO。"
            )
        if join_count >= 2 and re.search(r"\b(count|sum|avg|min|max)\s*\(", lowered):
            suggestions.append(
                "高频多表聚合可考虑按业务粒度建立汇总表/物化视图（如按日-大区-品类预聚合），"
                "用存储换查询时的 JOIN 开销。"
            )
        for table in full_scan_tables:
            real_table = alias_map.get(table) or self.catalog.find_table_by_name(table) or table
            info = self.catalog.get(real_table)
            if info and (info.row_count or 0) >= 1_000_000:
                suggestions.append(
                    f"{real_table} 数据量较大（约 {info.row_count} 行），建议按时间或业务键分区，"
                    "并归档历史冷数据。"
                )
        # 去重保序
        seen: set[str] = set()
        out: list[str] = []
        for item in suggestions:
            if item not in seen:
                seen.add(item)
                out.append(item)
        return out

    def _has_covering_index(self, table: str, columns: list[str]) -> bool:
        info = self.catalog.get(table)
        if not info:
            return False
        wanted = tuple(c.lower() for c in columns)
        for idx in info.indexes:
            idx_cols = tuple(str(c).lower() for c in (idx.get("columns") or []))
            # 已有索引以建议列为前缀时，才认为已覆盖
            if idx_cols and idx_cols[: len(wanted)] == wanted:
                return True
        return False

    def _merge_llm(self, analysis: SQLAnalysis, data: dict[str, Any]) -> None:
        for issue in self._iter_list(data.get("issues")):
            if issue not in analysis.issues:
                analysis.issues.append(issue)

        for item in data.get("index_suggestions") or []:
            if not isinstance(item, dict):
                continue
            table = str(item.get("table") or "")
            cols = self._iter_list(item.get("columns"))
            real_table = self.catalog.find_table_by_name(table)
            if not real_table or not cols:
                continue
            valid_cols = [c for c in cols if c in self.catalog.column_names(real_table)]
            if not valid_cols:
                continue
            ddl = str(item.get("ddl") or "").strip()
            if not ddl:
                ddl = (
                    f"CREATE INDEX idx_{real_table}_{'_'.join(valid_cols)} "
                    f"ON {real_table} ({', '.join(valid_cols)});"
                )
            if any(s.get("ddl") == ddl for s in analysis.index_suggestions):
                continue
            analysis.index_suggestions.append(
                {
                    "table": real_table,
                    "columns": valid_cols,
                    "rationale": str(item.get("rationale") or "LLM 建议"),
                    "ddl": ddl,
                }
            )

        for rewrite in self._iter_list(data.get("rewrite_suggestions")):
            if rewrite not in analysis.rewrite_suggestions:
                analysis.rewrite_suggestions.append(rewrite)

        for table_tip in self._iter_list(data.get("table_suggestions")):
            if table_tip not in analysis.table_suggestions:
                analysis.table_suggestions.append(table_tip)
