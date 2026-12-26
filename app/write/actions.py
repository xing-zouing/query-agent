"""受控写操作白名单。

AI 只能选择动作并填写参数，不能生成或执行任意 UPDATE/DELETE SQL。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from app.core.exceptions import AppError

STATUS_VALUES = ("pending", "completed", "cancelled", "refunded")
CUSTOMER_LEVELS = ("A", "B", "C")
STOCK_MODES = ("set", "increase", "decrease")


@dataclass(frozen=True)
class WriteParam:
    name: str
    type: str  # string | int | float | enum
    description: str
    required: bool = True
    enum: tuple[str, ...] | None = None
    minimum: float | None = None
    maximum: float | None = None
    max_length: int = 64

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "name": self.name,
            "type": self.type,
            "description": self.description,
            "required": self.required,
        }
        if self.enum:
            data["enum"] = list(self.enum)
        if self.minimum is not None:
            data["minimum"] = self.minimum
        if self.maximum is not None:
            data["maximum"] = self.maximum
        return data


@dataclass(frozen=True)
class WriteAction:
    name: str
    title: str
    description: str
    tables: tuple[str, ...]
    params: tuple[WriteParam, ...]
    examples: tuple[str, ...] = ()
    target_table: str = ""
    target_field: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "tables": list(self.tables),
            "target_table": self.target_table,
            "target_field": self.target_field,
            "params": [p.to_dict() for p in self.params],
            "examples": list(self.examples),
        }


@dataclass
class WriteSelection:
    action: str
    params: dict[str, Any]
    confidence: float = 0.95
    reason: str = ""


def _quote(value: Any) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _cn_number(raw: str) -> float | None:
    mapping = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
               "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
    if raw.isdigit():
        return float(raw)
    try:
        return float(raw)
    except ValueError:
        pass
    if raw in mapping:
        return float(mapping[raw])
    if raw.startswith("十") and len(raw) == 2:
        return 10 + mapping.get(raw[1], 0)
    if raw.endswith("十") and len(raw) == 2:
        return mapping.get(raw[0], 0) * 10
    if "十" in raw and len(raw) == 3:
        return mapping.get(raw[0], 0) * 10 + mapping.get(raw[2], 0)
    return None


class WriteRegistry:
    def __init__(self, filter_values: dict[str, list[str]] | None = None):
        self.filter_values = filter_values or {}
        self.actions = {a.name: a for a in self._build_actions()}

    @staticmethod
    def _build_actions() -> list[WriteAction]:
        return [
            WriteAction(
                name="update_order_status",
                title="修改订单状态（orders.status）",
                description="修改指定订单编号在订单主表中的状态。",
                tables=("orders",),
                target_table="orders",
                target_field="status",
                params=(
                    WriteParam("order_no", "string", "订单编号，例如 SO20250100001"),
                    WriteParam("status", "enum", "新状态", enum=STATUS_VALUES),
                    WriteParam("reason", "string", "变更原因", required=False, max_length=200),
                ),
                examples=("把订单 SO20250100001 标记为已取消",),
            ),
            WriteAction(
                name="update_product_price",
                title="修改产品主数据价格（products.unit_price）",
                description="修改产品主数据中的标准单价；不会修改历史订单明细的成交价。",
                tables=("products",),
                target_table="products",
                target_field="unit_price",
                params=(
                    WriteParam("product_name", "string", "产品名称"),
                    WriteParam("price", "float", "新单价（元）", minimum=0.01, maximum=1_000_000_000),
                ),
                examples=("把数据中台的价格调整为 300000",),
            ),
            WriteAction(
                name="update_product_stock",
                title="修改产品库存（products.stock）",
                description="修改产品主数据库存；订单明细不单独保存库存。",
                tables=("products",),
                target_table="products",
                target_field="stock",
                params=(
                    WriteParam("product_name", "string", "产品名称"),
                    WriteParam("mode", "enum", "调整方式", enum=STOCK_MODES, required=False),
                    WriteParam("quantity", "int", "数量", minimum=0, maximum=1_000_000_000),
                ),
                examples=("把数据中台的库存增加 10", "把数据中台库存改为 100"),
            ),
            WriteAction(
                name="update_customer_level",
                title="修改客户等级（customers.level）",
                description="修改客户主数据中的等级 A/B/C。",
                tables=("customers",),
                target_table="customers",
                target_field="level",
                params=(
                    WriteParam("customer_name", "string", "客户名称"),
                    WriteParam("level", "enum", "新等级", enum=CUSTOMER_LEVELS),
                ),
                examples=("把客户 互联网企业01 的等级改为 A 级",),
            ),
        ]

    def list_actions(self) -> list[dict[str, Any]]:
        return [a.to_dict() for a in self.actions.values()]

    def get(self, name: str) -> WriteAction | None:
        return self.actions.get(name)

    # ------------------------------------------------------------ params
    def validate_params(self, action: WriteAction, raw: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(raw, dict):
            raise AppError("写操作参数必须是 JSON 对象", status_code=400)
        clean: dict[str, Any] = {}
        for param in action.params:
            value = raw.get(param.name)
            if isinstance(value, str):
                value = value.strip()
            if value is None or value == "":
                if param.required:
                    raise AppError(f"缺少参数: {param.name}", status_code=400)
                if param.name == "mode":
                    clean[param.name] = "set"
                continue
            if param.type == "enum":
                candidate = str(value).lower() if param.name != "level" else str(value).upper()
                allowed = tuple(v.lower() for v in (param.enum or ()))
                if candidate.lower() not in allowed:
                    raise AppError(
                        f"参数 {param.name} 取值无效，可选: {', '.join(param.enum or ())}",
                        status_code=400,
                    )
                clean[param.name] = candidate
            elif param.type == "int":
                try:
                    number = int(value)
                except (TypeError, ValueError) as exc:
                    raise AppError(f"参数 {param.name} 必须是整数", status_code=400) from exc
                if param.minimum is not None:
                    number = max(int(param.minimum), number)
                if param.maximum is not None:
                    number = min(int(param.maximum), number)
                clean[param.name] = number
            elif param.type == "float":
                try:
                    number = float(value)
                except (TypeError, ValueError) as exc:
                    raise AppError(f"参数 {param.name} 必须是数字", status_code=400) from exc
                if param.minimum is not None and number < param.minimum:
                    raise AppError(f"{param.name} 不能小于 {param.minimum}", status_code=400)
                if param.maximum is not None and number > param.maximum:
                    raise AppError(f"{param.name} 不能大于 {param.maximum}", status_code=400)
                clean[param.name] = round(number, 2)
            elif param.type == "string":
                text_value = str(value).replace("\x00", "").strip()[: param.max_length]
                if not text_value:
                    if param.required:
                        raise AppError(f"参数 {param.name} 不能为空", status_code=400)
                    continue
                clean[param.name] = text_value
            else:
                raise AppError(f"不支持的参数类型: {param.type}", status_code=400)

        if action.name == "update_order_status":
            order_no = str(clean.get("order_no", ""))
            if not re.match(r"^SO\d{6,}$", order_no, re.I):
                raise AppError("订单编号格式应为 SO + 数字，例如 SO20250100001", status_code=400)
            clean["order_no"] = order_no.upper()
        if action.name == "update_product_stock":
            clean.setdefault("mode", "set")
            if clean["mode"] not in STOCK_MODES:
                raise AppError("库存调整方式必须是 set/increase/decrease", status_code=400)
        return clean

    # ------------------------------------------------------------ rule select
    def rule_select(self, question: str) -> WriteSelection | None:
        compact = re.sub(r"\s+", "", question or "")
        if not compact:
            return None

        # 1) 订单状态
        order_match = re.search(r"SO\d{6,}", compact, re.I)
        if order_match:
            status = self._extract_status(compact)
            if status:
                return WriteSelection(
                    action="update_order_status",
                    params={"order_no": order_match.group(0).upper(), "status": status},
                    confidence=0.96,
                    reason=f"订单 {order_match.group(0)} 状态改为 {status}",
                )

        product_name = self._find_value("product", compact)
        customer_name = self._find_value("customer", compact)

        # 2) 产品价格
        if product_name and any(k in compact for k in ("价格", "单价", "售价", "调价", "改价")):
            price_match = re.search(
                r"(?:改为|调整为|调为|设为|调到|调价到|调价至|价格|单价|售价)"
                r"\s*([0-9]+(?:\.[0-9]+)?|[一二三四五六七八九十]+)\s*(万)?",
                compact,
            )
            if price_match:
                number = _cn_number(price_match.group(1))
                if number is not None and number >= 0:
                    if price_match.group(2):
                        number *= 10000
                    return WriteSelection(
                        action="update_product_price",
                        params={"product_name": product_name, "price": round(number, 2)},
                        confidence=0.95,
                        reason=f"{product_name} 价格改为 {number}",
                    )

        # 3) 产品库存
        if product_name and "库存" in compact:
            set_match = re.search(r"库存(?:改为|调整为|设为|修改为|调为)\s*(\d+)", compact)
            inc_match = re.search(r"库存(?:增加|加|补|入库)\s*(\d+)", compact)
            dec_match = re.search(r"库存(?:减少|减|扣|出库)\s*(\d+)", compact)
            if set_match:
                return WriteSelection(
                    "update_product_stock",
                    {"product_name": product_name, "mode": "set",
                     "quantity": int(set_match.group(1))},
                    0.95, "设置库存",
                )
            if inc_match:
                return WriteSelection(
                    "update_product_stock",
                    {"product_name": product_name, "mode": "increase",
                     "quantity": int(inc_match.group(1))},
                    0.95, "增加库存",
                )
            if dec_match:
                return WriteSelection(
                    "update_product_stock",
                    {"product_name": product_name, "mode": "decrease",
                     "quantity": int(dec_match.group(1))},
                    0.95, "减少库存",
                )

        # 4) 客户等级
        if customer_name and any(k in compact for k in ("等级", "级别", "升级")):
            level_match = re.search(r"([ABC])\s*级", compact, re.I)
            if not level_match:
                level_match = re.search(
                    r"(?:等级|级别)(?:改为|调整为|设为|升级为)\s*([ABC])", compact, re.I
                )
            if level_match:
                return WriteSelection(
                    "update_customer_level",
                    {"customer_name": customer_name, "level": level_match.group(1).upper()},
                    0.95,
                    f"{customer_name} 等级改为 {level_match.group(1).upper()}",
                )

        return None

    @staticmethod
    def _extract_status(q: str) -> str | None:
        if "已退款" in q or "退款" in q:
            return "refunded"
        if "已取消" in q or "取消" in q:
            return "cancelled"
        if "已完成" in q or "完成" in q:
            return "completed"
        if "待付款" in q or "未付款" in q:
            return "pending"
        return None

    def _find_value(self, key: str, question: str) -> str | None:
        # question 可能是去掉空格的紧凑文本；产品名如“BI 报表平台”需要同样归一化
        compact_question = re.sub(r"\s+", "", question or "")
        values = self.filter_values.get(key) or []
        for value in sorted((str(v) for v in values), key=len, reverse=True):
            normalized = re.sub(r"\s+", "", value)
            if normalized and normalized in compact_question:
                return value
        return None

    # ------------------------------------------------------------ preview
    def preview_sql(self, action: WriteAction, params: dict[str, Any]) -> str:
        if action.name == "update_order_status":
            return (
                f"UPDATE orders SET status = {_quote(params['status'])} "
                f"WHERE order_no = {_quote(params['order_no'])}"
            )
        if action.name == "update_product_price":
            return (
                f"UPDATE products SET unit_price = {params['price']} "
                f"WHERE name = {_quote(params['product_name'])}"
            )
        if action.name == "update_product_stock":
            mode = params.get("mode", "set")
            qty = params["quantity"]
            if mode == "increase":
                expr = f"stock + {qty}"
            elif mode == "decrease":
                expr = f"stock - {qty}"
            else:
                expr = str(qty)
            return (
                f"UPDATE products SET stock = {expr} "
                f"WHERE name = {_quote(params['product_name'])}"
            )
        if action.name == "update_customer_level":
            return (
                f"UPDATE customers SET level = {_quote(params['level'])} "
                f"WHERE name = {_quote(params['customer_name'])}"
            )
        return ""
