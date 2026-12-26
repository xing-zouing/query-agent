"""请求级指标落库与聚合。"""
from __future__ import annotations

import time
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Engine

from app.core.logging import get_logger

logger = get_logger(__name__)


def record_event(
    engine: Engine,
    *,
    request_id: str,
    user_id: str,
    session_id: str | None,
    intent: str,
    category: str | None,
    cache_hit: bool,
    sql: str | None,
    duration_ms: int,
    prompt_tokens: int,
    completion_tokens: int,
    total_tokens: int,
    saved_tokens: int,
    error: str | None = None,
) -> None:
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO query_events (request_id, ts, user_id, session_id, intent, "
                    "category, cache_hit, `sql`, duration_ms, prompt_tokens, completion_tokens, "
                    "total_tokens, saved_tokens, `error`) VALUES (:rid, :ts, :uid, :sid, :intent, "
                    ":category, :hit, :sql, :duration, :pt, :ct, :tt, :saved, :error)"
                ),
                {
                    "rid": request_id,
                    "ts": time.time(),
                    "uid": user_id,
                    "sid": session_id,
                    "intent": intent,
                    "category": category,
                    "hit": 1 if cache_hit else 0,
                    "sql": sql,
                    "duration": duration_ms,
                    "pt": prompt_tokens,
                    "ct": completion_tokens,
                    "tt": total_tokens,
                    "saved": saved_tokens,
                    "error": error,
                },
            )
    except Exception as exc:  # pragma: no cover - 指标失败不影响主流程
        logger.warning("写入 query_events 失败: %s", exc)


def _summary(conn, since_ts: float | None = None) -> dict[str, Any]:
    where = " WHERE ts >= :since" if since_ts else ""
    params = {"since": since_ts} if since_ts else {}
    row = conn.execute(
        text(
            "SELECT COUNT(*) AS requests, COALESCE(SUM(cache_hit),0) AS cache_hits, "
            "COALESCE(SUM(total_tokens),0) AS tokens, COALESCE(SUM(saved_tokens),0) AS saved, "
            "COALESCE(AVG(duration_ms),0) AS avg_latency, "
            "COALESCE(SUM(CASE WHEN error IS NOT NULL THEN 1 ELSE 0 END),0) AS errors "
            f"FROM query_events{where}"
        ),
        params,
    ).mappings().first()
    requests = int(row["requests"] or 0) if row else 0
    hits = int(row["cache_hits"] or 0) if row else 0
    tokens = int(row["tokens"] or 0) if row else 0
    saved = int(row["saved"] or 0) if row else 0
    return {
        "requests": requests,
        "cache_hits": hits,
        "cache_hit_rate": round(hits / requests, 4) if requests else 0.0,
        "tokens": tokens,
        "saved_tokens": saved,
        "token_saving_rate": round(saved / (tokens + saved), 4) if (tokens + saved) else 0.0,
        "avg_latency_ms": int(row["avg_latency"] or 0) if row else 0,
        "errors": int(row["errors"] or 0) if row else 0,
    }


def get_metrics(engine: Engine) -> dict[str, Any]:
    now = time.time()
    with engine.connect() as conn:
        overall = _summary(conn)
        last_24h = _summary(conn, since_ts=now - 86400)
        intents = [
            dict(r)
            for r in conn.execute(
                text(
                    "SELECT intent, COUNT(*) AS count FROM query_events "
                    "GROUP BY intent ORDER BY count DESC"
                )
            ).mappings().all()
        ]
        recent_errors = [
            dict(r)
            for r in conn.execute(
                text(
                    "SELECT request_id, ts, intent, `error` FROM query_events "
                    "WHERE `error` IS NOT NULL ORDER BY ts DESC LIMIT 5"
                )
            ).mappings().all()
        ]
    return {
        "overall": overall,
        "last_24h": last_24h,
        "intents": intents,
        "recent_errors": recent_errors,
    }
