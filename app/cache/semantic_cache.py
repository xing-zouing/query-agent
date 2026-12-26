"""语义查询缓存。

- 向量库保存问题语义向量，按业务类别过滤召回；
- 状态库保存 SQL 与完整结果快照，类别目录下同时落盘 JSON，便于审计；
- 通过 TTL + 数据版本双重校验保证“命中但不过期”；
- 命中时累计节省的 token，用于量化缓存收益。
"""
from __future__ import annotations

import json
import re
import time
import unicodedata
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Engine

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.db.schema import extract_table_names
from app.vector.embeddings import Embedder
from app.vector.store import VectorIndexer, VectorStore

logger = get_logger(__name__)

CACHE_COLLECTION = "query_cache"
_VOLATILE_RE = re.compile(
    r"\b(?:now|curdate|rand|random|uuid|newid)\s*\("
    r"|\b(?:current_timestamp|current_date|current_time)\b",
    re.I,
)
_VOLATILE_LITERAL_RE = re.compile(
    r"\b(?:date|time|datetime|julianday|unixepoch|strftime)\s*\([^)]*['\"]now['\"]", re.I
)
_RELATIVE_TIME_RE = re.compile(
    r"今年|本年|去年|上年|本月|这个月|上月|上个月|本季度|上季度|"
    r"今天|今日|昨天|昨日|本周|上周|当前|截至目前|最近|(?:过去|近)\s*[\d一二三四五六七八九十半]"
)
_PUNCT_RE = re.compile(r"[\s\W_]+", re.UNICODE)
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
_COMPARISON_RE = re.compile(r"<=|>=|!=|[<>%=]")


_METRIC_GROUPS: dict[str, tuple[str, ...]] = {
    "revenue": ("销售额", "营收", "收入", "gmv", "成交额"),
    "profit": ("利润", "毛利"),
    "order_count": ("订单数", "订单量", "订单数量", "几笔订单", "订单总数"),
    "customer_count": ("客户数", "客户数量", "客户总数"),
    "aov": ("客单价", "平均订单金额", "平均客单价"),
    "quantity": ("销量", "销售数量"),
    "payment": ("回款", "收款", "回款金额"),
}
_DIMENSION_GROUPS: dict[str, tuple[str, ...]] = {
    "region": ("大区", "区域", "地区"),
    "category": ("品类", "类别", "分类"),
    "product": ("产品", "商品"),
    "customer": ("客户", "用户", "会员"),
    "employee": ("员工", "部门", "销售员", "销售代表"),
    "channel": ("渠道",),
    "industry": ("行业",),
    "level": ("客户等级", "等级"),
    "month": ("按月", "每月", "月度", "各月"),
    "year": ("按年", "年度", "各年"),
    "status": ("订单状态", "按状态"),
    "payment_method": ("支付方式", "回款方式"),
}
_TIME_TOKENS: dict[str, str] = {
    "今年": "this_year", "本年": "this_year",
    "去年": "last_year", "上年": "last_year",
    "本月": "this_month", "这个月": "this_month",
    "上月": "last_month", "上个月": "last_month",
    "本季度": "this_quarter", "上季度": "last_quarter",
    "最近12个月": "last_12m", "近12个月": "last_12m", "最近一年": "last_12m",
    "近一年": "last_12m", "过去一年": "last_12m", "最近半年": "last_6m",
}
_YEAR_RE = re.compile(r"(20\d{2})\s*年?")
_TOP_RE = re.compile(r"(?:top|前)\s*(\d{1,3}|[一二三四五六七八九十]+)", re.I)
_CN_NUM = {"一": "1", "二": "2", "三": "3", "四": "4", "五": "5",
           "六": "6", "七": "7", "八": "8", "九": "9", "十": "10"}


_FILTER_SIGNATURE_KEYS = (
    "region", "category", "industry", "channel", "customer_level",
    "employee_name", "product", "customer", "department",
)


