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
                name = item[0]
                keys.append("" if name is None else str(name))
            except Exception:  # noqa: BLE001
                keys.append(str(item))
    return tuple(keys)


def _split_select_items(text: str) -> list[str]:
    """按顶层逗号切 SELECT 列表，忽略括号和引号里的逗号。"""
    items: list[str] = []
    start = 0
    depth = 0
    quote = ""
    index = 0
    while index < len(text):
        char = text[index]
        if quote:
            if char == quote:
                if index + 1 < len(text) and text[index + 1] == quote:
                    index += 2
                    continue
                quote = ""
            elif char == "\\" and quote in ("'", '"'):
                index += 2
                continue
        elif char in ("'", '"', "`"):
            quote = char
        elif char == "[":
            quote = "]"
        elif char == "(":
            depth += 1
        elif char == ")":
            depth = max(0, depth - 1)
        elif char == "," and depth == 0:
            items.append(text[start:index].strip())
            start = index + 1
        index += 1
    items.append(text[start:].strip())
    return items


def _top_level_keyword(text: str, keyword: str) -> int:
    """返回 FROM 等关键字在顶层的位置；忽略引号和括号内的文本。"""
    depth = 0
    quote = ""
    want = keyword.upper()
    index = 0
    while index < len(text):
        char = text[index]
        if quote:
            if char == quote:
                if index + 1 < len(text) and text[index + 1] == quote:
                    index += 2
                    continue
                quote = ""
            elif char == "\\" and quote in ("'", '"'):
                index += 2
                continue
        elif char in ("'", '"', "`"):
            quote = char
        elif char == "[":
            quote = "]"
        elif char == "(":
            depth += 1
        elif char == ")":
            depth = max(0, depth - 1)
        elif depth == 0 and text[index : index + len(want)].upper() == want:
            before = text[index - 1] if index else " "
            after = text[index + len(want)] if index + len(want) < len(text) else " "
            if not (before.isalnum() or before == "_") and not (after.isalnum() or after == "_"):
                return index
        index += 1
    return -1


def _clean_identifier(name: str) -> str:
    name = name.strip()
    if len(name) >= 2:
        pairs = {'"': '"', "'": "'", "`": "`", "[": "]"}
        if name[0] in pairs and name[-1] == pairs[name[0]]:
            name = name[1:-1]
    return name


def _select_item_name(item: str) -> str:
    item = item.strip()
    # 去掉顶层 AS alias
    match = re.search(r"\s+AS\s+([A-Za-z_][\w$]*|\"[^\"]+\"|`[^`]+`|\[[^\]]+\])\s*$", item, re.I)
    if match:
        return _clean_identifier(match.group(1))
    # 兼容 COUNT(*) c 这种省略 AS 的别名
    match = re.search(r"\s+([A-Za-z_][\w$]*|\"[^\"]+\"|`[^`]+`|\[[^\]]+\])\s*$", item)
    if match and not re.search(r"[+\-*/%<>=|&]\s*$", item[: match.start()]):
        head = item[: match.start()].strip()
        if head and not head.endswith((".", "::")):
            return _clean_identifier(match.group(1))
    # 简单列名，支持 table.column
    if re.fullmatch(r"[A-Za-z_][\w$]*(?:\.[A-Za-z_][\w$]*)?", item):
        return item.rsplit(".", 1)[-1]
    if re.fullmatch(r"\"[^\"]+\"|`[^`]+`|\[[^\]]+\]", item):
        return _clean_identifier(item)
    return item


def _select_table(text: str) -> str:
    text = text.strip()
    if not text or text.startswith("("):
        return ""
    match = re.match(r"([A-Za-z_][\w$]*(?:\.[A-Za-z_][\w$]*)?|\"[^\"]+\"|`[^`]+`|\[[^\]]+\])", text)
    if not match:
        return ""
    return _clean_identifier(match.group(1)).rsplit(".", 1)[-1]


class _Row:
    """提供 sqlite3.Row 的核心访问方式：row["col"]、row[0]、dict(row)。"""

    __slots__ = ("_keys", "_values", "_index", "_lower_index")

    def __init__(self, keys: tuple[str, ...], values: tuple[Any, ...]):
        self._keys = keys
        self._values = values
        self._index = {key: idx for idx, key in enumerate(keys)}
        self._lower_index = {key.lower(): idx for idx, key in enumerate(keys) if key}

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, str):
            idx = self._index.get(key)
            if idx is None:
                idx = self._lower_index.get(key.lower())
            if idx is None:
                raise IndexError(
                    f"No item with key {key!r}; available={self._keys!r}"
                )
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

    def _fallback_column_names(self, sql: str, count: int) -> tuple[str, ...] | None:
        """远程 describe 没带列名时，从简单 SELECT 列表/表结构补列名。"""
        match = re.match(r"^\s*SELECT\b", sql, re.I)
        if not match:
            return None
        body = sql[match.end():]
        body = re.sub(r"^\s*(?:DISTINCT|ALL)\b\s*", "", body, count=1, flags=re.I)
        from_pos = _top_level_keyword(body, "FROM")
        select_part = body[:from_pos] if from_pos >= 0 else body
        table_part = body[from_pos + 4:] if from_pos >= 0 else ""

        names: list[str] = []
        for item in _split_select_items(select_part):
            if item == "*" or item.endswith(".*"):
                table = _select_table(table_part)
                if not table:
                    return None
                try:
                    raw = self._raw.execute(f"PRAGMA table_info({table})").fetchall()
                except Exception:  # noqa: BLE001
                    return None
                columns = [str(row[1]) for row in (raw or [])]
                if not columns:
                    return None
                names.extend(columns)
            else:
                names.append(_select_item_name(item))
        if len(names) != count:
            return None
        return tuple(names)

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

            # 部分 Turso/libSQL 远程 describe 响应不带列名（或名字为空），
            # 不能直接拿 description 做 Row 索引；从 SQL/表结构补一份。
            if keys and (
                any(not key for key in keys)
                or (rows and len(rows[0]) != len(keys))
            ):
                fallback = self._fallback_column_names(sql_text, len(rows[0]) if rows else len(keys))
                if fallback:
                    keys = fallback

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
