#!/usr/bin/env python3
"""AISQL 连续操作 / 并发压测脚本。

建议先启动一个独立的测试服务：
  LLM_MOCK=true BUSINESS_DB_URL=sqlite:///... APP_DB_URL=sqlite:///... \
  VECTOR_BACKEND=sqlite ... uvicorn app.main:app --port 8010

然后：
  python -m scripts.loadtest --base-url http://127.0.0.1:8010 \
      --concurrency 30 --requests 600 --write-ratio 0.2

注意：写压测会修改目标测试库，不要指向生产库。
"""
from __future__ import annotations

import argparse
import asyncio
import statistics
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

import httpx

READ_QUESTIONS = [
    "统计 2025 年各大区的销售额并排序",
    "2025年各区域销售额排名",
    "2025年各品类销售额",
    "销售额 Top 10 的产品有哪些？",
    "已完成订单的客单价是多少？",
    "哪些在售产品库存偏低？",
    "最近10笔订单",
    "最近 12 个月每月的销售额趋势",
    "公司的退款政策是什么？",
    "GMV 的定义是什么？",
    "公司有哪些部门？",
    "介绍一下公司的核心产品",
]

WRITE_PRODUCTS = [
    "数据中台", "数据治理平台", "BI 报表平台", "CRM 系统",
    "机架服务器", "存储阵列", "云主机年包", "对象存储包",
]


@dataclass
class Sample:
    kind: str
    status: int
    elapsed_ms: float
    error: str | None = None
    cache_hit: bool = False
    template: str | None = None
    rows: int = 0


@dataclass
class Stats:
    samples: list[Sample] = field(default_factory=list)

    def add(self, sample: Sample) -> None:
        self.samples.append(sample)


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((p / 100.0) * (len(ordered) - 1)))))
    return ordered[index]


def _summary(samples: list[Sample]) -> dict[str, Any]:
    if not samples:
        return {"count": 0}
    latencies = [s.elapsed_ms for s in samples]
    return {
        "count": len(samples),
        "ok": sum(1 for s in samples if s.error is None and s.status == 200),
        "errors": sum(1 for s in samples if s.error is not None or s.status != 200),
        "p50_ms": round(_percentile(latencies, 50), 1),
        "p95_ms": round(_percentile(latencies, 95), 1),
        "p99_ms": round(_percentile(latencies, 99), 1),
        "avg_ms": round(statistics.mean(latencies), 1),
        "cache_hits": sum(1 for s in samples if s.cache_hit),
    }


async def login(client: httpx.AsyncClient, username: str, password: str) -> str:
    response = await client.post(
        "/api/auth/login", json={"username": username, "password": password}
    )
    if response.status_code != 200:
        raise RuntimeError(f"登录失败: {response.status_code} {response.text[:300]}")
    return response.json()["token"]


