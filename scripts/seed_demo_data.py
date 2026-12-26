#!/usr/bin/env python3
"""生成演示用企业销售数据集（确定性随机，可重复）。

默认写入 BUSINESS_DB_URL 指向的库；支持 SQLite / MySQL。
用法：
    python scripts/seed_demo_data.py [--reset]
"""
from __future__ import annotations

import argparse
import datetime as dt
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import (
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    inspect,
    text,
)
from sqlalchemy.engine import Engine

from app.core.config import get_settings
from app.core.logging import get_logger, setup_logging
from app.db.engine import get_business_engine

logger = get_logger(__name__)

metadata = MetaData()

regions = Table(
    "regions", metadata,
    Column("id", Integer, primary_key=True),
    Column("name", String(32), nullable=False, unique=True),
    Column("manager", String(32), nullable=False),
)

customers = Table(
    "customers", metadata,
    Column("id", Integer, primary_key=True),
    Column("name", String(64), nullable=False),
    Column("industry", String(32), nullable=False),
    Column("region_id", Integer, ForeignKey("regions.id"), nullable=False),
    Column("level", String(2), nullable=False),
    Column("created_at", Date, nullable=False),
    Column("contact", String(32), nullable=False),
)

categories = Table(
    "categories", metadata,
    Column("id", Integer, primary_key=True),
    Column("name", String(32), nullable=False, unique=True),
)

products = Table(
    "products", metadata,
    Column("id", Integer, primary_key=True),
    Column("name", String(64), nullable=False),
    Column("category_id", Integer, ForeignKey("categories.id"), nullable=False),
    Column("unit_price", Float, nullable=False),
    Column("cost", Float, nullable=False),
    Column("stock", Integer, nullable=False),
    Column("status", String(16), nullable=False),
)

employees = Table(
    "employees", metadata,
    Column("id", Integer, primary_key=True),
    Column("name", String(32), nullable=False),
    Column("department", String(32), nullable=False),
    Column("title", String(32), nullable=False),
    Column("hire_date", Date, nullable=False),
    Column("region_id", Integer, ForeignKey("regions.id"), nullable=False),
    Column("salary", Float, nullable=False),
)

orders = Table(
    "orders", metadata,
    Column("id", Integer, primary_key=True),
    Column("order_no", String(32), nullable=False, unique=True),
    Column("customer_id", Integer, ForeignKey("customers.id"), nullable=False),
    Column("employee_id", Integer, ForeignKey("employees.id"), nullable=False),
    Column("order_date", Date, nullable=False),
    Column("status", String(16), nullable=False),
    Column("channel", String(16), nullable=False),
)

order_items = Table(
    "order_items", metadata,
    Column("id", Integer, primary_key=True),
    Column("order_id", Integer, ForeignKey("orders.id"), nullable=False),
    Column("product_id", Integer, ForeignKey("products.id"), nullable=False),
    Column("quantity", Integer, nullable=False),
    Column("unit_price", Float, nullable=False),
    Column("discount", Float, nullable=False),
)

payments = Table(
    "payments", metadata,
    Column("id", Integer, primary_key=True),
    Column("order_id", Integer, ForeignKey("orders.id"), nullable=False),
    Column("paid_at", DateTime, nullable=False),
    Column("amount", Float, nullable=False),
    Column("method", String(16), nullable=False),
    Column("status", String(16), nullable=False),
)

Index("ix_orders_order_date", orders.c.order_date)
Index("ix_orders_customer_id", orders.c.customer_id)
Index("ix_order_items_order_id", order_items.c.order_id)
Index("ix_order_items_product_id", order_items.c.product_id)
Index("ix_payments_order_id", payments.c.order_id)

