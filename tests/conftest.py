"""测试环境：独立临时 SQLite 库 + SQLite 向量库 + Mock LLM。"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="aisql-tests-"))

os.environ.update(
    {
        "BUSINESS_DB_URL": f"sqlite:///{TMP / 'business.db'}",
        "APP_DB_URL": f"sqlite:///{TMP / 'app.db'}",
        "VECTOR_BACKEND": "sqlite",
        "CHROMA_DIR": str(TMP / "chroma"),
        "EMBEDDING_PROVIDER": "hash",
        "LLM_OFFLINE": "false",
        "LLM_MOCK": "true",
        "DEEPSEEK_API_KEY": "",
        "CACHE_ENABLED": "true",
        "CACHE_SIMILARITY_THRESHOLD_HASH": "0.52",
        "CACHE_TTL_SECONDS": "3600",
        "CACHE_DIR": str(TMP / "cache"),
        "RAG_DIR": str(ROOT / "data" / "knowledge"),
        "RATE_LIMIT_RPM": "10000",
        "RATE_LIMIT_BURST": "10000",
        "MAX_QUEUE_SIZE": "1000",
        "QUEUE_TIMEOUT_SECONDS": "30",
        "LOG_LEVEL": "WARNING",
        "ENABLE_LLM_SQL_ANALYSIS": "false",
        "AUTH_ENABLED": "true",
        "AUTH_REQUIRE_READ": "false",
        "BOOTSTRAP_ADMIN_USERNAME": "admin",
        "BOOTSTRAP_ADMIN_PASSWORD": "test-admin-pass",
        "WRITE_ENABLED": "true",
        "WRITE_PROPOSAL_TTL_SECONDS": "120",
        "WRITE_LOCK_TIMEOUT_SECONDS": "10",
        "WRITE_MAX_WAITING": "8",
    }
)

from app.core.config import get_settings  # noqa: E402
from app.db.engine import (  # noqa: E402
    dispose_engines,
    get_business_engine,
    init_app_db,
)
from app.main import build_context  # noqa: E402
from scripts.seed_demo_data import seed  # noqa: E402


@pytest.fixture(scope="session")
def context():
    settings = get_settings()
    settings.ensure_dirs()
    init_app_db(settings)
    seed(get_business_engine(settings), reset=True)
    ctx = build_context()
    yield ctx
    dispose_engines()
    shutil.rmtree(TMP, ignore_errors=True)


@pytest.fixture(scope="session")
def client(context):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as test_client:
        yield test_client
