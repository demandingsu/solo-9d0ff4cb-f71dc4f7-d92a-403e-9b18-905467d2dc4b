"""SQLite 连接、建表与全局写锁。

写串行化策略：
- 进程内用 ``threading.RLock`` 串行化所有写事务（FastAPI 的同步端点在线程池执行）；
- 再用一个基于文件锁（``fcntl.flock``）的跨进程锁，保证多 worker / 多容器
  挂载同一数据卷时，"校验 -> 写入" 仍然是原子的。
- SQLite 开启 WAL，允许写入时并发读取。
"""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

try:  # 文件锁仅在 POSIX 上可用；Windows 开发环境下降级为仅线程锁
    import fcntl

    _HAS_FLOCK = True
except ImportError:  # pragma: no cover
    _HAS_FLOCK = False

# 全谱槽位上限：最多 12 处（每处 = 某人的生父位或生母位），每处最多 2 个候选
MAX_SLOTS = 12
MAX_CANDIDATES_PER_SLOT = 2

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS person (
    id         INTEGER PRIMARY KEY,
    name       TEXT NOT NULL,
    gender     TEXT NOT NULL CHECK (gender IN ('M', 'F')),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS parent_record (
    id          INTEGER PRIMARY KEY,
    person_id   INTEGER NOT NULL REFERENCES person(id),
    parent_id   INTEGER NOT NULL REFERENCES person(id),
    role        TEXT NOT NULL CHECK (role IN ('father', 'mother')),
    source_code TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (person_id, parent_id, role, source_code)
);

CREATE TABLE IF NOT EXISTS confirmation (
    id               INTEGER PRIMARY KEY,
    person_id        INTEGER NOT NULL REFERENCES person(id),
    role             TEXT NOT NULL CHECK (role IN ('father', 'mother')),
    parent_id        INTEGER NOT NULL REFERENCES person(id),
    source_record_id INTEGER NOT NULL REFERENCES parent_record(id),
    confirmed_at     TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (person_id, role)
);

CREATE INDEX IF NOT EXISTS idx_parent_record_slot
    ON parent_record(person_id, role);
CREATE INDEX IF NOT EXISTS idx_confirmation_slot
    ON confirmation(person_id, role);
"""


def default_db_path() -> Path:
    """数据库文件路径，可由环境变量 ``GENEALOGY_DB`` 覆盖。"""
    return Path(os.environ.get("GENEALOGY_DB", "/data/genealogy.db"))


_write_lock = threading.RLock()


class Database:
    """封装 SQLite 连接与写锁。"""

    def __init__(self, db_path: str | os.PathLike[str] | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else default_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock_path = self.db_path.with_suffix(self.db_path.suffix + ".lock")
        self._lock_file: object | None = None
        self._init_schema()

    # ---- 连接管理 -------------------------------------------------------
    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=30.0,
            isolation_level=None,  # 自动提交，事务由显式 BEGIN/COMMIT 控制
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def _init_schema(self) -> None:
        conn = self.connect()
        try:
            conn.executescript(SCHEMA)
        finally:
            conn.close()

    # ---- 锁 -------------------------------------------------------------
    @contextmanager
    def write_lock(self) -> Iterator[None]:
        """获取进程内锁 + 文件锁，保证跨进程写串行。"""
        with _write_lock:
            if _HAS_FLOCK:
                if self._lock_file is None:
                    self._lock_file = open(self._lock_path, "a+")
                fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_UN)
            else:  # pragma: no cover
                yield

    @contextmanager
    def transaction(self, conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise


# 由 main.py 在启动时初始化，端点通过依赖获取
_db: Database | None = None


def get_db() -> Database:
    if _db is None:
        configure(None)
    assert _db is not None
    return _db


def configure(db_path: str | os.PathLike[str] | None) -> Database:
    """测试中可用临时路径重新配置全局数据库。"""
    global _db
    _db = Database(db_path)
    return _db
