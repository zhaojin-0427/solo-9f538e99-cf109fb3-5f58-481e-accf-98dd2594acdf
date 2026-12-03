"""SQLite 持久层：针位与批次的建表、连接与事务工具。"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS frames (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL,
    confirmed_pos INTEGER NOT NULL DEFAULT 0,   -- 已确认绣好的最后一针（全局针号，起绣前为 0）
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS segments (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    frame_id     INTEGER NOT NULL REFERENCES frames(id),
    seq          INTEGER NOT NULL,              -- 缝制顺序，从 1 开始
    color        TEXT NOT NULL,                 -- 线色
    stitch_count INTEGER NOT NULL CHECK (stitch_count > 0),
    UNIQUE (frame_id, seq)
);

CREATE TABLE IF NOT EXISTS batches (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    frame_id        INTEGER NOT NULL REFERENCES frames(id),
    request_id      TEXT NOT NULL UNIQUE,       -- 机台请求号（幂等键）
    machine_id      TEXT,
    max_stitches    INTEGER NOT NULL,           -- 机台报的针数上限（用于重放一致性校验）
    start_stitch    INTEGER NOT NULL,           -- 本批第一针（含）
    end_stitch      INTEGER NOT NULL,           -- 本批最后一针（含）
    status          TEXT NOT NULL
                    CHECK (status IN ('active', 'completed', 'voided', 'verified')),
    verified_stitch INTEGER,                    -- 核针确认的针位
    created_at      TEXT NOT NULL,
    completed_at    TEXT,
    voided_at       TEXT,
    verified_at     TEXT
);

-- 同一绣框最多一批在绣、最多一批待核（数据库层兜底）
CREATE UNIQUE INDEX IF NOT EXISTS uq_batches_active_per_frame
    ON batches(frame_id) WHERE status = 'active';
CREATE UNIQUE INDEX IF NOT EXISTS uq_batches_voided_per_frame
    ON batches(frame_id) WHERE status = 'voided';
"""


def connect(db_path: str) -> sqlite3.Connection:
    if db_path != ":memory:":
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    # timeout 即 SQLite busy timeout（毫秒级内部换算）：写锁竞争时等待而不是
    # 立刻抛 "database is locked"。领针临界区已尽量缩短（明细在事务外生成），
    # 30s 足以覆盖集中重发下的串行排队。
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db(db_path: str) -> None:
    with connect(db_path) as conn:
        conn.executescript(SCHEMA)
        conn.execute("PRAGMA journal_mode = WAL")


@contextmanager
def transaction(db_path: str):
    """BEGIN IMMEDIATE 事务：写操作串行化，异常自动回滚。"""
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
