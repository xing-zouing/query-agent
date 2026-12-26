-- AISQL 演示业务库 MySQL DDL（参考）
-- 说明：python -m scripts.bootstrap 会自动建表并写入演示数据；
--       本文件用于手工建库、审阅表结构或接入已有 MySQL 实例。
-- 执行：mysql -uroot -p < scripts/init_mysql.sql

CREATE DATABASE IF NOT EXISTS aisql
  DEFAULT CHARACTER SET utf8mb4
  DEFAULT COLLATE utf8mb4_unicode_ci;

USE aisql;

CREATE TABLE IF NOT EXISTS regions (
  id INT PRIMARY KEY,
  name VARCHAR(32) NOT NULL UNIQUE COMMENT '大区名称',
  manager VARCHAR(32) NOT NULL COMMENT '大区负责人'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='销售大区维度表';

CREATE TABLE IF NOT EXISTS customers (
  id INT PRIMARY KEY,
  name VARCHAR(64) NOT NULL COMMENT '客户名称',
  industry VARCHAR(32) NOT NULL COMMENT '所属行业',
  region_id INT NOT NULL COMMENT '所属大区',
  level VARCHAR(2) NOT NULL COMMENT '客户等级 A/B/C',
  created_at DATE NOT NULL COMMENT '建档日期',
  contact VARCHAR(32) NOT NULL COMMENT '联系人',
  KEY ix_customers_region_id (region_id),
  CONSTRAINT fk_customers_region FOREIGN KEY (region_id) REFERENCES regions (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='客户主数据';

CREATE TABLE IF NOT EXISTS categories (
  id INT PRIMARY KEY,
  name VARCHAR(32) NOT NULL UNIQUE COMMENT '品类名称'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='产品品类';

CREATE TABLE IF NOT EXISTS products (
  id INT PRIMARY KEY,
  name VARCHAR(64) NOT NULL COMMENT '产品名称',
  category_id INT NOT NULL COMMENT '品类',
  unit_price DECIMAL(12,2) NOT NULL COMMENT '标准单价',
  cost DECIMAL(12,2) NOT NULL COMMENT '单位成本',
  stock INT NOT NULL COMMENT '库存',
  status VARCHAR(16) NOT NULL COMMENT 'active/inactive',
  KEY ix_products_category_id (category_id),
  CONSTRAINT fk_products_category FOREIGN KEY (category_id) REFERENCES categories (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='产品主数据';

CREATE TABLE IF NOT EXISTS employees (
  id INT PRIMARY KEY,
  name VARCHAR(32) NOT NULL,
  department VARCHAR(32) NOT NULL,
  title VARCHAR(32) NOT NULL,
  hire_date DATE NOT NULL,
  region_id INT NOT NULL,
  salary DECIMAL(12,2) NOT NULL,
  KEY ix_employees_region_id (region_id),
  CONSTRAINT fk_employees_region FOREIGN KEY (region_id) REFERENCES regions (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='员工与销售组织';

CREATE TABLE IF NOT EXISTS orders (
  id INT PRIMARY KEY,
  order_no VARCHAR(32) NOT NULL UNIQUE COMMENT '订单编号',
  customer_id INT NOT NULL,
  employee_id INT NOT NULL,
  order_date DATE NOT NULL,
  status VARCHAR(16) NOT NULL COMMENT 'completed/pending/cancelled/refunded',
  channel VARCHAR(16) NOT NULL COMMENT '线上/线下/渠道',
  KEY ix_orders_order_date (order_date),
  KEY ix_orders_customer_id (customer_id),
  KEY ix_orders_employee_id (employee_id),
  CONSTRAINT fk_orders_customer FOREIGN KEY (customer_id) REFERENCES customers (id),
  CONSTRAINT fk_orders_employee FOREIGN KEY (employee_id) REFERENCES employees (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='订单主表';

CREATE TABLE IF NOT EXISTS order_items (
  id INT PRIMARY KEY,
  order_id INT NOT NULL,
  product_id INT NOT NULL,
  quantity INT NOT NULL,
  unit_price DECIMAL(12,2) NOT NULL,
  discount DECIMAL(5,2) NOT NULL COMMENT '折扣率 0~0.3',
  KEY ix_order_items_order_id (order_id),
  KEY ix_order_items_product_id (product_id),
  CONSTRAINT fk_items_order FOREIGN KEY (order_id) REFERENCES orders (id),
  CONSTRAINT fk_items_product FOREIGN KEY (product_id) REFERENCES products (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='订单明细';

CREATE TABLE IF NOT EXISTS payments (
  id INT PRIMARY KEY,
  order_id INT NOT NULL,
  paid_at DATETIME NOT NULL,
  amount DECIMAL(12,2) NOT NULL,
  method VARCHAR(16) NOT NULL,
  status VARCHAR(16) NOT NULL,
  KEY ix_payments_order_id (order_id),
  CONSTRAINT fk_payments_order FOREIGN KEY (order_id) REFERENCES orders (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='回款记录';

-- 说明：
-- 1. python -m scripts.bootstrap --reset 会删除并重建上述表、写入演示数据。
-- 2. 生产环境请使用只读账号连接业务库，并将写操作与智能体隔离。
-- 3. 金额字段使用 DECIMAL；演示 SQLite 库使用 FLOAT，仅用于演示。