def question_signature(
    question: str, filter_values: dict[str, list[str]] | None = None
) -> dict[str, frozenset[str]]:
    """抽取问题的指标/维度/时间/过滤条件，用于缓存命中的正确性校验。

    仅靠向量相似度容易把“大区销售额”和“品类销售额”混为一谈；
    签名不兼容时即使相似度很高也不允许复用。
    """
    q = re.sub(r"\s+", "", unicodedata.normalize("NFKC", question or "").lower())
    metrics: set[str] = set()
    dimensions: set[str] = set()
    times: set[str] = set()
    flags: set[str] = set()
    filters: set[str] = set()

    for canonical, keywords in _METRIC_GROUPS.items():
        if any(k in q for k in keywords):
            metrics.add(canonical)
    for canonical, keywords in _DIMENSION_GROUPS.items():
        if any(k in q for k in keywords):
            dimensions.add(canonical)
    if "趋势" in q:
        dimensions.add("month")
    if "按年" in q or "年度" in q:
        dimensions.add("year")

    for year in _YEAR_RE.findall(q):
        times.add(year)
    for token, canonical in _TIME_TOKENS.items():
        if token in q:
            times.add(canonical)
    if "最近" in q and not times:
        times.add("recent")

    if any(k in q for k in ("明细", "每一笔", "逐笔", "列出订单")):
        flags.add("detail")
    if any(k in q for k in ("一个订单", "一笔订单", "单笔订单", "哪笔订单",
                            "每笔订单", "订单金额", "单个订单")):
        flags.add("order_level")
    if any(k in q for k in ("最小", "最低", "最少", "最便宜")):
        flags.add("extreme:min")
    if any(k in q for k in ("最大", "最高", "最多", "最贵")):
        flags.add("extreme:max")
    if any(k in q for k in ("同比", "环比", "增长率", "增幅")):
        flags.add("yoy")
    top_match = _TOP_RE.search(q)
    if top_match:
        raw = top_match.group(1)
        flags.add(f"top:{_CN_NUM.get(raw, raw)}")
    for marker, flag in (
        ("a级", "level_a"), ("b级", "level_b"), ("c级", "level_c"),
        ("线上", "online"), ("线下", "offline"),
        ("已取消", "cancelled"), ("待付款", "pending"), ("已退款", "refunded"),
        ("已完成", "completed"), ("全部订单", "all_status"), ("所有订单", "all_status"),
        ("不含退款", "exclude_refund"), ("排除退款", "exclude_refund"),
        ("升序", "asc"), ("降序", "desc"),
    ):
        if marker in q:
            flags.add(flag)
    for meaning, markers in (
        ("lt", ("低于", "小于", "不足")), ("le", ("不高于", "不超过", "至多")),
        ("gt", ("高于", "大于", "超过")), ("ge", ("不低于", "不少于", "至少")),
        ("exclude", ("排除", "不含", "不包括", "除外")),
    ):
        if any(marker in q for marker in markers):
            flags.add(meaning)
    flags.update(f"number:{i}:{number}" for i, number in enumerate(_NUMBER_RE.findall(q)))
    flags.update(f"comparison:{i}:{op}" for i, op in enumerate(_COMPARISON_RE.findall(q)))

    # 具体过滤值必须一致，避免“华东大区销售额”复用“华南大区销售额”的结果
    if filter_values:
        for key in _FILTER_SIGNATURE_KEYS:
            values = filter_values.get(key) or []
            if not values:
                continue
            if key == "customer_level":
                for value in values:
                    if f"{str(value).lower()}级" in q or f"{str(value).lower()}类" in q:
                        filters.add(f"{key}:{value}")
                continue
            for value in sorted((str(v) for v in values), key=len, reverse=True):
                if value and value.lower() in q:
                    filters.add(f"{key}:{value}")
    return {
        "metric": frozenset(metrics),
        "dimension": frozenset(dimensions),
        "time": frozenset(times),
        "flags": frozenset(flags),
        "filters": frozenset(filters),
    }


