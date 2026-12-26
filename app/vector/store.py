"""SQLite 向量检索和可选的 Chroma 持久索引。"""
from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass, field
from functools import lru_cache
from heapq import nlargest
from operator import mul
from pathlib import Path
from typing import Any, Protocol

from sqlalchemy import text
from sqlalchemy.engine import Engine

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.vector.embeddings import Embedder, get_embedder

logger = get_logger(__name__)


@dataclass
class VectorMatch:
    id: str
    document: str
    metadata: dict[str, Any] = field(default_factory=dict)
    score: float = 0.0


class VectorStore(Protocol):
    backend: str

    def add(
        self,
        collection: str,
        ids: list[str],
        documents: list[str],
        metadatas: list[dict[str, Any]] | None = None,
        embeddings: list[list[float]] | None = None,
    ) -> None: ...

    def query(
        self,
        collection: str,
        query_text: str | None = None,
        query_embedding: list[float] | None = None,
        n_results: int = 5,
        where: dict[str, Any] | None = None,
    ) -> list[VectorMatch]: ...

    def get(self, collection: str, ids: list[str] | None = None) -> list[VectorMatch]: ...

    def delete(self, collection: str, ids: list[str] | None = None,
               where: dict[str, Any] | None = None) -> None: ...

    def count(self, collection: str) -> int: ...

    def reset(self, collection: str | None = None) -> None: ...

    def health(self) -> tuple[bool, str]: ...


def _sanitize_metadata(meta: dict[str, Any] | None) -> dict[str, Any]:
    if not meta:
        return {}
    out: dict[str, Any] = {}
    for key, value in meta.items():
        if value is None:
            continue
        if isinstance(value, (str, int, float, bool)):
            # Chroma 单值长度有限，过长文本截断
            out[str(key)] = value[:2000] if isinstance(value, str) else value
        else:
            out[str(key)] = json.dumps(value, ensure_ascii=False)[:2000]
    return out


def _build_where(where: dict[str, Any] | None) -> dict[str, Any] | None:
    if not where:
        return None
    clauses = [{k: v} for k, v in where.items() if v is not None]
    if not clauses:
        return None
    return clauses[0] if len(clauses) == 1 else {"$and": clauses}


class ChromaVectorStore:
    backend = "chroma"

    def __init__(self, path: Path):
        import chromadb

        path.mkdir(parents=True, exist_ok=True)
        self.client = chromadb.PersistentClient(path=str(path))
        self._collections: dict[str, Any] = {}

    def _collection(self, name: str):
        if name not in self._collections:
            self._collections[name] = self.client.get_or_create_collection(
                name=name, metadata={"hnsw:space": "l2"}, embedding_function=None
            )
        return self._collections[name]

    def add(self, collection, ids, documents, metadatas=None, embeddings=None) -> None:
        if not ids:
            return
        if embeddings is None:
            raise ValueError("ChromaVectorStore 需要显式传入 embeddings")
        metadatas = [_sanitize_metadata(m) for m in (metadatas or [{}] * len(ids))]
        col = self._collection(collection)
        batch = 256
        for start in range(0, len(ids), batch):
            end = start + batch
            kwargs: dict[str, Any] = {
                "ids": ids[start:end],
                "documents": documents[start:end],
                "metadatas": metadatas[start:end],
            }
            kwargs["embeddings"] = embeddings[start:end]
            col.upsert(**kwargs)

    def query(self, collection, query_text=None, query_embedding=None, n_results=5,
              where=None) -> list[VectorMatch]:
        if query_embedding is None:
            raise ValueError("ChromaVectorStore 需要显式传入 query_embedding")
        col = self._collection(collection)
        if col.count() == 0:
            return []
        result = col.query(
            query_embeddings=[query_embedding],
            n_results=min(max(1, n_results), col.count()),
            where=_build_where(where),
            include=["documents", "metadatas", "distances"],
        )
        out: list[VectorMatch] = []
        ids = (result.get("ids") or [[]])[0]
        docs = (result.get("documents") or [[]])[0]
        metas = (result.get("metadatas") or [[]])[0]
        dists = (result.get("distances") or [[]])[0]
        for i, item_id in enumerate(ids):
            distance = float(dists[i]) if i < len(dists) else 1.0
            # 向量均已归一化，Chroma 默认 L2 距离为平方欧氏距离
            score = max(0.0, min(1.0, 1.0 - distance / 2.0))
            out.append(
                VectorMatch(
                    id=str(item_id),
                    document=str(docs[i]) if i < len(docs) else "",
                    metadata=dict(metas[i]) if i < len(metas) and metas[i] else {},
                    score=score,
                )
            )
        return out

    def get(self, collection, ids=None) -> list[VectorMatch]:
        col = self._collection(collection)
        if col.count() == 0:
            return []
        kwargs: dict[str, Any] = {"include": ["documents", "metadatas"]}
        if ids:
            kwargs["ids"] = ids
        result = col.get(**kwargs)
        out = []
        for i, item_id in enumerate(result.get("ids") or []):
            docs = result.get("documents") or []
            metas = result.get("metadatas") or []
            out.append(
                VectorMatch(
                    id=str(item_id),
                    document=str(docs[i]) if i < len(docs) else "",
                    metadata=dict(metas[i]) if i < len(metas) and metas[i] else {},
                )
            )
        return out

    def delete(self, collection, ids=None, where=None) -> None:
        col = self._collection(collection)
        filter_ = _build_where(where)
        if ids:
            col.delete(ids=ids)
        elif filter_:
            col.delete(where=filter_)

    def count(self, collection) -> int:
        try:
            return int(self._collection(collection).count())
        except Exception:  # pragma: no cover
            return 0

    def reset(self, collection=None) -> None:
        names = [collection] if collection else list(self.client.list_collections())
        names = [n if isinstance(n, str) else getattr(n, "name", str(n)) for n in names]
        for name in names:
            try:
                self.client.delete_collection(name)
            except Exception:
                pass
        self._collections = {}

    def health(self) -> tuple[bool, str]:
        try:
            self.client.heartbeat()
            return True, "ok"
        except Exception as exc:  # pragma: no cover
            return False, str(exc)


