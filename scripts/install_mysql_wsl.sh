#!/usr/bin/env bash
# AISQL WSL/Ubuntu MySQL 一键安装脚本
# 用法（需要 sudo 密码）：
#   sudo bash /home/yxk/AISQL/scripts/install_mysql_wsl.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ "$(id -u)" -ne 0 ]; then
  echo "请使用 sudo 运行：sudo bash $0"
  exit 1
fi

echo "[1/4] 安装 mysql-server ..."
apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y mysql-server

echo "[2/4] 启动 MySQL ..."
mkdir -p /var/run/mysqld
chown mysql:mysql /var/run/mysqld

if ! service mysql start; then
  echo "MySQL 启动失败，错误日志："
  tail -80 /var/log/mysql/error.log 2>/dev/null || true
  exit 1
fi

for _ in $(seq 1 30); do
  if mysqladmin ping --silent >/dev/null 2>&1; then
    break
  fi
  sleep 1
done

if ! mysqladmin ping --silent >/dev/null 2>&1; then
  echo "MySQL 未就绪，错误日志："
  tail -80 /var/log/mysql/error.log 2>/dev/null || true
  exit 1
fi

echo "[3/4] 创建 aisql / aisql_app 数据库与项目账号 ..."
mysql < "${SCRIPT_DIR}/setup_mysql.sql"

echo "[4/4] 完成，版本信息："
mysql -e "SELECT VERSION() AS mysql_version;"
mysql -e "SHOW DATABASES LIKE 'aisql%';"

echo
echo "下一步（普通用户，不要加 sudo）："
echo "  cd /home/yxk/AISQL"
echo "  source .venv/bin/activate"
echo "  python -m scripts.bootstrap --reset"
echo "  bash scripts/start.sh"
