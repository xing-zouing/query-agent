"""企业知识库：文档摄入、检索、引用、频率统计与定期清洗。"""
from __future__ import annotations

import hashlib
import math
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Engine

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.llm.types import RetrievedContext
from app.rag.chunking import chunk_text, extract_title
from app.vector.embeddings import Embedder
from app.vector.store import VectorIndexer, VectorStore

logger = get_logger(__name__)

KB_COLLECTION = "knowledge_base"
SUPPORTED_SUFFIXES = {".md", ".markdown", ".txt"}

_CJK_RUN_RE = re.compile(r"[一-鿿]+")
_WORD_RE = re.compile(r"[a-z0-9_]+")
_STOP_CHARS = set(
    "的了是在有和与及吗呢吧啊我你他她它这那哪什么怎如何为对把被让给从到请帮想一下"
)


def _lexical_terms(text: str) -> tuple[set[str], set[str]]:
    """抽取英文/数字词与中文 bigram，过滤含虚词的 bigram，降低通用词噪声。"""
    lowered = (text or "").lower()
    words = set(_WORD_RE.findall(lowered))
    grams: set[str] = set()
    for run in _CJK_RUN_RE.findall(lowered):
        for i in range(max(0, len(run) - 1)):
            gram = run[i : i + 2]
            if any(ch in _STOP_CHARS for ch in gram):
                continue
            grams.add(gram)
    return words, grams


def _lexical_coverage(query: str, doc: str) -> float:
    q_words, q_grams = _lexical_terms(query)
    if not q_words and not q_grams:
        return 0.0
    d_words, d_grams = _lexical_terms(doc)
    word_hits = len(q_words & d_words)
    gram_hits = len(q_grams & d_grams)
    total = 2 * len(q_words) + len(q_grams)
    return (2 * word_hits + gram_hits) / total if total else 0.0


def _idf_lexical_scores(query: str, documents: list[tuple[str, str]]) -> dict[str, float]:
    """IDF 加权的词面覆盖率，稀有词（如 GMV、部门）权重更高。"""
    q_words, q_grams = _lexical_terms(query)
    terms = q_words | q_grams
    if not terms or not documents:
        return {}
    doc_terms = {doc_id: set().union(*_lexical_terms(text)) for doc_id, text in documents}
    total_docs = len(doc_terms)
    weights = {}
    for term in terms:
        df = sum(1 for values in doc_terms.values() if term in values)
        idf = math.log((total_docs + 1) / (df + 1)) + 1.0
        weights[term] = idf * (2.0 if term in q_words else 1.0)
    total_weight = sum(weights.values()) or 1.0
    scores: dict[str, float] = {}
    for doc_id, values in doc_terms.items():
        hit = sum(weight for term, weight in weights.items() if term in values)
        scores[doc_id] = hit / total_weight
    return scores


@dataclass
class IngestReport:
    files: int = 0
    chunks: int = 0
    skipped: int = 0
    errors: list[str] | None = None

    def to_dict(self) -> dict:
        return {
            "files": self.files,
            "chunks": self.chunks,
            "skipped": self.skipped,
            "errors": self.errors or [],
        }


