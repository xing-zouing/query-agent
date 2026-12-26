"""业务表的中文语义描述。

这些描述既会注入 Text-to-SQL 的 Prompt，也会进入向量库用于表召回。
接入新库时可在 data/schema_descriptions.json 中覆盖/补充，格式：
{
  "orders": {"__desc__": "订单主表", "order_date": "下单日期"},
  ...
}
"""
from __future__ import annotations

DEFAULT_TABLE_DESCRIPTIONS: dict[str, dict[str, str]] = {
    "regions": {
        "__desc__": "销售大区维度表",
        "id": "大区ID",
        "name": "大区名称",
        "manager": "大区负责人",
    },
    "customers": {
        "__desc__": "客户主数据表（企业客户）",
        "id": "客户ID",
        "name": "客户名称",
        "industry": "所属行业",
        "region_id": "所属大区ID，关联 regions.id",
        "level": "客户等级：A(战略) / B(重点) / C(普通)",
        "created_at": "客户建档日期",
        "contact": "联系人",
    },
    "categories": {
        "__desc__": "产品品类维度表",
        "id": "品类ID",
        "name": "品类名称",
    },
    "products": {
        "__desc__": "产品/商品主数据表",
        "id": "产品ID",
        "name": "产品名称",
        "category_id": "品类ID，关联 categories.id",
        "unit_price": "标准销售单价（元）",
        "cost": "单位成本（元）",
        "stock": "当前库存数量",
        "status": "状态：active(在售) / inactive(停售)",
    },
    "employees": {
        "__desc__": "员工与销售组织表",
        "id": "员工ID",
        "name": "员工姓名",
        "department": "所属部门",
        "title": "职位",
        "hire_date": "入职日期",
        "region_id": "所属大区ID，关联 regions.id",
        "salary": "月薪（元）",
    },
    "orders": {
        "__desc__": "订单主表，每行一笔订单",
        "id": "订单ID",
        "order_no": "订单编号",
        "customer_id": "客户ID，关联 customers.id",
        "employee_id": "负责销售员工ID，关联 employees.id",
        "order_date": "下单日期",
        "status": "订单状态：completed(已完成) / pending(待付款) / cancelled(已取消) / refunded(已退款)",
        "channel": "下单渠道：线上 / 线下 / 渠道",
    },
    "order_items": {
        "__desc__": "订单明细表，每行一个产品行项目；销售额 = quantity * unit_price * (1 - discount)",
        "id": "明细ID",
        "order_id": "订单ID，关联 orders.id",
        "product_id": "产品ID，关联 products.id",
        "quantity": "购买数量",
        "unit_price": "成交单价（元）",
        "discount": "折扣率，0~0.3 之间的小数",
    },
    "payments": {
        "__desc__": "回款/支付记录表，仅已完成订单通常有成功回款",
        "id": "回款ID",
        "order_id": "订单ID，关联 orders.id",
        "paid_at": "支付时间",
        "amount": "回款金额（元）",
        "method": "支付方式：支付宝 / 微信 / 银行转账",
        "status": "回款状态：success / failed / pending",
    },
}

# 业务口径，注入 Prompt，避免模型按错误方式聚合
METRIC_DEFINITIONS = """
【关键业务口径】
1. 销售额/营收/GMV = SUM(order_items.quantity * order_items.unit_price * (1 - order_items.discount))。
2. 默认只统计 orders.status = 'completed'（已完成）的订单；用户明确要求其他状态时再调整。
3. 毛利 = 销售额 - SUM(order_items.quantity * products.cost)。需要关联 products 取成本。
4. 客单价 = 销售额 / 去重订单数。
5. 客户数默认指 customers 表去重客户数；活跃客户指统计期内有已完成订单的客户。
6. 日期字段：orders.order_date、payments.paid_at、customers.created_at、employees.hire_date。
7. 大区归属默认按客户所属大区（customers.region_id → regions），除非用户明确要求“按销售/员工归属”，才使用 employees.region_id。
8. 订单数按 COUNT(DISTINCT orders.id) 统计，避免订单明细一对多导致重复计数；客户数按 COUNT(DISTINCT customers.id)。
9. 金额统一保留 2 位小数；比率用百分比展示时保留 1~2 位小数。
10. 同比指与上一年同期比较（2025 年同比对应 2024 年）；如果数据不包含上一年，必须说明无法计算，不能用下一年、其他不完整年度或环比数据替代，也不要在结论中附带这类对比。
11. 回款/支付金额按 payments.paid_at 归属统计期间；销售额按 orders.order_date；两者不能混用。
""".strip()
