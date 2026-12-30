"""libSQL/Turso 兼容层。

libsql 的 Python 驱动 API 和 sqlite3 接近，但有两个差异：
1. 查询返回 tuple，没有实现 row_factory；
2. 连接对象不能安全地被多个线程同时使用。

这里把 libsql 连接包装成 sqlite3 风格的连接/游标，并用一把可重入锁把
整个进程的访问串行化。应用代码里已经有显式的 BEGIN/COMMIT/ROLLBACK，
包装层会在 BEGIN 时持有锁、在 COMMIT/ROLLBACK 时释放，保证一个事务
不会被其他线程的语句插进来。

连接直接走 Turso/libSQL 的远程协议：不创建本地数据库文件，所有读写都在
Turso，因此不需要持久卷或本地 replica。
"""

from __future__ import annotations

import re
import threading
from typing import Any, Iterable

_TX_RE = re.compile(r"^\s*(BEGIN|COMMIT|ROLLBACK|END)\b", re.IGNORECASE)


def _stmt_kind(sql: str) -> str:
    """识别显式事务边界语句；ROLLBACK TO 是保存点回滚，不结束事务。"""
    match = _TX_RE.match(sql)
    if not match:
        return ""
    word = match.group(1).upper()
    if word == "BEGIN":
        return "begin"
    if word == "ROLLBACK":
        rest = sql[match.end():].lstrip().upper()
        if rest.startswith("TO"):
            return ""
    return "end"


def _description_keys(description: Any) -> tuple[str, ...]:
    if not description:
        return ()
    keys: list[str] = []
    for item in description:
        if isinstance(item, str):
            keys.append(item)
        else:
            try:
                keys.append(str(item[0]))
            except Exception:  # noqa: BLE001
                keys.append(str(item))
    return tuple(keys)


class _Row:
    """提供 sqlite3.Row 的核心访问方式：row["col"]、row[0]、dict(row)。"""

    __slots__ = ("_keys", "_values", "_index")

    def __init__(self, keys: tuple[str, ...], values: tuple[Any, ...]):
        self._keys = keys
        self._values = values
        self._index = {key: idx for idx, key in enumerate(keys)}

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, str):
            try:
                idx = self._index[key]
            except KeyError as exc:
                raise IndexError(f"No item with key {key!r}") from exc
            return self._values[idx]
        return self._values[key]

    def __iter__(self):
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __contains__(self, key: Any) -> bool:
        if isinstance(key, str):
            return key in self._index
        return key in self._values

    def keys(self) -> list[str]:
        return list(self._keys)

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except (IndexError, KeyError):
            return default

    def __repr__(self) -> str:
        return f"Row({dict(zip(self._keys, self._values))!r})"


class _LibsqlCursor:
    """把一次 execute 的结果缓存在内存里，避免游标脱离连接锁后继续访问底层连接。"""

    arraysize = 1

    def __init__(
        self,
        keys: tuple[str, ...],
        rows: list[tuple[Any, ...]],
        lastrowid: int | None,
        rowcount: int,
    ):
        self._keys = keys
        self._rows = rows
        self._pos = 0
        self._lastrowid = lastrowid
        self._rowcount = rowcount
        self.description = (
            tuple((key, None, None, None, None, None, None) for key in keys)
            if keys
            else None
        )

    @property
    def lastrowid(self) -> int | None:
        return self._lastrowid

    @property
    def rowcount(self) -> int:
        return self._rowcount

    def fetchone(self) -> _Row | None:
        if self._pos >= len(self._rows):
            return None
        row = self._rows[self._pos]
        self._pos += 1
        return _Row(self._keys, row)

    def fetchmany(self, size: int | None = None) -> list[_Row]:
        count = self.arraysize if size is None else max(0, int(size))
        end = min(len(self._rows), self._pos + count)
        rows = self._rows[self._pos:end]
        self._pos = end
        return [_Row(self._keys, row) for row in rows]

    def fetchall(self) -> list[_Row]:
        rows = self._rows[self._pos:]
        self._pos = len(self._rows)
        return [_Row(self._keys, row) for row in rows]

    def __iter__(self):
        return self

    def __next__(self) -> _Row:
        row = self.fetchone()
        if row is None:
            raise StopIteration
        return row

    def close(self) -> None:
        self._rows = []
        self._pos = 0