class KnowledgeBase:
    def __init__(
        self,
        store: VectorStore,
        embedder: Embedder,
        app_engine: Engine,
        settings: Settings | None = None,
    ):
        self.store = store
        self.embedder = embedder
        self.indexer = VectorIndexer(store, embedder)
        self.app_engine = app_engine
        self.settings = settings or get_settings()
        self.root = Path(self.settings.rag_dir)

    # ------------------------------------------------------------- ingest
    def ingest_dir(self, path: Path | str | None = None) -> IngestReport:
        root = Path(path) if path else self.root
        report = IngestReport(errors=[])
        if not root.exists():
            report.errors.append(f"目录不存在: {root}")
            return report
        files = sorted(
            p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in SUPPORTED_SUFFIXES
        )
        for file_path in files:
            try:
                report.chunks += self.ingest_file(file_path, display_root=root)
                report.files += 1
            except Exception as exc:  # pragma: no cover - 单文件失败不影响其它
                report.errors.append(f"{file_path.name}: {exc}")
                logger.warning("知识库摄入失败 %s: %s", file_path, exc)
        logger.info("kb ingested: %d files, %d chunks", report.files, report.chunks)
        return report

    def ingest_file(self, file_path: Path, display_root: Path | None = None) -> int:
        file_path = Path(file_path)
        raw = file_path.read_text(encoding="utf-8", errors="ignore")
        if not raw.strip():
            return 0
        root = Path(display_root) if display_root else self.root
        try:
            source = str(file_path.relative_to(root))
        except ValueError:
            source = file_path.name
        title = extract_title(raw, file_path.stem)
        chunks = chunk_text(
            raw,
            max_chars=self.settings.rag_chunk_size,
            overlap=self.settings.rag_chunk_overlap,
        )
        if not chunks:
            return 0

        # 文档目录摘要块：提升“介绍/有哪些/产品体系”等宽泛问题的召回质量
        headings = re.findall(r"^#{1,6}\s+(.+?)\s*$", raw, re.M)
        summary_chunk = ""
        if len(headings) >= 2:
            outline = "\n".join(f"- {h}" for h in headings[:30])
            summary_chunk = f"{title}\n文档目录：\n{outline}"
            chunks.append(summary_chunk)

        # 先删除该来源的旧版本，避免文档更新后残留旧知识
        self.store.delete(KB_COLLECTION, where={"source": source})

        ids = [f"kb::{_sha1(f'{source}:{i}')}" for i in range(len(chunks))]
        now = time.time()
        metadatas = [
            {
                "source": source,
                "title": title,
                "chunk_index": i if i < len(chunks) - (1 if summary_chunk else 0) else -1,
                "doc_type": "knowledge_summary" if summary_chunk and i == len(chunks) - 1
                else "knowledge",
                "content_hash": _sha1(chunk),
                "ingested_at": int(now),
            }
            for i, chunk in enumerate(chunks)
        ]
        self.indexer.upsert(KB_COLLECTION, ids, chunks, metadatas)
        return len(chunks)

    def ingest_paths(self, paths: list[str]) -> IngestReport:
        report = IngestReport(errors=[])
        for raw_path in paths:
            path = Path(raw_path)
            if path.is_dir():
                sub = self.ingest_dir(path)
                report.files += sub.files
                report.chunks += sub.chunks
                report.errors.extend(sub.errors or [])
            elif path.exists():
                report.chunks += self.ingest_file(path)
                report.files += 1
            else:
                report.errors.append(f"路径不存在: {path}")
        return report

    # ------------------------------------------------------------- search
    def search(
        self, query: str, top_k: int | None = None, min_score: float | None = None
    ) -> list[RetrievedContext]:
        top_k = top_k or self.settings.rag_top_k
        min_score = self.settings.rag_min_score if min_score is None else min_score
        # 混合检索：向量召回 + 全量词面检索（小知识库规模下成本可控）。
        # 词面通道专门兜住 GMV、部门名、专有名词等小模型容易漏掉的强关键词。
        matches = self.indexer.search(KB_COLLECTION, query, top_k=max(top_k * 4, 12))
        candidates: dict[str, Any] = {m.id: m for m in matches}
        vector_scores = {m.id: m.score for m in matches}
        lexical_scores: dict[str, float] = {}
        try:
            if self.store.count(KB_COLLECTION) <= 5000:
                entries = self.store.get(KB_COLLECTION)
                lexical_scores = _idf_lexical_scores(
                    query, [(e.id, e.document) for e in entries]
                )
                for entry in entries:
                    if lexical_scores.get(entry.id, 0.0) >= 0.15:
                        candidates.setdefault(entry.id, entry)
        except Exception as exc:  # pragma: no cover - 词面通道失败时退化为纯向量
            logger.debug("知识库词面检索失败: %s", exc)

        scored: list[tuple[float, float, Any]] = []
        for cache_id, match in candidates.items():
            lexical = lexical_scores.get(
                cache_id, _lexical_coverage(query, match.document)
            )
            combined = vector_scores.get(cache_id, 0.0) + 0.8 * lexical
            scored.append((min(1.0, combined), lexical, match))
        scored.sort(key=lambda item: item[0], reverse=True)
        if not scored:
            return []
        best_lexical = max(item[1] for item in scored)
        best_combined = scored[0][0]
        broad_query = any(
            k in query for k in (
                "介绍", "有哪些", "什么产品", "核心产品", "产品体系", "业务范围",
                "公司概况", "概览", "总结", "整体", "主要",
            )
        )
        lexical_ratio = 0.25 if broad_query else 0.45
        combined_ratio = 0.55 if broad_query else 0.72

        out: list[RetrievedContext] = []
        for combined, lexical, match in scored[: max(top_k * 2, 8)]:
            if combined < min_score:
                continue
            # 相对过滤：去掉只靠通用词蹭分、与问题关键词无关的片段
            if best_lexical >= 0.15 and lexical < best_lexical * lexical_ratio:
                continue
            if combined < best_combined * combined_ratio:
                continue
            meta = match.metadata or {}
            out.append(
                RetrievedContext(
                    text=match.document,
                    source=str(meta.get("source", "")),
                    title=str(meta.get("title", "")),
                    score=round(combined, 4),
                    chunk_id=match.id,
                    chunk_index=int(meta.get("chunk_index", 0) or 0),
                )
            )
        if out:
            self._record_retrieval(out)
        return out

    def _record_retrieval(self, contexts: list[RetrievedContext]) -> None:
        now = time.time()
        try:
            with self.app_engine.begin() as conn:
                for ctx in contexts:
                    row = conn.execute(
                        text(
                            "SELECT retrieval_count FROM kb_retrieval_stats "
                            "WHERE chunk_id = :id"
                        ),
                        {"id": ctx.chunk_id},
                    ).first()
                    if row:
                        conn.execute(
                            text(
                                "UPDATE kb_retrieval_stats SET retrieval_count = retrieval_count + 1, "
                                "last_retrieved_at = :ts, source = :source, title = :title "
                                "WHERE chunk_id = :id"
                            ),
                            {"id": ctx.chunk_id, "ts": now, "source": ctx.source,
                             "title": ctx.title},
                        )
                    else:
                        conn.execute(
                            text(
                                "INSERT INTO kb_retrieval_stats "
                                "(chunk_id, source, title, retrieval_count, last_retrieved_at) "
                                "VALUES (:id, :source, :title, 1, :ts)"
                            ),
                            {"id": ctx.chunk_id, "source": ctx.source,
                             "title": ctx.title, "ts": now},
                        )
        except Exception as exc:  # pragma: no cover
            logger.debug("记录知识库检索统计失败: %s", exc)

    # ------------------------------------------------------------- stats
    def stats(self) -> dict:
        count = self.store.count(KB_COLLECTION)
        entries = self.store.get(KB_COLLECTION)
        sources = sorted({str(m.metadata.get("source", "")) for m in entries if m.metadata})
        return {
            "chunks": count,
            "sources": [s for s in sources if s],
            "source_count": len([s for s in sources if s]),
        }

    def frequent(self, limit: int = 10) -> list[dict]:
        with self.app_engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT chunk_id, source, title, retrieval_count, last_retrieved_at "
                    "FROM kb_retrieval_stats ORDER BY retrieval_count DESC LIMIT :limit"
                ),
                {"limit": max(1, limit)},
            ).mappings().all()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------- cleanup
    def cleanup(self, remove_missing: bool = True) -> dict:
        entries = self.store.get(KB_COLLECTION)
        missing_ids: list[str] = []
        seen_content: set[str] = set()
        duplicate_ids: list[str] = []
        valid_sources = {
            str(Path(p).relative_to(self.root))
            for p in self.root.rglob("*")
            if p.is_file() and p.suffix.lower() in SUPPORTED_SUFFIXES
        } if self.root.exists() else set()

        for entry in entries:
            source = str(entry.metadata.get("source", ""))
            if remove_missing and source and source not in valid_sources:
                missing_ids.append(entry.id)
                continue
            content_hash = str(entry.metadata.get("content_hash", ""))
            if content_hash:
                if content_hash in seen_content:
                    duplicate_ids.append(entry.id)
                else:
                    seen_content.add(content_hash)

        to_delete = missing_ids + duplicate_ids
        if to_delete:
            self.store.delete(KB_COLLECTION, ids=to_delete)
            try:
                with self.app_engine.begin() as conn:
                    for start in range(0, len(to_delete), 200):
                        batch = to_delete[start : start + 200]
                        placeholders = ",".join(f":id{i}" for i in range(len(batch)))
                        conn.execute(
                            text(
                                f"DELETE FROM kb_retrieval_stats WHERE chunk_id IN ({placeholders})"
                            ),
                            {f"id{i}": v for i, v in enumerate(batch)},
                        )
            except Exception as exc:  # pragma: no cover
                logger.debug("清理检索统计失败: %s", exc)
        return {
            "removed_missing": len(missing_ids),
            "removed_duplicates": len(duplicate_ids),
            "remaining": self.store.count(KB_COLLECTION),
        }


def _sha1(value: str) -> str:
    return hashlib.sha1(value.encode("utf-8")).hexdigest()[:24]
