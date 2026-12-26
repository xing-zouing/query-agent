#!/usr/bin/env python3
"""创建/更新 AISQL 内部账号。

用法：
    python -m scripts.create_user --username alice --role editor
    python -m scripts.create_user --username bob --role viewer --password '...'
"""
from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.auth.service import AuthService, ROLES
from app.core.config import get_settings
from app.db.engine import get_app_engine, init_app_db


def main() -> None:
    parser = argparse.ArgumentParser(description="创建或更新 AISQL 用户")
    parser.add_argument("--username", required=True)
    parser.add_argument("--role", choices=sorted(ROLES), default="viewer")
    parser.add_argument("--password", default="")
    args = parser.parse_args()

    password = args.password or getpass.getpass("请输入密码（至少 8 位）: ")
    settings = get_settings()
    init_app_db(settings)
    auth = AuthService(get_app_engine(settings), settings)
    user = auth.upsert_user(args.username, password, args.role)
    print(f"用户已就绪: username={user.username} role={user.role}")


if __name__ == "__main__":
    main()
