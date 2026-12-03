#!/usr/bin/env python3
"""建立或重設管理者帳號（預設 John）。

密碼由 secrets 隨機產生，只在終端機顯示這一次；資料庫只存 PBKDF2 雜湊。
首次登入會被強制修改密碼。

用法：
    .venv/bin/python scripts/create_admin.py            # 建立 John（已存在則重設密碼）
    .venv/bin/python scripts/create_admin.py --username John
"""

from __future__ import annotations

import argparse
import secrets
import string
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import auth_store  # noqa: E402


def generate_password(length: int = 20) -> str:
    alphabet = string.ascii_letters + string.digits + "!@#%^*-_=+"
    while True:
        pw = "".join(secrets.choice(alphabet) for _ in range(length))
        if auth_store.validate_password(pw) is None:
            return pw


def main() -> int:
    parser = argparse.ArgumentParser(description="建立或重設管理者")
    parser.add_argument("--username", default="John")
    args = parser.parse_args()

    auth_store.init_db()
    password = generate_password()
    auth_store.create_admin(args.username, password, must_change_pw=True)
    print(f"管理者帳號：{args.username}")
    print(f"一次性初始密碼：{password}")
    print("請立即登入並修改密碼。此密碼不會再次顯示，也沒有存在任何檔案中。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
