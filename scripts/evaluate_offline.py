"""用独立的演示库评测离线路由、缓存正确性、延迟与内存。"""
from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter


@dataclass(frozen=True)
class Case:
    question: str
    intent: str
    template: str | None = None
    citation: str | None = None
    cold_cache_hit: bool = False


CASES = (
    Case("统计2025年各大区的销售额并排序", "data_query", "sales_by_dimension"),
    Case("2025年各区域销售额排名", "data_query", "sales_by_dimension", cold_cache_hit=True),
    Case("2024年各大区销售额", "data_query", "sales_by_dimension"),
    Case("2025年各品类销售额", "data_query", "sales_by_dimension"),
    Case("2025年各大区毛利", "data_query", "sales_by_dimension"),
    Case("2025年华东大区销售额", "data_query", "sales_summary"),
    Case("2025年华南大区销售额", "data_query", "sales_summary"),
    Case("销售额Top10的产品有哪些", "data_query", "sales_by_dimension"),
    Case("销售额Top5的产品有哪些", "data_query", "sales_by_dimension"),
    Case("哪些在售产品库存低于10", "data_query", "inventory_low"),
    Case("哪些在售产品库存低于20", "data_query", "inventory_low"),
    Case("客户总数是多少", "data_query", "customer_count"),
    Case("公司的退款政策是什么", "knowledge_qa", citation="sales_policy.md"),
    Case("GMV的定义是什么", "knowledge_qa", citation="data_handbook.md"),
    Case("保修期间退款订单最近怎么处理", "knowledge_qa"),
    Case("帮我看看", "clarify"),
    Case("2025年各大区销售额同比增幅", "clarify"),
    Case("你好", "chitchat"),
)


def run_cases(client, repeats: int, *, use_cache: bool) -> tuple[list[dict], list[float]]:
    results = []
    durations = []
    for _ in range(repeats):
        for case in CASES:
            start = perf_counter()
            response = client.post(
                "/api/chat", json={"message": case.question, "use_cache": use_cache}
            )
            durations.append((perf_counter() - start) * 1000)
            response.raise_for_status()
            body = response.json()
            assert not body["error"], (case.question, body["error"])
            assert body["llm_mode"] == "offline", body["llm_mode"]
            assert body["usage"]["total_tokens"] == 0, body["usage"]
            assert body["intent"]["intent"] == case.intent, (case.question, body["intent"])
            if case.template and not body["cache"]["hit"]:
                assert body["template"] and body["template"]["name"] == case.template, case.question
                assert body["sql"] and body["columns"], case.question
            if case.citation:
                sources = {entry["source"] for entry in body["citations"]}
                assert any(source.endswith(case.citation) for source in sources), (case.question, sources)
            if case.intent == "clarify":
                assert body["sql"] is None and not body["rows"], case.question
            results.append(body)
    return results, durations


def latency_report(durations: list[float]) -> dict:
    ordered = sorted(durations)
    return {
        "p50_ms": round(statistics.median(ordered), 2),
        "p95_ms": round(ordered[math.ceil(0.95 * len(ordered)) - 1], 2),
    }


def peak_rss_mib() -> float | None:
    status = Path("/proc/self/status")
    if status.exists():
        for line in status.read_text().splitlines():
            if line.startswith("VmHWM:"):
                return round(int(line.split()[1]) / 1024, 1)
    return None


def evaluate(repeats: int, backend: str) -> dict:
    with tempfile.TemporaryDirectory(prefix="aisql-offline-") as directory:
        root = Path(directory)
        project = Path(__file__).resolve().parents[1]
        os.environ.update({
            "BUSINESS_DB_URL": f"sqlite:///{(root / 'business.db').as_posix()}",
            "APP_DB_URL": f"sqlite:///{(root / 'app.db').as_posix()}",
            "CACHE_DIR": str(root / "cache"),
            "CHROMA_DIR": str(root / "chroma"),
            "RAG_DIR": str(project / "data" / "knowledge"),
            "TEMPLATE_FILE": str(project / "data" / "templates" / "library.json"),
            "VECTOR_BACKEND": backend,
            "EMBEDDING_PROVIDER": "hash",
            "ANONYMIZED_TELEMETRY": "false",
            "LLM_OFFLINE": "true",
            "AUTH_ENABLED": "false",
            "AUTH_REQUIRE_READ": "false",
            "WRITE_ENABLED": "false",
            "TEMPLATE_FIRST": "true",
            "TEMPLATE_SELECTOR_MODE": "llm",
            "CACHE_ENABLED": "true",
            "RATE_LIMIT_RPM": "10000",
            "RATE_LIMIT_BURST": str(max(100, repeats * len(CASES) * 2)),
            "LOG_LEVEL": "WARNING",
        })
        from fastapi.testclient import TestClient

        from app.core.config import get_settings
        from app.db.engine import get_business_engine
        from app.main import app
        from scripts.seed_demo_data import seed

        settings = get_settings()
        settings.ensure_dirs()
        seed(get_business_engine(settings))
        with TestClient(app) as client:
            health = client.get("/api/health").json()
            assert health["status"] == "ok", health
            assert health["vector"]["backend"] == backend, health["vector"]
            baseline, baseline_ms = run_cases(client, repeats, use_cache=False)
            cached, cached_ms = run_cases(client, repeats, use_cache=True)
        for case, result in zip(CASES, cached[:len(CASES)]):
            assert result["cache"]["hit"] == case.cold_cache_hit, case.question
        for original, reused in zip(baseline, cached):
            for field in ("sql", "columns", "rows", "row_count"):
                assert original[field] == reused[field], (original["sql"], reused["sql"], field)
        assert all(not result["cache"]["hit"] for result in baseline)
        imported = [
            name for name in ("chromadb", "numpy", "onnxruntime", "torch", "transformers",
                              "sentence_transformers", "vllm", "openai")
            if name in sys.modules
        ]
        if backend == "sqlite":
            assert not imported, imported
        return {
            "vector_backend": backend,
            "questions": len(CASES),
            "requests_per_group": len(baseline),
            "cache_hits": sum(result["cache"]["hit"] for result in cached),
            "cold_paraphrase_hits": sum(result["cache"]["hit"] for result in cached[:len(CASES)]),
            "different_results": 0,
            "model_tokens": sum(result["usage"]["total_tokens"] for result in baseline + cached),
            "uncached_latency": latency_report(baseline_ms),
            "cached_latency": latency_report(cached_ms),
            "peak_rss_mib": peak_rss_mib(),
            "optional_modules_imported": imported,
        }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--vector-backend", choices=("sqlite", "chroma"), default="sqlite")
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats 必须大于 0")
    report = evaluate(args.repeats, args.vector_backend)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
