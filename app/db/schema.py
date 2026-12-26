"""业务库元数据目录：表结构、注释、行数、示例值，供检索与 Prompt 注入。"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from app.core.logging import get_logger
from app.db.descriptions import DEFAULT_TABLE_DESCRIPTIONS, METRIC_DEFINITIONS

logger = get_logger(__name__)

_SAMPLE_COLUMNS = {
    "status", "channel", "level", "industry", "department", "method", "name",
}

_KEYWORD_TABLE_MAP: list[tuple[tuple[str, ...], str]] = [
    (("大区", "区域", "地区", "省份", "城市"), "regions"),
    (("客户", "用户", "会员", "企业", "行业"), "customers"),
    (("品类", "类别", "分类"), "categories"),
    (("产品", "商品", "库存", "售价", "单价", "成本"), "products"),
    (("员工", "销售员", "销售代表", "部门", "薪资", "工资", "入职"), "employees"),
    (("订单", "下单", "渠道", "取消", "退款"), "orders"),
    (("销售额", "营收", "收入", "毛利", "折扣", "销量", "明细", "gmv"), "order_items"),
    (("回款", "支付", "付款", "收款", "转账"), "payments"),
]


@dataclass
class ColumnInfo:
    name: str
    type: str
    nullable: bool = True
    primary_key: bool = False
    comment: str = ""
    foreign_key: str | None = None

    def render(self) -> str:
        bits = [f"{self.name} {self.type}"]
        if self.primary_key:
            bits.append("PK")
        if self.foreign_key:
            bits.append(f"FK->{self.foreign_key}")
        if self.comment:
            bits.append(self.comment)
        return ", ".join(bits)


@dataclass
class TableInfo:
    name: str
    description: str
    columns: list[ColumnInfo] = field(default_factory=list)
    row_count: int | None = None
    sample_values: dict[str, list[str]] = field(default_factory=dict)
    indexes: list[dict[str, Any]] = field(default_factory=list)

    def table_doc(self) -> str:
        lines = [f"表名: {self.name}", f"说明: {self.description}"]
        if self.row_count is not None:
            lines.append(f"行数: {self.row_count}")
        lines.append("字段:")
        for col in self.columns:
            lines.append(f"- {col.render()}")
        if self.sample_values:
            lines.append("枚举示例:")
            for col, values in self.sample_values.items():
                lines.append(f"- {col}: {', '.join(values)}")
        return "\n".join(lines)

    def to_prompt(self) -> str:
        return self.table_doc()

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "row_count": self.row_count,
            "columns": [
                {
                    "name": c.name,
                    "type": c.type,
                    "nullable": c.nullable,
                    "primary_key": c.primary_key,
                    "comment": c.comment,
                    "foreign_key": c.foreign_key,
                }
                for c in self.columns
            ],
            "sample_values": self.sample_values,
            "indexes": self.indexes,
        }


class SchemaCatalog:
    """从业务库反射元数据，并合并中文描述。"""

    def __init__(self, engine: Engine, descriptions_path: Path | None = None):
        self.engine = engine
        self.dialect = engine.dialect.name
        self.tables: dict[str, TableInfo] = {}
        self._descriptions = self._load_descriptions(descriptions_path)
        self.refresh()

    @staticmethod
    def _load_descriptions(path: Path | None) -> dict[str, dict[str, str]]:
        merged: dict[str, dict[str, str]] = {
            table: dict(cols) for table, cols in DEFAULT_TABLE_DESCRIPTIONS.items()
        }
        if path and Path(path).exists():
            try:
                data = json.loads(Path(path).read_text(encoding="utf-8"))
                for table, cols in data.items():
                    merged.setdefault(table, {}).update(cols)
            except Exception as exc:  # pragma: no cover - 用户文件异常
                logger.warning("读取 schema_descriptions.json 失败: %s", exc)
        return merged

    # ---------------------------------------------------------------- refresh
    def refresh(self) -> None:
        inspector = inspect(self.engine)
        names = inspector.get_table_names()
        tables: dict[str, TableInfo] = {}
        for name in names:
            desc_map = self._descriptions.get(name, {})
            description = desc_map.get("__desc__", f"{name} 业务表")
            pk_cols = set(
                inspector.get_pk_constraint(name).get("constrained_columns") or []
            )
            fk_map: dict[str, str] = {}
            for fk in inspector.get_foreign_keys(name):
                for local, remote in zip(
                    fk.get("constrained_columns", []), fk.get("referred_columns", [])
                ):
                    fk_map[local] = f"{fk.get('referred_table')}.{remote}"

            columns: list[ColumnInfo] = []
            for col in inspector.get_columns(name):
                col_name = col["name"]
                columns.append(
                    ColumnInfo(
                        name=col_name,
                        type=self._type_str(col.get("type")),
                        nullable=bool(col.get("nullable", True)),
                        primary_key=col_name in pk_cols,
                        comment=desc_map.get(col_name, ""),
                        foreign_key=fk_map.get(col_name),
                    )
                )
            table = TableInfo(name=name, description=description, columns=columns)
            table.row_count = self._row_count(name)
            table.sample_values = self._sample_values(name, columns)
            try:
                table.indexes = [
                    {
                        "name": idx.get("name"),
                        "columns": list(idx.get("column_names") or []),
                        "unique": bool(idx.get("unique")),
                    }
                    for idx in inspector.get_indexes(name)
                ]
            except Exception:  # pragma: no cover
                table.indexes = []
            tables[name] = table
        self.tables = tables
        logger.info("schema catalog refreshed: %d tables (%s)", len(tables), self.dialect)

    def _type_str(self, col_type: Any) -> str:
        try:
            return str(col_type).split("(")[0].upper()
        except Exception:  # pragma: no cover
            return "TEXT"

    def _row_count(self, table: str) -> int | None:
        quoted = self.engine.dialect.identifier_preparer.quote(table)
        try:
            with self.engine.connect() as conn:
                row = conn.execute(
                    text(f"SELECT COUNT(*) FROM (SELECT 1 FROM {quoted} LIMIT 1000000) t")
                ).scalar()
            return int(row or 0)
        except Exception as exc:  # pragma: no cover
            logger.debug("count %s failed: %s", table, exc)
            return None

    def _sample_values(self, table: str, columns: list[ColumnInfo]) -> dict[str, list[str]]:
        targets = [c.name for c in columns if c.name.lower() in _SAMPLE_COLUMNS]
        out: dict[str, list[str]] = {}
        if not targets:
            return out
        preparer = self.engine.dialect.identifier_preparer
        for col in targets[:4]:
            sql = (
                f"SELECT DISTINCT {preparer.quote(col)} FROM {preparer.quote(table)} "
                f"WHERE {preparer.quote(col)} IS NOT NULL LIMIT 8"
            )
            try:
                with self.engine.connect() as conn:
                    values = [str(r[0])[:40] for r in conn.execute(text(sql))]
                if values:
                    out[col] = values
            except Exception:  # pragma: no cover
                continue
        return out

    # ---------------------------------------------------------------- lookup
    @property
    def table_names(self) -> list[str]:
        return list(self.tables.keys())

    def get(self, name: str) -> TableInfo | None:
        return self.tables.get(name)

    def keyword_tables(self, question: str) -> list[str]:
        q = question.lower()
        found: list[str] = []
        for keywords, table in _KEYWORD_TABLE_MAP:
            if table not in self.tables:
                continue
            if any(k.lower() in q for k in keywords):
                found.append(table)
        # 命中 order_items 时通常也需要 orders/products
        if "order_items" in found:
            for extra in ("orders", "products"):
                if extra in self.tables and extra not in found:
                    found.append(extra)
        # 按大区看销售时，customers 是连接订单与大区的桥表
        if "regions" in found and ("orders" in found or "order_items" in found):
            if "customers" in self.tables and "customers" not in found:
                found.append("customers")
        return found

    def all_table_docs(self) -> dict[str, str]:
        return {name: t.table_doc() for name, t in self.tables.items()}

    def render(self, tables: list[str] | None = None, *, include_metrics: bool = True) -> str:
        names = tables if tables else self.table_names
        blocks = [self.tables[n].to_prompt() for n in names if n in self.tables]
        schema_text = "\n\n".join(blocks)
        if include_metrics:
            schema_text = f"{schema_text}\n\n{METRIC_DEFINITIONS}"
        return schema_text

    def render_full_ddl(self, tables: list[str] | None = None) -> str:
        """调试用：输出近似 DDL。"""
        names = tables if tables else self.table_names
        chunks = []
        for name in names:
            t = self.tables.get(name)
            if not t:
                continue
            cols = []
            for c in t.columns:
                piece = f"  {c.name} {c.type}"
                if c.primary_key:
                    piece += " PRIMARY KEY"
                if c.comment:
                    piece += f"  -- {c.comment}"
                cols.append(piece)
            chunks.append(f"CREATE TABLE {name} (\n" + ",\n".join(cols) + "\n);")
        return "\n\n".join(chunks)

    def column_names(self, table: str) -> set[str]:
        info = self.tables.get(table)
        return {c.name for c in info.columns} if info else set()

    def find_table_by_name(self, raw: str) -> str | None:
        raw = raw.strip().strip("`\"[]")
        if raw in self.tables:
            return raw
        matches = [t for t in self.tables if raw.lower() in t.lower()]
        return matches[0] if matches else None


def extract_table_names(sql: str) -> set[str]:
    """从 SQL 中粗略提取表名，用于失效判断与优化建议。"""
    pattern = re.compile(r"\b(?:FROM|JOIN)\s+[`\"\[]?([A-Za-z_][\w]*)", re.IGNORECASE)
    return {m.group(1) for m in pattern.finditer(sql)}