def signatures_compatible(
    left: str,
    right: str,
    filter_values: dict[str, list[str]] | None = None,
) -> bool:
    a = question_signature(left, filter_values)
    b = question_signature(right, filter_values)
    return all(
        a[key] == b[key]
        for key in ("metric", "dimension", "time", "flags", "filters")
    )


def normalize_question(question: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", question or "").split())


def _safe_category(category: str) -> str:
    value = re.sub(r"[^\w一-鿿-]", "_", category or "general")[:40]
    return value or "general"


@dataclass
class CacheEntry:
    id: str
    category: str
    question: str
    sql: str
    columns: list[str]
    rows: list[list[Any]]
    row_count: int
    truncated: bool
    created_at: float
    ttl_seconds: int
    data_version: str
    source: str = ""
    hit_count: int = 0
    tokens_saved: int = 0
    cost_tokens: int = 0
    last_hit_at: float | None = None
    summary: str = ""
    tables: list[str] = field(default_factory=list)
    table_versions: dict[str, int] = field(default_factory=dict)


@dataclass
class CacheHit:
    entry: CacheEntry
    similarity: float
    saved_tokens: int

    def info(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "hit": True,
            "cache_id": self.entry.id,
            "similarity": round(self.similarity, 4),
            "saved_tokens": self.saved_tokens,
            "created_at": self.entry.created_at,
            "category": self.entry.category,
            "hit_count": self.entry.hit_count,
        }


class SemanticCache:
    def __init__(
        self,
        store: VectorStore,
        embedder: Embedder,
        app_engine: Engine,
        settings: Settings | None = None,
        filter_values: dict[str, list[str]] | None = None,
        version_manager=None,
    ):
        self.vector_store = store
        self.embedder = embedder
        self.indexer = VectorIndexer(store, embedder)
        self.engine = app_engine
        self.settings = settings or get_settings()
        self.filter_values = filter_values or {}
        self.version_manager = version_manager
        self.cache_dir = Path(self.settings.cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------ version
    def current_data_version(self) -> str:
        with self.engine.connect() as conn:
            row = conn.execute(
                text("SELECT value FROM cache_meta WHERE `key` = 'data_version'")
            ).first()
        return str(row[0]) if row else "1"

    def bump_data_version(self, reason: str = "manual") -> str:
        now = time.time()
        with self.engine.begin() as conn:
            row = conn.execute(
                text("SELECT value FROM cache_meta WHERE `key` = 'data_version'")
            ).first()
            try:
                version = int(str(row[0])) + 1 if row else 2
            except ValueError:
                version = int(now)
            conn.execute(
                text(
                    "UPDATE cache_meta SET value = :v, updated_at = :ts WHERE `key` = 'data_version'"
                ),
                {"v": str(version), "ts": now},
            )
            exists = conn.execute(
                text("SELECT 1 FROM cache_meta WHERE `key` = 'last_invalidate_reason'")
            ).first()
            if exists:
                conn.execute(
                    text(
                        "UPDATE cache_meta SET value = :r, updated_at = :ts "
                        "WHERE `key` = 'last_invalidate_reason'"
                    ),
                    {"r": reason[:200], "ts": now},
                )
            else:
                conn.execute(
                    text(
                        "INSERT INTO cache_meta (`key`, value, updated_at) "
                        "VALUES ('last_invalidate_reason', :r, :ts)"
                    ),
                    {"r": reason[:200], "ts": now},
                )
        logger.info("cache data_version bumped to %s (%s)", version, reason)
        return str(version)

    # ------------------------------------------------------------ lookup
    def lookup(
        self, question: str, category: str = "general", *,
        expected_sql: str | None = None, token_source: str | None = None,
    ) -> CacheHit | None:
        if not self.settings.cache_enabled or _RELATIVE_TIME_RE.search(question):
            return None
        version = self.current_data_version()
        normalized = normalize_question(question)
        if not normalized:
            return None

        legacy = _PUNCT_RE.sub("", question.lower())
        entry = self._find_exact(normalized, legacy, category)
        if entry and normalize_question(entry.question) == normalized:
            if self._is_fresh(entry, version) and self._versions_fresh(entry):
                if expected_sql is None or entry.sql == expected_sql:
                    return self._record_hit(entry, similarity=1.0, token_source=token_source)
            else:
                self._delete_entry(entry.id, entry.category)

        if self.vector_store.count(CACHE_COLLECTION) == 0:
            return None
        threshold = self.settings.cache_similarity_threshold
        if getattr(self.embedder, "name", "").startswith("hash"):
            threshold = self.settings.cache_similarity_threshold_hash
        where = {"category": category} if category and category != "general" else None
        matches = self.indexer.search(
            CACHE_COLLECTION, question, top_k=5, where=where
        )
        for match in matches:
            if match.score < threshold:
                continue
            candidate = self._load_entry(str(match.metadata.get("cache_id") or match.id))
            if not candidate:
                self.vector_store.delete(CACHE_COLLECTION, ids=[match.id])
                continue
            if _RELATIVE_TIME_RE.search(candidate.question):
                continue
            if expected_sql is not None and candidate.sql != expected_sql:
                continue
            # 关键：指标/维度/时间/过滤条件必须一致，避免“销售额”复用成“利润”
            if not signatures_compatible(
                question, candidate.question, self.filter_values
            ):
                logger.debug(
                    "cache candidate rejected by signature: %s vs %s",
                    question, candidate.question,
                )
                continue
            if self._is_fresh(candidate, version) and self._versions_fresh(candidate):
                return self._record_hit(candidate, similarity=match.score, token_source=token_source)
            self._delete_entry(candidate.id, candidate.category)
        return None

    def _find_exact(self, normalized: str, legacy: str, category: str) -> CacheEntry | None:
        with self.engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT * FROM query_cache WHERE normalized_question IN (:q, :legacy) "
                    "AND (:category = 'general' OR category = :category) "
                    "ORDER BY created_at DESC LIMIT 1"
                ),
                {"q": normalized, "legacy": legacy, "category": category},
            ).mappings().first()
        return self._row_to_entry(row) if row else None

    def _load_entry(self, cache_id: str) -> CacheEntry | None:
        with self.engine.connect() as conn:
            row = conn.execute(
                text("SELECT * FROM query_cache WHERE id = :id"), {"id": cache_id}
            ).mappings().first()
        return self._row_to_entry(row) if row else None

    def _row_to_entry(self, row: Any) -> CacheEntry | None:
        try:
            payload = json.loads(row["result_json"] or "{}")
        except Exception:
            return None
        return CacheEntry(
            id=str(row["id"]),
            category=str(row["category"]),
            question=str(row["question"]),
            sql=str(row["sql"]),
            columns=list(payload.get("columns") or json.loads(row["columns_json"] or "[]")),
            rows=list(payload.get("rows") or []),
            row_count=int(payload.get("row_count", row["row_count"] or 0)),
            truncated=bool(payload.get("truncated", False)),
            created_at=float(row["created_at"]),
            ttl_seconds=int(row["ttl_seconds"]),
            data_version=str(row["data_version"]),
            source=str(row["source"] or ""),
            hit_count=int(row["hit_count"] or 0),
            tokens_saved=int(row["tokens_saved"] or 0),
            cost_tokens=int(row["cost_tokens"] or 0),
            last_hit_at=row["last_hit_at"],
            summary=str(payload.get("summary") or ""),
            tables=list(payload.get("tables") or []),
            table_versions={
                str(k): int(v)
                for k, v in (payload.get("table_versions") or {}).items()
            },
        )

    def _is_fresh(self, entry: CacheEntry, version: str) -> bool:
        if entry.data_version != version:
            return False
        if entry.ttl_seconds <= 0:
            return False
        return (time.time() - entry.created_at) <= entry.ttl_seconds

    def _versions_fresh(self, entry: CacheEntry) -> bool:
        if not entry.table_versions or self.version_manager is None:
            return True
        try:
            current = self.version_manager.snapshot(entry.tables)
        except Exception:
            return False
        return current == entry.table_versions

    def _record_hit(
        self, entry: CacheEntry, similarity: float, token_source: str | None = None,
    ) -> CacheHit:
        saved = entry.cost_tokens if token_source in (None, entry.source) else 0
        now = time.time()
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE query_cache SET hit_count = hit_count + 1, "
                    "tokens_saved = tokens_saved + :saved, last_hit_at = :ts WHERE id = :id"
                ),
                {"saved": saved, "ts": now, "id": entry.id},
            )
        entry.hit_count += 1
        entry.tokens_saved += saved
        entry.last_hit_at = now
        logger.info("cache hit id=%s sim=%.3f saved=%d", entry.id, similarity, saved)
        return CacheHit(entry=entry, similarity=similarity, saved_tokens=saved)

    # ------------------------------------------------------------ store
    def is_cacheable_sql(self, sql: str) -> bool:
        if _VOLATILE_RE.search(sql) or _VOLATILE_LITERAL_RE.search(sql):
            return False
        return True

    def store(
        self,
        question: str,
        category: str,
        sql: str,
        columns: list[str],
        rows: list[list[Any]],
        row_count: int,
        truncated: bool,
        cost_tokens: int = 0,
        source: str = "chat",
        summary: str = "",
        tables: list[str] | None = None,
        table_versions: dict[str, int] | None = None,
        data_version: str | None = None,
    ) -> str | None:
        if not self.settings.cache_enabled or _RELATIVE_TIME_RE.search(question):
            return None
        if not self.is_cacheable_sql(sql):
            return None
        category = category or "general"
        now = time.time()
        cache_id = f"q_{uuid.uuid4().hex[:16]}"
        stored_rows = rows[: self.settings.cache_max_rows]
        payload = {
            "columns": columns,
            "rows": stored_rows,
            "row_count": row_count,
            "truncated": truncated or len(rows) > len(stored_rows),
            "summary": summary,
            "tables": sorted(tables or []),
            "table_versions": dict(table_versions or {}),
        }
        cost_tokens = max(0, cost_tokens)
        version = self.current_data_version()
        if data_version is not None and data_version != version:
            return None
        ttl_seconds = self.settings.cache_ttl_seconds
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO query_cache (id, category, question, normalized_question, `sql`, "
                    "result_json, columns_json, row_count, created_at, ttl_seconds, data_version, "
                    "hit_count, tokens_saved, cost_tokens, source) VALUES (:id, :category, "
                    ":question, :norm, :sql, :result, :columns, :row_count, :created_at, :ttl, "
                    ":version, 0, 0, :cost, :source)"
                ),
                {
                    "id": cache_id,
                    "category": category,
                    "question": question,
                    "norm": normalize_question(question),
                    "sql": sql,
                    "result": json.dumps(payload, ensure_ascii=False, default=str),
                    "columns": json.dumps(columns, ensure_ascii=False),
                    "row_count": row_count,
                    "created_at": now,
                    "ttl": ttl_seconds,
                    "version": version,
                    "cost": cost_tokens,
                    "source": source,
                },
            )
        self.indexer.upsert(
            CACHE_COLLECTION,
            ids=[cache_id],
            documents=[question],
            metadatas=[
                {
                    "cache_id": cache_id,
                    "category": category,
                    "created_at": int(now),
                    "data_version": version,
                    "ttl_seconds": ttl_seconds,
                }
            ],
        )
        self._write_snapshot(cache_id, category, question, sql, payload, now,
                             cost_tokens, version)
        self._enforce_max_entries()
        logger.info("cache stored id=%s category=%s rows=%d", cache_id, category, row_count)
        return cache_id

    def _write_snapshot(self, cache_id: str, category: str, question: str, sql: str,
                        payload: dict, created_at: float, cost_tokens: int,
                        version: str) -> None:
        try:
            directory = self.cache_dir / _safe_category(category)
            directory.mkdir(parents=True, exist_ok=True)
            target = directory / f"{cache_id}.json"
            tmp = target.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(
                    {
                        "id": cache_id,
                        "category": category,
                        "question": question,
                        "sql": sql,
                        "created_at": created_at,
                        "ttl_seconds": self.settings.cache_ttl_seconds,
                        "data_version": version,
                        "cost_tokens": cost_tokens,
                        "result": payload,
                    },
                    ensure_ascii=False,
                    indent=2,
                    default=str,
                ),
                encoding="utf-8",
            )
            tmp.replace(target)
        except Exception as exc:  # pragma: no cover - 磁盘异常不阻塞查询
            logger.warning("缓存快照写盘失败: %s", exc)

    # ------------------------------------------------------------ delete
    def _delete_entry(self, cache_id: str, category: str | None = None) -> None:
        with self.engine.begin() as conn:
            conn.execute(text("DELETE FROM query_cache WHERE id = :id"), {"id": cache_id})
        try:
            self.vector_store.delete(CACHE_COLLECTION, ids=[cache_id])
        except Exception:  # pragma: no cover
            pass
        if category:
            path = self.cache_dir / _safe_category(category) / f"{cache_id}.json"
            try:
                path.unlink(missing_ok=True)
            except Exception:  # pragma: no cover
                pass
        else:
            for path in self.cache_dir.glob(f"*/{cache_id}.json"):
                try:
                    path.unlink(missing_ok=True)
                except Exception:  # pragma: no cover
                    pass

    def invalidate_tables(self, tables: list[str]) -> int:
        """写操作后删除依赖这些表的缓存条目。"""
        wanted = {t for t in tables if t}
        if not wanted:
            return 0
        with self.engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT id, category, `sql`, result_json FROM query_cache"
                )
            ).mappings().all()
        removed = 0
        for row in rows:
            try:
                payload = json.loads(row["result_json"] or "{}")
            except Exception:
                payload = {}
            entry_tables = set(payload.get("tables") or [])
            if not entry_tables:
                entry_tables = set(extract_table_names(str(row["sql"] or "")))
            if entry_tables & wanted:
                self._delete_entry(str(row["id"]), str(row["category"]))
                removed += 1
        if removed:
            logger.info("cache entries invalidated for tables=%s: %d", sorted(wanted), removed)
        return removed

    def invalidate_category(self, category: str) -> int:
        with self.engine.connect() as conn:
            ids = [
                str(r[0])
                for r in conn.execute(
                    text("SELECT id FROM query_cache WHERE category = :c"), {"c": category}
                )
            ]
        for cache_id in ids:
            self._delete_entry(cache_id, category)
        try:
            self.vector_store.delete(CACHE_COLLECTION, where={"category": category})
        except Exception:  # pragma: no cover
            pass
        return len(ids)

    def invalidate_all(self, reason: str = "manual") -> dict[str, Any]:
        version = self.bump_data_version(reason)
        removed = self.clear()
        return {"data_version": version, "removed": removed}

    def clear(self) -> int:
        with self.engine.connect() as conn:
            count = int(
                conn.execute(text("SELECT COUNT(*) FROM query_cache")).scalar() or 0
            )
        with self.engine.begin() as conn:
            conn.execute(text("DELETE FROM query_cache"))
        try:
            self.vector_store.reset(CACHE_COLLECTION)
        except Exception:  # pragma: no cover
            pass
        for path in self.cache_dir.glob("**/*.json"):
            try:
                path.unlink(missing_ok=True)
            except Exception:  # pragma: no cover
                pass
        return count

    def purge_stale(self) -> int:
        version = self.current_data_version()
        now = time.time()
        with self.engine.connect() as conn:
            rows = conn.execute(text("SELECT * FROM query_cache")).mappings().all()
        removed = 0
        for row in rows:
            expired = (now - float(row["created_at"])) > int(row["ttl_seconds"])
            if str(row["data_version"]) != version or expired:
                self._delete_entry(str(row["id"]), str(row["category"]))
                removed += 1
        # 清理孤立向量
        with self.engine.connect() as conn:
            valid_ids = {
                str(r[0]) for r in conn.execute(text("SELECT id FROM query_cache"))
            }
        orphans = [
            m.id for m in self.vector_store.get(CACHE_COLLECTION)
            if str(m.metadata.get("cache_id") or m.id) not in valid_ids
        ]
        if orphans:
            try:
                self.vector_store.delete(CACHE_COLLECTION, ids=orphans)
            except Exception:  # pragma: no cover
                pass
        return removed

    def _enforce_max_entries(self) -> None:
        with self.engine.connect() as conn:
            total = int(
                conn.execute(text("SELECT COUNT(*) FROM query_cache")).scalar() or 0
            )
        excess = total - self.settings.cache_max_entries
        if excess <= 0:
            return
        with self.engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT id, category FROM query_cache "
                    "ORDER BY COALESCE(last_hit_at, created_at) ASC LIMIT :n"
                ),
                {"n": excess},
            ).all()
        for cache_id, category in rows:
            self._delete_entry(str(cache_id), str(category))

    # ------------------------------------------------------------ stats
    def stats(self) -> dict[str, Any]:
        with self.engine.connect() as conn:
            summary = conn.execute(
                text(
                    "SELECT COUNT(*) AS entries, COALESCE(SUM(hit_count),0) AS hits, "
                    "COALESCE(SUM(tokens_saved),0) AS saved, COALESCE(SUM(cost_tokens),0) AS cost "
                    "FROM query_cache"
                )
            ).mappings().first()
            categories = conn.execute(
                text(
                    "SELECT category, COUNT(*) AS entries, COALESCE(SUM(hit_count),0) AS hits "
                    "FROM query_cache GROUP BY category ORDER BY entries DESC"
                )
            ).mappings().all()
        return {
            "backend": self.vector_store.backend,
            "enabled": self.settings.cache_enabled,
            "data_version": self.current_data_version(),
            "entries": int(summary["entries"]) if summary else 0,
            "hits": int(summary["hits"]) if summary else 0,
            "tokens_saved": int(summary["saved"]) if summary else 0,
            "cost_tokens": int(summary["cost"]) if summary else 0,
            "categories": [
                {
                    "category": r["category"],
                    "entries": int(r["entries"] or 0),
                    "hits": int(r["hits"] or 0),
                }
                for r in categories
            ],
            "table_versions": (
                self.version_manager.all_versions()
                if self.version_manager is not None
                else {}
            ),
            "vector_count": self.vector_store.count(CACHE_COLLECTION),
        }

    def recent(self, category: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        sql = (
            "SELECT id, category, question, `sql`, row_count, hit_count, tokens_saved, "
            "created_at, last_hit_at FROM query_cache"
        )
        params: dict[str, Any] = {"limit": max(1, min(limit, 100))}
        if category:
            sql += " WHERE category = :category"
            params["category"] = category
        sql += " ORDER BY COALESCE(last_hit_at, created_at) DESC LIMIT :limit"
        with self.engine.connect() as conn:
            rows = conn.execute(text(sql), params).mappings().all()
        return [
            {
                "id": r["id"],
                "category": r["category"],
                "question": r["question"],
                "sql": r["sql"],
                "row_count": r["row_count"],
                "hit_count": r["hit_count"],
                "tokens_saved": r["tokens_saved"],
                "created_at": r["created_at"],
                "last_hit_at": r["last_hit_at"],
            }
            for r in rows
        ]
