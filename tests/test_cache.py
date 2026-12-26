from __future__ import annotations

import time

from app.cache.semantic_cache import question_signature, signatures_compatible


def _store(cache, question="统计 2025 年各大区的销售额并排序", category="sales"):
    return cache.store(
        question=question,
        category=category,
        sql="SELECT r.name, SUM(oi.quantity * oi.unit_price) FROM orders o "
            "JOIN order_items oi ON oi.order_id = o.id GROUP BY r.name LIMIT 100",
        columns=["region", "revenue"],
        rows=[["华东大区", 123.45]],
        row_count=1,
        truncated=False,
        cost_tokens=900,
        summary="示例结论",
    )


def test_exact_and_paraphrase_hit(context) -> None:
    cache = context.cache
    cache.clear()
    cache_id = _store(cache)
    assert cache_id

    hit = cache.lookup("统计 2025 年各大区的销售额并排序", "sales")
    assert hit and hit.entry.id == cache_id
    assert hit.saved_tokens == 900
    assert hit.entry.summary == "示例结论"

    paraphrase = cache.lookup("2025年各区域销售额排名", "sales")
    assert paraphrase is not None
    assert paraphrase.entry.id == cache_id


def test_signature_guard_blocks_different_metric(context) -> None:
    cache = context.cache
    cache.clear()
    _store(cache)
    # 相同维度/时间，但多了 Top3 限制，结果不同，不允许复用
    assert cache.lookup("2025年各大区销售额Top3", "sales") is None
    # 不同指标
    assert cache.lookup("2025年各大区订单数", "sales") is None
    # 不同维度
    assert cache.lookup("2025年各品类销售额", "product") is None


def test_ttl_and_data_version(context) -> None:
    cache = context.cache
    cache.clear()
    entry = _store(cache)
    assert entry

    old_ttl = cache.settings.cache_ttl_seconds
    try:
        cache.settings.cache_ttl_seconds = 0
        # 新写入的条目 TTL 为 0，视为过期
        cache.clear()
        cache_id = _store(cache)
        assert cache_id
        assert cache.lookup("统计 2025 年各大区的销售额并排序", "sales") is None
    finally:
        cache.settings.cache_ttl_seconds = old_ttl

    cache.clear()
    cache_id = _store(cache)
    assert cache_id
    cache.bump_data_version("test")
    assert cache.lookup("统计 2025 年各大区的销售额并排序", "sales") is None


def test_category_invalidation(context) -> None:
    cache = context.cache
    cache.clear()
    _store(cache)
    _store(cache, question="2025年各品类销售额", category="product")
    removed = cache.invalidate_category("sales")
    assert removed >= 1
    assert cache.lookup("统计 2025 年各大区的销售额并排序", "sales") is None
    hit = cache.lookup("2025年各品类销售额", "product")
    assert hit is not None


def test_signature_helper() -> None:
    base = "统计 2025 年各大区的销售额并排序"
    assert signatures_compatible(base, "2025年各区域销售额排名")
    assert not signatures_compatible(base, "2025年各大区利润")
    assert not signatures_compatible(base, "统计一下每个大区的销售额")


def test_filter_values_are_part_of_signature(context) -> None:
    fv = context.cache.filter_values
    assert fv.get("region")
    assert not signatures_compatible("华东大区销售额", "华南大区销售额", fv)
    assert signatures_compatible("华东大区销售额", "查询华东大区销售额", fv)
    assert "region:华东大区" in question_signature("华东大区销售额", fv)["filters"]


def test_cache_does_not_reuse_different_filter_value(context) -> None:
    cache = context.cache
    cache.clear()
    _store(cache, question="华东大区销售额", category="sales")
    # 同为 region 维度、revenue 指标、无时间条件，但过滤值不同，必须未命中
    assert cache.lookup("华南大区销售额", "sales") is None
    # 精确问题仍然命中
    hit = cache.lookup("华东大区销售额", "sales")
    assert hit is not None


def test_close_dates_and_thresholds_do_not_reuse_results(context) -> None:
    cache = context.cache
    cache.clear()
    _store(cache, "2025年1月各大区销售额")
    assert cache.lookup("2025年2月各大区销售额", "sales") is None
    _store(cache, "产品库存低于10.5", "product")
    assert cache.lookup("产品库存低于105", "product") is None
    assert cache.lookup("产品库存不超过10.5", "product") is None


def test_cache_honors_expected_sql_and_relative_time(context) -> None:
    cache = context.cache
    cache.clear()
    assert _store(cache)
    assert cache.lookup(
        "统计 2025 年各大区的销售额并排序", "sales", expected_sql="SELECT 1"
    ) is None
    assert _store(cache, "今年各大区销售额") is None
    assert not cache.is_cacheable_sql("SELECT date('now')")
