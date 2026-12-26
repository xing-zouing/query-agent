"""将可完整解析的业务问句映射到现有 SQL 模板。"""
from __future__ import annotations

import calendar
import re
import unicodedata
from datetime import date, timedelta
from typing import Any

_PREFIX = re.compile(r"^(?:请)?(?:帮我)?(?:统计|查看|查询|查一下|列出)?")
_PERIOD = re.compile(r"^(?:(20\d{2})年|(今年|去年)|(?:最近|近)([1-9]\d?)个月)(?:的)?")
_METRICS = {
    "销售额": "revenue", "销售总额": "revenue", "营收": "revenue", "gmv": "revenue",
    "利润": "gross_profit", "毛利": "gross_profit",
    "订单数": "order_count", "订单量": "order_count", "订单数量": "order_count",
    "客单价": "avg_order_value", "销量": "quantity",
}
_DIMENSIONS = {
    "各大区": "region", "各区域": "region", "各地区": "region",
    "每个大区": "region", "每个地区": "region", "按大区": "region", "按区域": "region",
    "各品类": "category", "各类别": "category", "按品类": "category",
    "每月": "month", "各月": "month", "按月": "month",
}
_METRIC_PATTERN = "|".join(_METRICS)
_DIMENSION_PATTERN = "|".join(_DIMENSIONS)
_SALES = re.compile(
    rf"(?P<dimension>{_DIMENSION_PATTERN})?的?"
    rf"(?P<metric>{_METRIC_PATTERN})(?:并排序|排名|趋势|是多少|多少)?"
)
_TOP_PRODUCTS = re.compile(rf"({_METRIC_PATTERN})(?:top|前)([1-9]\d?)的?产品(?:有哪些)?")
_CUSTOMERS = re.compile(r"(各大区|各区域|各行业)?的?(?:客户数|客户总数|客户数量|客户分布)(?:是多少|多少)?")
_STOCK = re.compile(
    r"(?:哪些)?(?:在售)?(?:产品)?库存(?:偏低|(?:不高于|不超过|<=)(\d{1,5})|低于(\d{1,5}))"
    r"(?:的产品|有哪些)?"
)
_PAYMENTS = re.compile(r"(?:各)?(?:支付方式|回款方式)(?:的)?(?:成功)?回款(?:金额|总额)")
_ORDERS = re.compile(r"(已完成|已取消|待付款|已退款|全部)?订单明细")
_STATUS = {"已完成": "completed", "已取消": "cancelled", "待付款": "pending",
           "已退款": "refunded", "全部": "any"}


def match_local_template(
    question: str, filter_values: dict[str, list[str]], *, today: date | None = None
) -> tuple[str, dict[str, Any]] | None:
    text = "".join(unicodedata.normalize("NFKC", question).casefold().split())
    text = _PREFIX.sub("", text, count=1).strip("?!。")
    params: dict[str, Any] = {}
    period = _PERIOD.match(text)
    if period:
        year, relative_year, months = period.groups()
        text = text[period.end():]
        today = today or date.today()
        if year or relative_year:
            params["year"] = int(year) if year else today.year - (relative_year == "去年")
        else:
            month_index = today.year * 12 + today.month - 1 - int(months)
            start_year, month = divmod(month_index, 12)
            start_day = min(today.day, calendar.monthrange(start_year, month + 1)[1])
            params["start_date"] = date(start_year, month + 1, start_day).isoformat()
            params["end_date"] = (today + timedelta(days=1)).isoformat()

    for region in sorted(filter_values.get("region", []), key=len, reverse=True):
        if text.startswith(region):
            params["region"] = region
            text = text[len(region):].removeprefix("的")
            break
    if text.startswith("已完成订单"):
        sales_match = _SALES.fullmatch(text.removeprefix("已完成订单").removeprefix("的"))
    else:
        sales_match = _SALES.fullmatch(text)
    if sales_match:
        dimension = _DIMENSIONS.get(sales_match["dimension"])
        if dimension == "month" and text.endswith(("排名", "并排序")):
            return None
        if dimension != "month" and text.endswith("趋势"):
            return None
        if dimension is not None:
            params.update(dimension=dimension, rank_by=_METRICS[sales_match["metric"]])
            return "sales_by_dimension", params
        if not text.endswith(("并排序", "排名", "趋势")):
            return "sales_summary", params

    if ranked := _TOP_PRODUCTS.fullmatch(text):
        params.update(dimension="product", rank_by=_METRICS[ranked[1]], top_n=int(ranked[2]))
        return "sales_by_dimension", params
    if customers := _CUSTOMERS.fullmatch(text):
        if not customers[1] and "分布" in text:
            return None
        params["dimension"] = {"各大区": "region", "各区域": "region", "各行业": "industry"}.get(
            customers[1], "total"
        )
        return "customer_count", params
    if stock := _STOCK.fullmatch(text):
        if not params and (stock[2] is None or int(stock[2]) > 0):
            threshold = 20
            if stock[1] is not None:
                threshold = int(stock[1])
            if stock[2] is not None:
                threshold = int(stock[2]) - 1
            params["stock_threshold"] = threshold
            return "inventory_low", params
    if _PAYMENTS.fullmatch(text) and "region" not in params:
        return "payment_summary", params
    if orders := _ORDERS.fullmatch(text):
        params["status"] = _STATUS.get(orders[1], "any")
        return "recent_orders", params
    return None