async def run(args: argparse.Namespace) -> None:
    limits = httpx.Limits(
        max_connections=max(20, args.concurrency * 2),
        max_keepalive_connections=max(10, args.concurrency),
    )
    timeout = httpx.Timeout(args.timeout)
    stats = Stats()
    per_worker = max(1, args.requests // args.concurrency)

    async with httpx.AsyncClient(
        base_url=args.base_url.rstrip("/"), limits=limits, timeout=timeout
    ) as client:
        editor_token = await login(client, args.username, args.password)
        admin_headers = {"Authorization": f"Bearer {editor_token}"}
        semaphore = asyncio.Semaphore(args.concurrency)

        async def one_request(worker: int, seq: int) -> None:
            is_write = args.write_ratio > 0 and ((worker + seq) % 100) < int(
                args.write_ratio * 100
            )
            started = time.perf_counter()
            kind = "write" if is_write else "read"
            sample = Sample(kind=kind, status=0, elapsed_ms=0.0)
            try:
                if is_write:
                    price = 100000 + ((worker * 37 + seq) % 200) * 100
                    product = args.write_products[
                        (worker * 7 + seq) % len(args.write_products)
                    ]
                    message = f"把{product}价格调整为 {price}"
                    response = await client.post(
                        "/api/chat",
                        headers=admin_headers,
                        json={"message": message, "use_cache": False},
                    )
                    body = response.json()
                    proposal = body.get("write_proposal")
                    if response.status_code == 200 and proposal:
                        confirm = await client.post(
                            "/api/write/confirm",
                            headers=admin_headers,
                            json={"proposal_id": proposal["id"]},
                        )
                        confirm_body = confirm.json()
                        if confirm.status_code != 200:
                            sample.error = str(
                                confirm_body.get("error", confirm_body)
                            )[:300]
                            sample.status = confirm.status_code
                        else:
                            sample.status = 200
                    else:
                        sample.status = response.status_code
                        sample.error = str(
                            body.get("error") or body.get("answer") or "无写提案"
                        )[:300]
                else:
                    question = READ_QUESTIONS[(worker * 13 + seq) % len(READ_QUESTIONS)]
                    response = await client.post(
                        "/api/chat",
                        headers={"X-User-ID": f"load-reader-{worker}"},
                        json={
                            "message": question,
                            "user_id": f"load-reader-{worker}",
                            "use_cache": True,
                        },
                    )
                    body = response.json()
                    sample.status = response.status_code
                    sample.cache_hit = bool(body.get("cache", {}).get("hit"))
                    sample.template = (body.get("template") or {}).get("name")
                    sample.rows = int(body.get("row_count") or 0)
                    if response.status_code != 200:
                        sample.error = str(body.get("error") or body)[:300]
                    elif body.get("error"):
                        sample.error = str(body["error"])[:300]
            except Exception as exc:  # noqa: BLE001
                sample.error = f"{type(exc).__name__}: {exc}"[:300]
                sample.status = 0
            finally:
                sample.elapsed_ms = (time.perf_counter() - started) * 1000
                stats.add(sample)

        async def worker(worker_id: int) -> None:
            async with semaphore:
                for seq in range(per_worker):
                    await one_request(worker_id, seq)

        started = time.perf_counter()
        await asyncio.gather(*(worker(i) for i in range(args.concurrency)))
        wall = time.perf_counter() - started

        print(f"\n=== 压测结果：{args.requests} 请求 / 并发 {args.concurrency} ===")
        print(f"总耗时 {wall:.2f}s，吞吐 {len(stats.samples) / wall:.1f} req/s")
        for kind in ("read", "write", "all"):
            subset = (
                stats.samples
                if kind == "all"
                else [s for s in stats.samples if s.kind == kind]
            )
            print(kind, _summary(subset))

        statuses = Counter(s.status for s in stats.samples)
        print("HTTP 状态分布:", dict(statuses))
        errors = [s for s in stats.samples if s.error]
        if errors:
            print("错误样本（前 10）:")
            for sample in errors[:10]:
                print(f"  - {sample.kind} status={sample.status} {sample.error}")
        print("模板使用分布:", dict(Counter(
            s.template or "-" for s in stats.samples if s.kind == "read"
        )))
        write_status = Counter(
            s.status for s in stats.samples if s.kind == "write"
        )
        print("写请求状态:", dict(write_status))

        try:
            cache = (await client.get("/api/cache/stats")).json()
            metrics = (await client.get("/api/metrics")).json()
            print("缓存:", {
                "entries": cache.get("entries"),
                "hits": cache.get("hits"),
                "saved_tokens": cache.get("tokens_saved"),
                "table_versions": cache.get("table_versions"),
            })
            print("指标:", metrics.get("overall"), "runtime:", metrics.get("runtime"))
        except Exception as exc:  # noqa: BLE001
            print("读取指标失败:", exc)


def main() -> None:
    parser = argparse.ArgumentParser(description="AISQL 并发/连续操作压测")
    parser.add_argument("--base-url", default="http://127.0.0.1:8010")
    parser.add_argument("--concurrency", type=int, default=20)
    parser.add_argument("--requests", type=int, default=400)
    parser.add_argument("--write-ratio", type=float, default=0.0,
                        help="写请求比例 0~1；写压测只用于测试库")
    parser.add_argument("--username", default="admin")
    parser.add_argument("--password", default="load-admin-pass")
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument(
        "--write-products",
        default=",".join(WRITE_PRODUCTS),
        help="写压测使用的产品名，逗号分隔",
    )
    args = parser.parse_args()
    args.write_products = [
        item.strip() for item in args.write_products.split(",") if item.strip()
    ] or WRITE_PRODUCTS
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
