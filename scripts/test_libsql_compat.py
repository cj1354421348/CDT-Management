#!/usr/bin/env python3
"""libSQL 兼容层与 CDT_MASTER_KEY 解析的单元测试。

不需要真实 Turso 账号，也不需要安装 libsql 扩展：用假连接验证事务锁、
行对象和游标行为；密钥解析测试只依赖标准库。

跑法：python scripts/test_libsql_compat.py
"""

from __future__ import annotations

import base64
import os
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import libsql_compat  # noqa: E402
from app import security  # noqa: E402


class FakeCursor:
    def __init__(self, rows=None, lastrowid=None, rowcount=0, description=None):
        self._rows = list(rows or [])
        self._pos = 0
        self.lastrowid = lastrowid
        self.rowcount = rowcount
        self.description = description
        self.script = None

    def fetchall(self):
        rows = self._rows[self._pos:]
        self._pos = len(self._rows)
        return rows or None

    def fetchone(self):
        if self._pos >= len(self._rows):
            return None
        row = self._rows[self._pos]
        self._pos += 1
        return row

    def executescript(self, script):
        self.script = script
        return self


class FakeRawConnection:
    def __init__(self):
        self.calls = []
        self.sync_calls = 0
        self.closed = False
        self.script = None

    def sync(self):
        self.sync_calls += 1

    def execute(self, sql, params=()):
        self.calls.append((sql, tuple(params)))
        if sql.lstrip().upper().startswith("SELECT"):
            return FakeCursor(rows=[(1, "a")], description=(("id",), ("name",)))
        return FakeCursor(lastrowid=7, rowcount=1)

    def cursor(self):
        raw = self

        class _Cursor:
            def executescript(self, script):
                raw.script = script
                return self

        return _Cursor()

    def commit(self):
        self.calls.append(("COMMIT()", ()))

    def rollback(self):
        self.calls.append(("ROLLBACK()", ()))

    def close(self):
        self.closed = True


class FakeEmptyNamesRaw(FakeRawConnection):
    """模拟远程 describe 不带列名：列数正确但 column.name 为空。"""

    def execute(self, sql, params=()):
        self.calls.append((sql, tuple(params)))
        upper = sql.lstrip().upper()
        if upper.startswith("PRAGMA TABLE_INFO"):
            return FakeCursor(
                rows=[(0, "key", "TEXT", 0, None, 0), (1, "value", "TEXT", 0, None, 0)]
            )
        if upper.startswith("SELECT"):
            return FakeCursor(
                rows=[("a", "b")],
                description=(("", None, None, None, None, None, None),
                             ("", None, None, None, None, None, None)),
            )
        return FakeCursor(lastrowid=7, rowcount=1)


class LibsqlCompatTest(unittest.TestCase):
    def test_row_mapping_and_index(self):
        row = libsql_compat._Row(("id", "label"), (7, "测试"))
        self.assertEqual(row["id"], 7)
        self.assertEqual(row[1], "测试")
        self.assertEqual(dict(row), {"id": 7, "label": "测试"})
        self.assertEqual(row.get("missing", "x"), "x")
        with self.assertRaises(IndexError):
            _ = row["missing"]
        upper = libsql_compat._Row(("KEY", "VALUE"), ("a", "b"))
        self.assertEqual(upper["key"], "a")
        self.assertEqual(upper["value"], "b")

    def test_cursor_fetch_all_and_iteration(self):
        cur = libsql_compat._LibsqlCursor(
            ("id", "name"), [(1, "a"), (2, "b")], 2, 2
        )
        first = cur.fetchone()
        self.assertIsNotNone(first)
        self.assertEqual(first["name"], "a")
        rest = cur.fetchall()
        self.assertEqual([row["name"] for row in rest], ["b"])
        self.assertEqual(cur.fetchall(), [])

        cur2 = libsql_compat._LibsqlCursor(("id",), [(3,), (4,)], None, 0)
        self.assertEqual([row["id"] for row in cur2], [3, 4])

    def test_stmt_kind(self):
        self.assertEqual(libsql_compat._stmt_kind("  BEGIN IMMEDIATE"), "begin")
        self.assertEqual(libsql_compat._stmt_kind("COMMIT"), "end")
        self.assertEqual(libsql_compat._stmt_kind("rollback"), "end")
        self.assertEqual(libsql_compat._stmt_kind("ROLLBACK TO save1"), "")
        self.assertEqual(libsql_compat._stmt_kind("SELECT 1"), "")

    def test_transaction_lock_and_script(self):
        raw = FakeRawConnection()
        fake_libsql = types.SimpleNamespace(connect=lambda *a, **k: raw)
        with mock.patch.dict(sys.modules, {"libsql": fake_libsql}):
            conn = libsql_compat.LibsqlConnection("libsql://x", "tok")

        self.assertEqual(raw.sync_calls, 0)
        conn.executescript("CREATE TABLE t(id INTEGER)")
        self.assertEqual(raw.script, "CREATE TABLE t(id INTEGER)")

        conn.execute("BEGIN")
        self.assertTrue(conn.in_transaction)
        self.assertEqual(conn.execute("INSERT INTO t VALUES(?)", (1,)).lastrowid, 7)

        started = threading.Event()
        finished = threading.Event()

        def worker():
            started.set()
            conn.execute("SELECT 1")
            finished.set()

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        self.assertTrue(started.wait(1.0))
        time.sleep(0.1)
        self.assertFalse(finished.is_set(), "事务期间其他线程不应进入连接")

        conn.execute("COMMIT")
        self.assertFalse(conn.in_transaction)
        self.assertTrue(finished.wait(1.0), "COMMIT 后等待的线程应能继续")
        thread.join(1.0)

    def test_empty_description_names_fallback(self):
        raw = FakeEmptyNamesRaw()
        fake_libsql = types.SimpleNamespace(connect=lambda *a, **k: raw)
        with mock.patch.dict(sys.modules, {"libsql": fake_libsql}):
            conn = libsql_compat.LibsqlConnection("libsql://x", "tok")

        row = conn.execute("SELECT key, value FROM settings").fetchone()
        self.assertEqual(row["key"], "a")
        self.assertEqual(row["value"], "b")

        row = conn.execute("SELECT * FROM settings").fetchone()
        self.assertEqual(row["key"], "a")
        self.assertEqual(row["value"], "b")

    def test_master_key_env_base64_and_hex(self):
        key = bytes(range(32))
        b64 = base64.b64encode(key).decode()
        hex_key = key.hex()

        with mock.patch.dict(os.environ, {"CDT_MASTER_KEY": b64}, clear=False):
            self.assertEqual(security._master_key_from_env(), key)
        with mock.patch.dict(os.environ, {"CDT_MASTER_KEY": hex_key}, clear=False):
            self.assertEqual(security._master_key_from_env(), key)
        with mock.patch.dict(os.environ, {"CDT_MASTER_KEY": "not-a-key"}, clear=False):
            with self.assertRaises(RuntimeError):
                security._master_key_from_env()
        with mock.patch.dict(os.environ, {"CDT_MASTER_KEY": "abcd"}, clear=False):
            with self.assertRaises(RuntimeError):
                security._master_key_from_env()


if __name__ == "__main__":
    unittest.main()
