"""表结构向量索引：根据自然语言问题召回相关表。"""
from __future__ import annotations

from dataclasses import dataclass

from app.core.logging import get_logger
from app.db.schema import SchemaCatalog
from app.vector.store import VectorIndexer, VectorStore

logger = get_logger(__name__)

SCHEMA_COLLECTION = "schema_tables"


@dataclass
class TableMatch:
    table: str
    score: float
    description: str = ""


class SchemaIndex:
    def __init__(self, catalog: SchemaCatalog, store: VectorStore, indexer: VectorIndexer):
        self.catalog = catalog
        self.store = store
        self.indexer = indexer

    def build(self) -> int:
        docs = self.catalog.all_table_docs()
        if not docs:
            return 0
        ids = [f"schema::{name}" for name in docs]
        documents = list(docs.values())
        metadatas = [
            {
                "table": name,
                "doc_type": "schema",
                "description": self.catalog.tables[name].description,
                "row_count": int(self.catalog.tables[name].row_count or 0),
            }
            for name in docs
        ]
        self.indexer.upsert(SCHEMA_COLLECTION, ids, documents, metadatas)
        # 清掉已删除表的残留向量
        existing = self.store.get(SCHEMA_COLLECTION)
        stale = [m.id for m in existing if m.id not in set(ids)]
        if stale:
            self.store.delete(SCHEMA_COLLECTION, ids=stale)
        logger.info("schema index built: %d tables", len(ids))
        return len(ids)

    def search(self, question: str, top_k: int = 5) -> list[TableMatch]:
        matches = self.indexer.search(SCHEMA_COLLECTION, question, top_k=top_k)
        out = []
        for m in matches:
            name = str(m.metadata.get("table") or m.id.replace("schema::", ""))
            if name in self.catalog.tables:
                out.append(
                    TableMatch(table=name, score=m.score,
                               description=str(m.metadata.get("description", "")))
                )
        return out

    def resolve(self, question: str, top_k: int = 5) -> list[str]:
        """关键词命中 ∪ 向量召回，保证至少覆盖主表。"""
        picked: list[str] = []

        def add(name: str) -> None:
            if name in self.catalog.tables and name not in picked:
                picked.append(name)

        for name in self.catalog.keyword_tables(question):
            add(name)
        for match in self.search(question, top_k=top_k):
            if match.score >= 0.05:
                add(match.table)

        if not picked:
            # 小 schema 直接全量注入；大 schema 取向量 TopK
            if len(self.catalog.tables) <= 8:
                picked = self.catalog.table_names
            else:
                picked = [m.table for m in self.search(question, top_k=top_k)]
        return picked[: max(top_k, 5)]
