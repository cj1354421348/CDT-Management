#!/usr/bin/env python3
"""真实 Turso 集成测试（可选，默认跳过）。

请使用一个**专用测试数据库**，不要对生产库运行。脚本只创建并删除一张随机
命名的测试表，不会执行 init_db 或改动现有业务表。

环境变量：
  TURSO_TEST_URL   libsql://... 测试库地址
  TURSO_TEST_TOKEN 测试库 Auth Token
  CDT_MASTER_KEY   可选；不填时脚本生成临时密钥仅用于本次测试

跑法（任选一种）：
  python scripts/test_turso_integration.py
  python -m unittest scripts/test_turso_integration.py
"""

from __future__ import annotations

import base64
import os
import secrets
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TEST_URL = (os.environ.get("TURSO_TEST_URL") or "").strip()
TEST_TOKEN = (os.environ.get("TURSO_TEST_TOKEN") or "").strip()


def _run_integration() -> None:
    with tempfile.TemporaryDirectory(prefix="cdt-turso-test-") as tmp:
        os.environ["CDT_DATA_DIR"] = tmp
        os.environ["TURSO_DATABASE_URL"] = TEST_URL
        os.environ["TURSO_AUTH_TOKEN"] = TEST_TOKEN
        os.environ.setdefault(
            "CDT_MASTER_KEY", base64.b64encode(secrets.token_bytes(32)).decode()
        )

        from app import db, security  # noqa: E402

        table = "cdt_test_" + uuid.uuid4().hex[:12]
        conn = db.connect()
        try:
            conn.execute(
                f"CREATE TABLE {table} "
                "(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL)"
            )
            cur = conn.execute(f"INSERT INTO {table}(name) VALUES(?)", ("a",))
            row_id = int(cur.lastrowid or 0)
            assert row_id > 0, "lastrowid 应返回新插入的 id"

            row = db.query_one(
                f"SELECT id, name FROM {table} WHERE id=?", (row_id,)
            )
            assert row is not None
            assert dict(row) == {"id": row_id, "name": "a"}
            assert row["name"] == "a"

            conn.execute("BEGIN")
            conn.execute(f"INSERT INTO {table}(name) VALUES(?)", ("rollback",))
            conn.execute("ROLLBACK")
            count = db.query_one(f"SELECT COUNT(*) AS c FROM {table}")["c"]
            assert int(count) == 1, "ROLLBACK 后不应留下事务内的写入"

            conn.execute("BEGIN")
            conn.execute(f"INSERT INTO {table}(name) VALUES(?)", ("commit",))
            conn.execute("COMMIT")
            count = db.query_one(f"SELECT COUNT(*) AS c FROM {table}")["c"]
            assert int(count) == 2, "COMMIT 后应能看到事务内的写入"

            assert len(security.master_key()) == 32
            secret = security.encrypt("hello-turso")
            assert security.decrypt(secret) == "hello-turso"

            print("OK: Turso 集成测试通过")
        finally:
            if getattr(conn, "in_transaction", False):
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
            try:
                conn.execute(f"DROP TABLE IF EXISTS {table}")
            except Exception as exc:  # noqa: BLE001
                print(f"清理测试表失败（请手动删除 {table}）：{exc}", file=sys.stderr)
            conn.close()


class TursoIntegrationTest(unittest.TestCase):
    @unittest.skipUnless(TEST_URL and TEST_TOKEN, "未设置 TURSO_TEST_URL / TURSO_TEST_TOKEN")
    def test_turso_roundtrip(self):
        _run_integration()


if __name__ == "__main__":
    unittest.main()