class SQLiteVectorStore:
    """使用游标逐批读向量，适合小规模本地知识库。"""

    backend = "sqlite"

    def __init__(self, engine: Engine):
        self.engine = engine

    # ---- helpers
    def _rows(self, collection: str, where: dict[str, Any] | None = None,
              *, with_embedding: bool = False):
        columns = "id, document, metadata_json"
        if with_embedding:
            columns += ", embedding"
        with self.engine.connect() as conn:
            result = conn.execute(
                text(f"SELECT {columns} FROM vectors WHERE collection = :c"),
                {"c": collection},
            ).mappings().yield_per(64)
            for row in result:
                meta = json.loads(row["metadata_json"] or "{}")
                if where and any(meta.get(k) != v for k, v in where.items() if v is not None):
                    continue
                yield row, meta

    def add(self, collection, ids, documents, metadatas=None, embeddings=None) -> None:
        if not ids:
            return
        metadatas = metadatas or [{}] * len(ids)
        now = time.time()
        with self.engine.begin() as conn:
            for start in range(0, len(ids), 200):
                batch_ids = ids[start : start + 200]
                placeholders = ",".join(f":id{i}" for i in range(len(batch_ids)))
                conn.execute(
                    text(
                        f"DELETE FROM vectors WHERE collection = :c AND id IN ({placeholders})"
                    ),
                    {"c": collection, **{f"id{i}": v for i, v in enumerate(batch_ids)}},
                )
            for i, item_id in enumerate(ids):
                emb = embeddings[i] if embeddings is not None else None
                conn.execute(
                    text(
                        "INSERT INTO vectors (collection, id, document, metadata_json, "
                        "embedding, created_at) VALUES (:c, :id, :doc, :meta, :emb, :ts)"
                    ),
                    {
                        "c": collection,
                        "id": item_id,
                        "doc": documents[i] if i < len(documents) else "",
                        "meta": json.dumps(metadatas[i] if i < len(metadatas) else {},
                                           ensure_ascii=False),
                        "emb": json.dumps(emb or []),
                        "ts": now,
                    },
                )

    def query(self, collection, query_text=None, query_embedding=None, n_results=5,
              where=None) -> list[VectorMatch]:
        if query_embedding is None:
            raise ValueError("SQLiteVectorStore 需要显式传入 query_embedding")
        q_norm = math.hypot(*query_embedding) or 1.0

        def scored():
            for row, meta in self._rows(collection, where, with_embedding=True):
                try:
                    vector = json.loads(row["embedding"])
                    if not isinstance(vector, list) or len(vector) != len(query_embedding):
                        continue
                    denom = (math.hypot(*vector) or 1.0) * q_norm
                    score = sum(map(mul, vector, query_embedding)) / denom
                except (TypeError, ValueError, OverflowError):
                    continue
                if not math.isfinite(score):
                    continue
                yield VectorMatch(
                    id=str(row["id"]),
                    document=row["document"] or "",
                    metadata=meta,
                    score=max(0.0, min(1.0, score)),
                )

        return nlargest(max(1, n_results), scored(), key=lambda match: match.score)

    def get(self, collection, ids=None) -> list[VectorMatch]:
        rows = self._rows(collection)
        wanted = set(ids) if ids else None
        return [
            VectorMatch(id=str(r["id"]), document=r["document"] or "",
                        metadata=meta)
            for r, meta in rows
            if wanted is None or str(r["id"]) in wanted
        ]

    def delete(self, collection, ids=None, where=None) -> None:
        if ids:
            with self.engine.begin() as conn:
                for start in range(0, len(ids), 200):
                    batch = ids[start : start + 200]
                    placeholders = ",".join(f":id{i}" for i in range(len(batch)))
                    conn.execute(
                        text(
                            f"DELETE FROM vectors WHERE collection = :c AND id IN ({placeholders})"
                        ),
                        {"c": collection, **{f"id{i}": v for i, v in enumerate(batch)}},
                    )
            return
        if where:
            ids = [row["id"] for row, _ in self._rows(collection, where)]
            if ids:
                self.delete(collection, ids=ids)

    def count(self, collection) -> int:
        with self.engine.connect() as conn:
            return int(
                conn.execute(
                    text("SELECT COUNT(*) FROM vectors WHERE collection = :c"),
                    {"c": collection},
                ).scalar()
                or 0
            )

    def reset(self, collection=None) -> None:
        with self.engine.begin() as conn:
            if collection:
                conn.execute(
                    text("DELETE FROM vectors WHERE collection = :c"), {"c": collection}
                )
            else:
                conn.execute(text("DELETE FROM vectors"))

    def health(self) -> tuple[bool, str]:
        try:
            self.count("__health__")
            return True, "ok"
        except Exception as exc:  # pragma: no cover
            return False, str(exc)


