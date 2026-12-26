-- AISQL 本地 MySQL 初始化（数据库 + 项目账号）
-- 适用于 WSL / 本机开发环境；生产请更换强密码并限制来源主机。
-- 执行方式：
--   sudo mysql < scripts/setup_mysql.sql
-- 之后运行：
--   python -m scripts.bootstrap --reset

CREATE DATABASE IF NOT EXISTS aisql
  DEFAULT CHARACTER SET utf8mb4
  DEFAULT COLLATE utf8mb4_unicode_ci;

CREATE DATABASE IF NOT EXISTS aisql_app
  DEFAULT CHARACTER SET utf8mb4
  DEFAULT COLLATE utf8mb4_unicode_ci;

-- PyMySQL 在当前环境未安装 cryptography，使用 mysql_native_password 兼容性最好。
-- MySQL 8.0 仍支持该插件；如果使用 MySQL 8.4+，可改为默认插件并安装 cryptography。
CREATE USER IF NOT EXISTS 'aisql'@'localhost'
  IDENTIFIED WITH mysql_native_password BY 'aisql';
CREATE USER IF NOT EXISTS 'aisql'@'127.0.0.1'
  IDENTIFIED WITH mysql_native_password BY 'aisql';

ALTER USER 'aisql'@'localhost'
  IDENTIFIED WITH mysql_native_password BY 'aisql';
ALTER USER 'aisql'@'127.0.0.1'
  IDENTIFIED WITH mysql_native_password BY 'aisql';

GRANT ALL PRIVILEGES ON aisql.* TO 'aisql'@'localhost';
GRANT ALL PRIVILEGES ON aisql.* TO 'aisql'@'127.0.0.1';
GRANT ALL PRIVILEGES ON aisql_app.* TO 'aisql'@'localhost';
GRANT ALL PRIVILEGES ON aisql_app.* TO 'aisql'@'127.0.0.1';

FLUSH PRIVILEGES;

SELECT 'AISQL MySQL setup done' AS status;
