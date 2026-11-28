"""schema.py — 单文件 sqlite 联邦图谱的 schema。

设计原则（来自 Hermes 生产实践）：
  一个 sqlite 文件就是完整事实源；namespace 是访问边界，graph_events 是
  只增不改的审计链。这里的 schema 是 clean-room 提炼版：保留联邦分区、
  节点/边、上下文包、weaver 候选、反馈台账与事件流水，去掉生产系统里
  与特定环境耦合的历史迁移/embedding/证据形式化表。
"""
from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone

SCHEMA_VERSION = 1

DEFAULT_NAMESPACES = (
    ("shared:core", "shared", "", "共享用户模型：事实、偏好、目标、模式、策略"),
    ("private:agent", "private", "agent", "跨 agent 共享自我层：self_model/capability/world_knowledge"),
)

DDL = (
    """
    CREATE TABLE IF NOT EXISTS graph_namespaces (
        name TEXT PRIMARY KEY,
        kind TEXT NOT NULL CHECK(kind IN ('shared','private')),
        owner TEXT NOT NULL DEFAULT '',
        description TEXT NOT NULL DEFAULT '',
        version INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS graph_nodes (
        id TEXT PRIMARY KEY,
        namespace TEXT NOT NULL REFERENCES graph_namespaces(name),
        kind TEXT NOT NULL,
        statement TEXT NOT NULL,
        aliases TEXT NOT NULL DEFAULT '[]',
        assertion TEXT NOT NULL DEFAULT 'inferred',
        source TEXT NOT NULL DEFAULT '{}',
        scope TEXT NOT NULL DEFAULT '',
        conditions TEXT NOT NULL DEFAULT '',
        exceptions TEXT NOT NULL DEFAULT '',
        confidence REAL NOT NULL,
        risk TEXT NOT NULL DEFAULT 'low',
        visibility TEXT NOT NULL DEFAULT 'private',
        status TEXT NOT NULL DEFAULT 'active',
        tags TEXT NOT NULL DEFAULT '[]',
        evidence_ids TEXT NOT NULL DEFAULT '[]',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        version INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS graph_edges (
        id TEXT PRIMARY KEY,
        namespace TEXT NOT NULL REFERENCES graph_namespaces(name),
        from_id TEXT NOT NULL REFERENCES graph_nodes(id),
        to_id TEXT NOT NULL REFERENCES graph_nodes(id),
        type TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT '{}',
        mechanism TEXT NOT NULL DEFAULT '',
        scope TEXT NOT NULL DEFAULT '',
        conditions TEXT NOT NULL DEFAULT '',
        exceptions TEXT NOT NULL DEFAULT '',
        confidence REAL NOT NULL,
        status TEXT NOT NULL DEFAULT 'active',
        evidence_ids TEXT NOT NULL DEFAULT '[]',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        version INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS graph_context_packs (
        id TEXT PRIMARY KEY,
        agent_id TEXT NOT NULL,
        mode TEXT NOT NULL DEFAULT 'default',
        scope_key TEXT NOT NULL DEFAULT 'default',
        version INTEGER NOT NULL,
        content TEXT NOT NULL,
        token_estimate INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        state TEXT NOT NULL,
        diff_summary TEXT NOT NULL DEFAULT '',
        UNIQUE(agent_id, mode, scope_key, version)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS graph_weaver_candidates (
        id TEXT PRIMARY KEY,
        session_ref TEXT NOT NULL,
        session_hash TEXT NOT NULL,
        agent_id TEXT NOT NULL,
        target_namespace TEXT NOT NULL,
        kind TEXT NOT NULL,
        statement TEXT NOT NULL,
        confidence REAL NOT NULL,
        assertion TEXT NOT NULL DEFAULT 'inferred',
        scope TEXT NOT NULL DEFAULT '',
        conditions TEXT NOT NULL DEFAULT '',
        exceptions TEXT NOT NULL DEFAULT '',
        tags TEXT NOT NULL DEFAULT '[]',
        status TEXT NOT NULL DEFAULT 'pending',
        reason TEXT NOT NULL DEFAULT '',
        raw_response TEXT NOT NULL DEFAULT '',
        node_id TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE(session_ref, target_namespace, kind, statement)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS graph_user_feedback (
        feedback_id TEXT PRIMARY KEY,
        agent_id TEXT NOT NULL,
        node_id TEXT NOT NULL DEFAULT '',
        feedback TEXT NOT NULL,
        correct_statement TEXT NOT NULL DEFAULT '',
        kind TEXT NOT NULL,
        session_ref TEXT NOT NULL,
        status TEXT NOT NULL,
        resolution TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        consumed_at TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS graph_events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id TEXT NOT NULL UNIQUE,
        occurred_at TEXT NOT NULL,
        actor TEXT NOT NULL,
        event_type TEXT NOT NULL,
        namespace TEXT,
        entity_kind TEXT NOT NULL,
        entity_id TEXT,
        payload TEXT NOT NULL,
        schema_version INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS graph_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS graph_nodes_namespace_status
    ON graph_nodes(namespace, status, updated_at DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS graph_nodes_kind
    ON graph_nodes(kind, status)
    """,
    """
    CREATE INDEX IF NOT EXISTS graph_edges_namespace_endpoints
    ON graph_edges(namespace, from_id, to_id, status)
    """,
    """
    CREATE INDEX IF NOT EXISTS graph_context_packs_current
    ON graph_context_packs(agent_id, mode, scope_key, state, version DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS graph_weaver_candidates_status
    ON graph_weaver_candidates(status, created_at ASC)
    """,
    """
    CREATE INDEX IF NOT EXISTS graph_user_feedback_status
    ON graph_user_feedback(status, created_at ASC)
    """,
    """
    CREATE INDEX IF NOT EXISTS graph_events_namespace_seq
    ON graph_events(namespace, seq)
    """,
)


def utc_now() -> str:
    """统一 ISO-8601 UTC 时间戳；字符串可按字典序比较。"""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def connect(db_path: str) -> sqlite3.Connection:
    """打开数据库连接。路径始终由调用方提供，本包不内置任何环境路径。"""
    path = str(db_path)
    conn = sqlite3.connect(path, timeout=5.0, uri=path.startswith("file:"))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def initialize_connection(conn: sqlite3.Connection, db_path: str) -> None:
    """在既有连接上幂等初始化 schema。`:memory:` 必须走这里，否则
    初始化连接一关，库就随连接消失。"""
    path = str(db_path)
    if path != ":memory:" and not path.startswith("file:"):
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
    with conn:
        for statement in DDL:
            conn.execute(statement)
        now = utc_now()
        for name, kind, owner, description in DEFAULT_NAMESPACES:
            conn.execute(
                "INSERT OR IGNORE INTO graph_namespaces"
                "(name, kind, owner, description, version, created_at, updated_at)"
                " VALUES(?,?,?,?,0,?,?)",
                (name, kind, owner, description, now, now),
            )
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def initialize_database(db_path: str) -> str:
    """初始化数据库（幂等）。返回传入路径，便于链式调用。

    对文件库启用 WAL：多个前台读、一个后台写时是 sqlite 的最低成本
    并发形态。`:memory:` 与 sqlite URI 不做目录创建。
    """
    path = str(db_path)
    if path != ":memory:" and not path.startswith("file:"):
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)

    conn = connect(path)
    try:
        initialize_connection(conn, path)
    finally:
        conn.close()
    return db_path