class _LibsqlConnectionCursor:
    """兼容极少数直接调用 conn.cursor() 的代码；实际执行仍走连接包装层。"""

    def __init__(self, conn: "LibsqlConnection"):
        self._conn = conn
        self._last: _LibsqlCursor | None = None

    def execute(self, sql: str, params: Iterable[Any] = ()) -> "_LibsqlConnectionCursor":
        self._last = self._conn.execute(sql, params)
        return self

    def executemany(self, sql: str, seq: Iterable[Iterable[Any]]) -> "_LibsqlConnectionCursor":
        for params in seq:
            self._last = self._conn.execute(sql, params)
        return self

    def executescript(self, script: str) -> "_LibsqlConnectionCursor":
        self._conn.executescript(script)
        return self

    def fetchone(self) -> _Row | None:
        return self._last.fetchone() if self._last is not None else None

    def fetchall(self) -> list[_Row]:
        return self._last.fetchall() if self._last is not None else []

    def fetchmany(self, size: int | None = None) -> list[_Row]:
        return self._last.fetchmany(size) if self._last is not None else []

    def __iter__(self):
        return iter(self._last) if self._last is not None else iter(())

    @property
    def lastrowid(self) -> int | None:
        return self._last.lastrowid if self._last is not None else None

    @property
    def rowcount(self) -> int:
        return self._last.rowcount if self._last is not None else -1

    @property
    def description(self):
        return self._last.description if self._last is not None else None


class LibsqlConnection:
    def __init__(self, database: str, auth_token: str):
        try:
            import libsql
        except ImportError as exc:  # pragma: no cover - 依赖安装失败时给出明确提示
            import platform

            raise RuntimeError(
                f"已配置 Turso，但当前环境（{platform.system()} {platform.machine()}）"
                "缺少 libsql 依赖。Linux arm64 请改用 x86_64 镜像，或继续使用本地 "
                "SQLite + 持久卷；x86_64 环境请重新构建镜像/执行 pip install -r requirements.txt。"
            ) from exc

        self._raw = libsql.connect(
            str(database),
            timeout=15.0,
            isolation_level=None,
            auth_token=auth_token,
        )
        self._lock = threading.RLock()
        self._tx_active = False

    @property
    def in_transaction(self) -> bool:
        return self._tx_active

    def _run(self, sql: str, params: Iterable[Any] = ()) -> _LibsqlCursor:
        sql_text = str(sql)
        args = () if params is None else tuple(params)
        kind = _stmt_kind(sql_text)

        self._lock.acquire()
        release = 1
        try:
            raw_cur = self._raw.execute(sql_text, args)
            if kind == "begin" and not self._tx_active:
                # 保留本次获取的锁，直到 COMMIT/ROLLBACK。
                self._tx_active = True
                release = 0
            elif kind == "end" and self._tx_active:
                # 当前调用持有一层锁，事务又持有一层锁，需要一起释放。
                self._tx_active = False
                release = 2

            if kind in ("begin", "end"):
                return _LibsqlCursor((), [], None, 0)

            keys = _description_keys(raw_cur.description)
            lastrowid = None
            rowcount = 0
            try:
                lastrowid = raw_cur.lastrowid
            except Exception:  # noqa: BLE001
                lastrowid = None
            try:
                rowcount = int(raw_cur.rowcount)
            except Exception:  # noqa: BLE001
                rowcount = 0

            rows: list[tuple[Any, ...]] = []
            if keys:
                fetched = raw_cur.fetchall()
                if fetched:
                    rows = [tuple(row) for row in fetched]

            return _LibsqlCursor(keys, rows, lastrowid, rowcount)
        finally:
            for _ in range(release):
                self._lock.release()

    def execute(self, sql: str, params: Iterable[Any] = ()) -> _LibsqlCursor:
        return self._run(sql, params)

    def executescript(self, script: str) -> None:
        self._lock.acquire()
        try:
            # Connection.executescript 在当前 libsql-python 里会吞掉错误，
            # 用 Cursor.executescript 才能把 SQL 错误抛出来。
            self._raw.cursor().executescript(str(script))
        finally:
            self._lock.release()

    def cursor(self) -> _LibsqlConnectionCursor:
        return _LibsqlConnectionCursor(self)

    def commit(self) -> None:
        if self._tx_active:
            self.execute("COMMIT")
            return
        self._lock.acquire()
        try:
            self._raw.commit()
        finally:
            self._lock.release()

    def rollback(self) -> None:
        if self._tx_active:
            self.execute("ROLLBACK")
            return
        self._lock.acquire()
        try:
            self._raw.rollback()
        finally:
            self._lock.release()

    def close(self) -> None:
        self._lock.acquire()
        try:
            self._raw.close()
        finally:
            self._lock.release()

    def __enter__(self) -> "LibsqlConnection":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        return False