REGIONS = [
    ("华东大区", "陈明"), ("华南大区", "林晓"), ("华北大区", "赵磊"),
    ("华中大区", "周洁"), ("西南大区", "杨帆"), ("东北大区", "孙悦"),
]
INDUSTRIES = ["互联网", "制造业", "金融", "零售", "医疗", "教育", "能源", "物流"]
LEVELS = ["A", "B", "C"]
CHANNELS = ["线上", "线下", "渠道"]
PAY_METHODS = ["支付宝", "微信", "银行转账"]
PRODUCTS = {
    "软件产品": [("数据中台", 280000), ("BI 报表平台", 68000), ("CRM 系统", 45000),
                 ("ERP 系统", 120000), ("协同办公套件", 32000), ("数据治理平台", 98000)],
    "硬件设备": [("机架服务器", 42000), ("图形工作站", 28000), ("网络交换机", 12000),
                 ("存储阵列", 86000), ("边缘网关", 9800), ("工业平板", 5600)],
    "云服务": [("云主机年包", 18000), ("对象存储包", 6000), ("容器服务", 24000),
               ("云数据库服务", 36000), ("CDN 加速包", 8000), ("云安全防护", 15000)],
    "技术服务": [("实施交付服务", 50000), ("运维托管服务", 36000), ("定制开发服务", 90000),
                 ("数据迁移服务", 26000), ("架构咨询服务", 42000), ("安全审计服务", 30000)],
    "配件耗材": [("企业级固态硬盘", 2200), ("服务器内存条", 1800), ("冗余电源模块", 1500),
                 ("标准机柜", 3200), ("网络线缆包", 600), ("散热组件", 900)],
    "培训服务": [("数据分析训练营", 6800), ("SQL 实战课程", 3980), ("管理驾驶舱课程", 5200),
                 ("安全合规培训", 4600), ("产品认证课", 3200), ("客户成功工作坊", 8800)],
}
EMPLOYEE_NAMES = [
    "张伟", "王芳", "李强", "刘洋", "陈静", "杨涛", "赵敏", "黄磊", "周婷", "吴昊",
    "徐娜", "孙鹏", "胡雪", "朱峰", "高洁", "林浩", "何静", "郭强", "马丽", "罗军",
]
DEPARTMENTS = ["销售部", "售前部", "客户成功部", "技术部", "财务部"]


def _weighted_choice(rng: random.Random, values: list[str], weights: list[float]) -> str:
    return rng.choices(values, weights=weights, k=1)[0]


