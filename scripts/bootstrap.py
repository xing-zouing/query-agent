#!/usr/bin/env python3
"""一键初始化：演示业务数据 -> 业务状态库 -> 表结构向量索引 -> 企业知识库。

用法：
    python -m scripts.bootstrap            # 增量初始化（已有数据则跳过）
    python -m scripts.bootstrap --reset    # 重建演示数据、向量库与缓存
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.cache.semantic_cache import CACHE_COLLECTION, SemanticCache
from app.core.config import get_settings
from app.core.logging import get_logger, setup_logging
from app.db.engine import get_app_engine, get_business_engine, init_app_db
from app.db.schema import SchemaCatalog
from app.db.schema_index import SchemaIndex
from app.llm.service import LLMService
from app.rag.knowledge_base import KB_COLLECTION, KnowledgeBase
from app.vector.embeddings import get_embedder
from app.vector.store import VectorIndexer, get_vector_store
from scripts.seed_demo_data import seed

logger = get_logger(__name__)


def main() -> None:
    parser = argparse.ArgumentParser(description="初始化 AISQL 演示环境")
    parser.add_argument("--reset", action="store_true",
                        help="重建演示业务表、向量库与语义缓存")
    parser.add_argument("--skip-seed", action="store_true", help="跳过业务数据生成")
    parser.add_argument("--skip-kb", action="store_true", help="跳过知识库摄入")
    args = parser.parse_args()

    settings = get_settings()
    setup_logging(settings.log_level)
    settings.ensure_dirs()
    init_app_db(settings)

    business_engine = get_business_engine(settings)
    app_engine = get_app_engine(settings)

    seed_result = {"skipped": True}
    if not args.skip_seed:
        seed_result = seed(business_engine, reset=args.reset)

    embedder = get_embedder(settings)
    store = get_vector_store(settings)
    cache = SemanticCache(store, embedder, app_engine, settings)

    if args.reset:
        logger.info("resetting semantic cache and vector collections ...")
        cache.clear()
        store.reset()
        cache.bump_data_version("bootstrap reset")

    catalog = SchemaCatalog(
        business_engine,
        descriptions_path=settings.rag_dir.parent / "schema_descriptions.json",
    )
    indexer = VectorIndexer(store, embedder)
    schema_index = SchemaIndex(catalog, store, indexer)
    schema_count = schema_index.build()

    knowledge = KnowledgeBase(store, embedder, app_engine, settings)
    kb_report = {"files": 0, "chunks": 0, "errors": []}
    if not args.skip_kb:
        report = knowledge.ingest_dir()
        kb_report = report.to_dict()

    llm = LLMService(settings)
    summary = {
        "business_db": {
            "dialect": catalog.dialect,
            "tables": len(catalog.tables),
            "rows": {name: table.row_count for name, table in catalog.tables.items()},
        },
        "seed": seed_result,
        "vector": {
            "backend": store.backend,
            "schema_indexed": schema_count,
            "cache_collection": store.count(CACHE_COLLECTION),
            "kb_collection": store.count(KB_COLLECTION),
        },
        "knowledge": kb_report,
        "llm_mode": llm.mode,
    }
    if llm.mode == "offline":
        summary["tip"] = "当前为离线模式。设置 DEEPSEEK_API_KEY 并重启可启用云端模式。"
    print("\n=== AISQL bootstrap 完成 ===")
    for key, value in summary.items():
        print(f"{key}: {value}")
    print("\n启动服务：bash scripts/start.sh")
    print("访问前端：http://127.0.0.1:8000\n")


if __name__ == "__main__":
    main()