@lru_cache(maxsize=4)
def _build_store(backend: str, chroma_dir: Path, app_engine: Engine) -> VectorStore:
    existing_chroma = (chroma_dir / "chroma.sqlite3").is_file()
    if backend == "chroma" or (backend == "auto" and existing_chroma):
        try:
            logger.info("initializing Chroma at %s", chroma_dir)
            return ChromaVectorStore(chroma_dir)
        except ImportError as exc:
            if backend == "chroma":
                raise RuntimeError("请安装 requirements-chroma.txt 后再使用 Chroma") from exc
            logger.warning("已有 Chroma 索引；当前未安装可选依赖，使用 SQLite")
        except Exception as exc:
            if backend == "chroma":
                raise
            logger.warning("Chroma 不可用，降级为 SQLite 向量存储: %s", exc)
    return SQLiteVectorStore(app_engine)


def get_vector_store(settings: Settings | None = None) -> VectorStore:
    from app.db.engine import get_app_engine

    settings = settings or get_settings()
    return _build_store(settings.vector_backend, settings.chroma_dir, get_app_engine(settings))


def reset_vector_store() -> None:
    _build_store.cache_clear()


class VectorIndexer:
    """把文档批量写入向量库的小工具，统一负责 embedding。"""

    def __init__(self, store: VectorStore, embedder: Embedder):
        self.store = store
        self.embedder = embedder

    def upsert(self, collection: str, ids: list[str], documents: list[str],
               metadatas: list[dict[str, Any]] | None = None) -> None:
        embeddings = self.embedder.embed_documents(documents)
        self.store.add(collection, ids, documents, metadatas, embeddings)

    def search(self, collection: str, query: str, top_k: int = 5,
               where: dict[str, Any] | None = None) -> list[VectorMatch]:
        emb = self.embedder.embed_query(query)
        return self.store.query(collection, query_embedding=emb, n_results=top_k,
                                where=where)