def seed(engine: Engine, reset: bool = False) -> dict:
    if reset:
        logger.info("dropping all demo tables ...")
        metadata.drop_all(engine)
    metadata.create_all(engine)

    inspector = inspect(engine)
    if inspector.has_table("orders"):
        with engine.connect() as conn:
            existing = int(conn.execute(text("SELECT COUNT(*) FROM orders")).scalar() or 0)
        if existing > 0:
            logger.info("demo data already exists (orders=%d), skip. use --reset to rebuild", existing)
            return {"skipped": True, "orders": existing}

    rng = random.Random(42)
    with engine.begin() as conn:
        conn.execute(regions.insert(), [
            {"id": i, "name": name, "manager": manager}
            for i, (name, manager) in enumerate(REGIONS, start=1)
        ])

        customer_rows = []
        base_date = dt.date(2023, 1, 1)
        for i in range(1, 61):
            industry = rng.choice(INDUSTRIES)
            level = _weighted_choice(rng, LEVELS, [0.15, 0.35, 0.5])
            created = base_date + dt.timedelta(days=rng.randint(0, 1275))
            customer_rows.append({
                "id": i,
                "name": f"{industry}企业{i:02d}",
                "industry": industry,
                "region_id": rng.randint(1, len(REGIONS)),
                "level": level,
                "created_at": created,
                "contact": f"联系人{i:02d}",
            })
        conn.execute(customers.insert(), customer_rows)

        category_rows = [
            {"id": i, "name": name} for i, name in enumerate(PRODUCTS.keys(), start=1)
        ]
        conn.execute(categories.insert(), category_rows)

        product_rows = []
        product_price: dict[int, float] = {}
        pid = 1
        for category_id, (_, items) in enumerate(PRODUCTS.items(), start=1):
            for name, base_price in items:
                price = round(base_price * rng.uniform(0.92, 1.08), 2)
                product_rows.append({
                    "id": pid,
                    "name": name,
                    "category_id": category_id,
                    "unit_price": price,
                    "cost": round(price * rng.uniform(0.55, 0.75), 2),
                    "stock": rng.choice([0, 3, 8, 15, 30, 80, 150, 260, 420]),
                    "status": "active" if rng.random() > 0.08 else "inactive",
                })
                product_price[pid] = price
                pid += 1
        conn.execute(products.insert(), product_rows)

        employee_rows = []
        for i, name in enumerate(EMPLOYEE_NAMES, start=1):
            department = rng.choices(
                DEPARTMENTS, weights=[0.5, 0.15, 0.15, 0.1, 0.1], k=1
            )[0]
            title = {
                "销售部": rng.choice(["销售代表", "高级销售", "销售经理"]),
                "售前部": "售前顾问",
                "客户成功部": "客户成功经理",
                "技术部": "解决方案工程师",
                "财务部": "财务专员",
            }[department]
            employee_rows.append({
                "id": i,
                "name": name,
                "department": department,
                "title": title,
                "hire_date": dt.date(2018, 1, 1) + dt.timedelta(days=rng.randint(0, 2200)),
                "region_id": rng.randint(1, len(REGIONS)),
                "salary": round(rng.uniform(8000, 30000), 2),
            })
        conn.execute(employees.insert(), employee_rows)

        start_date = dt.date(2025, 1, 1)
        end_date = dt.date(2026, 10, 31)
        span = (end_date - start_date).days
        sales_employee_ids = [
            row["id"] for row in employee_rows if row["department"] == "销售部"
        ] or [1]

        order_rows = []
        item_rows = []
        payment_rows = []
        item_id = 1
        for order_id in range(1, 901):
            status = _weighted_choice(
                rng, ["completed", "cancelled", "pending", "refunded"],
                [0.78, 0.06, 0.10, 0.06],
            )
            order_date = start_date + dt.timedelta(days=rng.randint(0, span))
            order_no = f"SO{order_date.strftime('%Y%m')}{order_id:05d}"
            order_rows.append({
                "id": order_id,
                "order_no": order_no,
                "customer_id": rng.randint(1, 60),
                "employee_id": rng.choice(sales_employee_ids),
                "order_date": order_date,
                "status": status,
                "channel": rng.choice(CHANNELS),
            })

            n_items = rng.randint(1, 4)
            chosen = rng.sample(sorted(product_price.keys()), k=n_items)
            total = 0.0
            for product_id in chosen:
                qty = rng.randint(1, 8)
                discount = rng.choices(
                    [0.0, 0.05, 0.1, 0.15, 0.2], weights=[0.35, 0.25, 0.2, 0.12, 0.08], k=1
                )[0]
                unit_price = round(product_price[product_id] * rng.uniform(0.95, 1.03), 2)
                total += qty * unit_price * (1 - discount)
                item_rows.append({
                    "id": item_id,
                    "order_id": order_id,
                    "product_id": product_id,
                    "quantity": qty,
                    "unit_price": unit_price,
                    "discount": discount,
                })
                item_id += 1

            if status in ("completed", "refunded"):
                pay_status = "success" if status == "completed" else "failed"
                payment_rows.append({
                    "id": len(payment_rows) + 1,
                    "order_id": order_id,
                    "paid_at": dt.datetime.combine(
                        order_date + dt.timedelta(days=rng.randint(0, 5)),
                        dt.time(rng.randint(9, 18), rng.randint(0, 59)),
                    ),
                    "amount": round(total, 2),
                    "method": rng.choice(PAY_METHODS),
                    "status": pay_status,
                })
            elif status == "pending" and rng.random() < 0.4:
                payment_rows.append({
                    "id": len(payment_rows) + 1,
                    "order_id": order_id,
                    "paid_at": dt.datetime.combine(order_date, dt.time(10, 0)),
                    "amount": round(total, 2),
                    "method": rng.choice(PAY_METHODS),
                    "status": "pending",
                })

        conn.execute(orders.insert(), order_rows)
        conn.execute(order_items.insert(), item_rows)
        conn.execute(payments.insert(), payment_rows)

    logger.info(
        "seeded: customers=%d products=%d orders=%d items=%d payments=%d",
        len(customer_rows), len(product_rows), len(order_rows),
        len(item_rows), len(payment_rows),
    )
    return {
        "skipped": False,
        "customers": len(customer_rows),
        "products": len(product_rows),
        "employees": len(employee_rows),
        "orders": len(order_rows),
        "order_items": len(item_rows),
        "payments": len(payment_rows),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="初始化 AISQL 演示业务数据")
    parser.add_argument("--reset", action="store_true", help="删除并重建全部演示表")
    args = parser.parse_args()
    setup_logging(get_settings().log_level)
    engine = get_business_engine()
    result = seed(engine, reset=args.reset)
    print(result)


if __name__ == "__main__":
    main()
