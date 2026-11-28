"""graph.py — 联邦知识图谱核心读写。

核心 invariant（不变量）：
  1. namespace 是访问边界；写入前必须先注册 namespace；
  2. `shared:core` 只收低风险、带适用边界、带稳定标签的用户模型知识；
  3. `private:agent` 是跨 agent 共享自我层，归属不拆库，靠 statement
     里的 `agent=<id>` 前缀区分；
  4. 每次写入先落 `graph_events` 审计事件，节点/边的 version 就是事件 seq；
  5. 关系边必须有证据陈述，且不允许跨 namespace 直连。

本模块只依赖标准库。查询是确定性词面召回（含中文 bigram），不包含生产版
的 embedding 语义召回——这是有意保持零依赖的取舍。
"""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from .schema import connect, initialize_connection, initialize_database, utc_now

# 八个核心节点类型：用户模型五类 + 自我层三类。
NODE_KINDS = (
    "user_fact",
    "preference",
    "goal",
    "pattern",
    "strategy",
    "self_model",
    "capability",
    "world_knowledge",
)

SHARED_CORE_KINDS = ("user_fact", "preference", "goal", "pattern", "strategy")
USER_ASSERTED_KINDS = ("user_fact", "preference", "goal", "strategy")
SELF_LAYER_KINDS = ("self_model", "capability", "world_knowledge")
OWNER_PREFIXED_KINDS = ("self_model", "capability")

EDGE_TYPES = (
    "supports",
    "contradicts",
    "derived_from",
    "supersedes",
    "related_to",
    "depends_on",
    "uses_tool",
)

STATUSES = (
    "candidate",
    "verified",
    "active",
    "disputed",
    "superseded",
    "expired",
    "refuted",
    "archived",
    "forgotten",
    "retired",
)
LIVE_STATUSES = ("verified", "active", "disputed")
ASSERTIONS = ("user_asserted", "user_corrected", "machine_inferred", "inferred")
RISKS = ("low", "medium", "high", "sensitive")
STABILITY_TAGS = ("stable", "durable", "stability:explicit", "stability:repeated")

DEFAULT_READ_NAMESPACES = ("shared:core", "private:agent")
MAX_TEXT = 4000
MAX_LIST_ITEMS = 32

_NAMESPACE_RE = re.compile(r"^private:[a-z0-9][a-z0-9_-]{0,62}$")
_AGENT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
_OWNER_PREFIX_RE = re.compile(r"(?:^|\s)agent=([a-z0-9][a-z0-9_-]{0,62})(?:\s|【|：|:|$)")
_CONTROL_RE = re.compile(r"[\u0000-\u001f\u007f]+")
_BLOCK_CONTROL_RE = re.compile(r"[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]+")
_WS_RE = re.compile(r"\s+")
_HAN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_TOKEN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+|[A-Za-z0-9]+")


@dataclass(slots=True)
class Namespace:
    """namespace 注册行。version 是该区最近一次写入事件的 seq。"""

    name: str
    kind: str
    owner: str
    description: str
    version: int
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "owner": self.owner,
            "description": self.description,
            "version": self.version,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(slots=True)
class Node:
    """图谱节点。JSON 字段在 Python 侧已经展开为 list/dict。"""

    id: str
    namespace: str
    kind: str
    statement: str
    aliases: list[str] = field(default_factory=list)
    assertion: str = "inferred"
    source: dict[str, Any] = field(default_factory=dict)
    scope: str = ""
    conditions: str = ""
    exceptions: str = ""
    confidence: float = 0.5
    risk: str = "low"
    visibility: str = "private"
    status: str = "active"
    tags: list[str] = field(default_factory=list)
    evidence_ids: list[str] = field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""
    version: int = 0
    score: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "namespace": self.namespace,
            "kind": self.kind,
            "statement": self.statement,
            "aliases": list(self.aliases),
            "assertion": self.assertion,
            "source": dict(self.source),
            "scope": self.scope,
            "conditions": self.conditions,
            "exceptions": self.exceptions,
            "confidence": self.confidence,
            "risk": self.risk,
            "visibility": self.visibility,
            "status": self.status,
            "tags": list(self.tags),
            "evidence_ids": list(self.evidence_ids),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "version": self.version,
            **({"score": self.score} if self.score is not None else {}),
        }


@dataclass(slots=True)
class Edge:
    """图谱关系边。`mechanism` 是“为什么这条边成立”的短说明。"""

    id: str
    namespace: str
    from_id: str
    to_id: str
    type: str
    source: dict[str, Any] = field(default_factory=dict)
    mechanism: str = ""
    scope: str = ""
    conditions: str = ""
    exceptions: str = ""
    confidence: float = 0.5
    status: str = "active"
    evidence_ids: list[str] = field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""
    version: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "namespace": self.namespace,
            "from_id": self.from_id,
            "to_id": self.to_id,
            "type": self.type,
            "source": dict(self.source),
            "mechanism": self.mechanism,
            "scope": self.scope,
            "conditions": self.conditions,
            "exceptions": self.exceptions,
            "confidence": self.confidence,
            "status": self.status,
            "evidence_ids": list(self.evidence_ids),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "version": self.version,
        }


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _json_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x) for x in raw if str(x)]
    try:
        value = json.loads(raw or "[]")
    except (TypeError, json.JSONDecodeError):
        return []
    return [str(x) for x in value if str(x)] if isinstance(value, list) else []


def _json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    try:
        value = json.loads(raw or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}
    return dict(value) if isinstance(value, dict) else {}


def clean_text(value: Any, name: str = "text", maximum: int = MAX_TEXT, *, required: bool = True) -> str:
    """把控制字符压成空格并折叠空白；statement 等单行字段专用。"""
    if not isinstance(value, str):
        if required:
            raise ValueError(f"{name} is required")
        return ""
    clean = _WS_RE.sub(" ", _CONTROL_RE.sub(" ", value)).strip()
    if required and not clean:
        raise ValueError(f"{name} is required")
    if len(clean) > maximum:
        raise ValueError(f"{name} must be at most {maximum} characters")
    return clean


def optional_text(value: Any, maximum: int = MAX_TEXT) -> str:
    try:
        return clean_text(value, "text", maximum, required=False)
    except ValueError:
        return ""


def clean_block(value: Any, name: str = "content", maximum: int = 100_000) -> str:
    """多行文本清洗：保留换行结构，只移除危险控制字符。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} is required")
    clean = _BLOCK_CONTROL_RE.sub("", value.replace("\r\n", "\n").replace("\r", "\n")).strip()
    if not clean:
        raise ValueError(f"{name} is required")
    if len(clean) > maximum:
        raise ValueError(f"{name} must be at most {maximum} characters")
    return clean


def clamp_confidence(value: Any, fallback: float = 0.5) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = fallback
    if not math.isfinite(number):
        number = fallback
    return min(1.0, max(0.0, number))


def string_list(value: Iterable[Any] | None, maximum: int = MAX_LIST_ITEMS, item_maximum: int = 160) -> list[str]:
    if not isinstance(value, (list, tuple, set)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in value:
        # 生产事故教训：JSON 里未加引号的数值型别名不应静默消失。
        # 这里统一收编成字符串；布尔值仍排除，避免 True/False 伪装成标识符。
        if isinstance(item, (int, float)) and not isinstance(item, bool) and math.isfinite(float(item)):
            item = str(item)
        text = optional_text(item, item_maximum)
        if text and text not in seen:
            seen.add(text)
            out.append(text)
        if len(out) >= maximum:
            break
    return out


def normalized(value: Any) -> str:
    import unicodedata

    text = unicodedata.normalize("NFKC", str(value or "")).lower()
    text = re.sub(r"[_-]+", " ", text)
    return _WS_RE.sub(" ", text).strip()


def lexical_terms(value: str) -> list[str]:
    """中文连续串切 bigram，英文/数字按 token；确定性、零依赖。"""
    terms: list[str] = []
    for chunk in _TOKEN_RE.findall(normalized(value)):
        if _HAN_RE.fullmatch(chunk) and len(chunk) > 1:
            terms.extend(chunk[i : i + 2] for i in range(len(chunk) - 1))
        else:
            terms.append(chunk)
    seen: set[str] = set()
    out: list[str] = []
    for term in terms:
        if (len(term) >= 2 or any(ord(ch) > 127 for ch in term)) and term not in seen:
            seen.add(term)
            out.append(term)
        if len(out) >= 12:
            break
    return out


def validate_namespace_name(name: str) -> str:
    """namespace 白名单：`shared:core` 或 `private:<name>`。"""
    name = str(name or "").strip()
    if name == "shared:core" or _NAMESPACE_RE.fullmatch(name):
        return name
    raise ValueError("invalid namespace: expected shared:core or private:<lowercase-name>")


def validate_agent_id(agent_id: str) -> str:
    agent_id = str(agent_id or "").strip().lower()
    if not _AGENT_RE.fullmatch(agent_id):
        raise ValueError("invalid agent id")
    return agent_id


def _namespace_from_row(row: sqlite3.Row) -> Namespace:
    return Namespace(
        name=row["name"],
        kind=row["kind"],
        owner=row["owner"],
        description=row["description"],
        version=int(row["version"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _node_from_row(row: sqlite3.Row) -> Node:
    return Node(
        id=row["id"],
        namespace=row["namespace"],
        kind=row["kind"],
        statement=row["statement"],
        aliases=_json_list(row["aliases"]),
        assertion=row["assertion"],
        source=_json_dict(row["source"]),
        scope=row["scope"],
        conditions=row["conditions"],
        exceptions=row["exceptions"],
        confidence=float(row["confidence"]),
        risk=row["risk"],
        visibility=row["visibility"],
        status=row["status"],
        tags=_json_list(row["tags"]),
        evidence_ids=_json_list(row["evidence_ids"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        version=int(row["version"]),
    )


def _edge_from_row(row: sqlite3.Row) -> Edge:
    return Edge(
        id=row["id"],
        namespace=row["namespace"],
        from_id=row["from_id"],
        to_id=row["to_id"],
        type=row["type"],
        source=_json_dict(row["source"]),
        mechanism=row["mechanism"],
        scope=row["scope"],
        conditions=row["conditions"],
        exceptions=row["exceptions"],
        confidence=float(row["confidence"]),
        status=row["status"],
        evidence_ids=_json_list(row["evidence_ids"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        version=int(row["version"]),
    )


class FederatedGraph:
    """联邦图谱连接对象。

    `initialize=True`（默认）会幂等建库；注入等只读路径可传 False，
    数据库不存在时抛错，由调用方 fails soft。
    """

    def __init__(self, db_path: str, *, initialize: bool = True):
        if not db_path:
            raise ValueError("db_path is required")
        self.db_path = str(db_path)
        self._conn: sqlite3.Connection | None = None
        uses_memory = self.db_path == ":memory:" or (self.db_path.startswith("file:") and "mode=memory" in self.db_path)
        if initialize and uses_memory:
            # 内存库绑定连接生命周期；不能用“先初始化再关闭”的文件库路径。
            self._conn = connect(self.db_path)
            initialize_connection(self._conn, self.db_path)
        elif initialize:
            initialize_database(self.db_path)
        elif self.db_path != ":memory:" and not self.db_path.startswith("file:") and not os.path.exists(self.db_path):
            raise FileNotFoundError(self.db_path)

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = connect(self.db_path)
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> "FederatedGraph":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # ── 事务与事件台账 ─────────────────────────────────────
    def _transaction(self, operation: Callable[[], Any]) -> Any:
        conn = self.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            result = operation()
            conn.commit()
            return result
        except Exception:
            try:
                conn.rollback()
            finally:
                pass
            raise

    def _record_event_tx(
        self,
        actor: str,
        event_type: str,
        namespace: str | None,
        entity_kind: str,
        entity_id: str,
        payload: dict[str, Any],
    ) -> int:
        """在既有事务里追加事件；返回 seq。台账只增不改。"""
        actor = clean_text(actor or "curator", "actor", 120)
        event_type = clean_text(event_type, "event_type", 160)
        entity_kind = clean_text(entity_kind, "entity_kind", 80)
        cur = self.conn.execute(
            "INSERT INTO graph_events(event_id,occurred_at,actor,event_type,namespace,entity_kind,entity_id,payload,schema_version)"
            " VALUES(?,?,?,?,?,?,?,?,1)",
            (
                f"evt-{uuid.uuid4()}",
                utc_now(),
                actor,
                event_type,
                namespace,
                entity_kind,
                entity_id,
                _json_text(payload),
            ),
        )
        return int(cur.lastrowid)

    def _bump_namespace_tx(self, namespace: str, seq: int) -> None:
        self.conn.execute(
            "UPDATE graph_namespaces SET version=?, updated_at=? WHERE name=?",
            (seq, utc_now(), namespace),
        )

    # ── namespace 注册与读取 ───────────────────────────────
    def create_namespace(self, name: str, *, owner: str = "", description: str = "") -> Namespace:
        """注册 namespace。未注册的 namespace 不能写入，这是访问边界的第一道门。"""
        name = validate_namespace_name(name)
        kind = "shared" if name == "shared:core" else "private"
        owner = optional_text(owner, 120) or ("" if kind == "shared" else name.split(":", 1)[1])
        description = optional_text(description, 500)

        def op() -> Namespace:
            existing = self.conn.execute("SELECT * FROM graph_namespaces WHERE name=?", (name,)).fetchone()
            if existing:
                return _namespace_from_row(existing)
            now = utc_now()
            self.conn.execute(
                "INSERT INTO graph_namespaces(name,kind,owner,description,version,created_at,updated_at)"
                " VALUES(?,?,?,?,0,?,?)",
                (name, kind, owner, description, now, now),
            )
            seq = self._record_event_tx(
                "curator",
                "namespace.registered",
                name,
                "namespace",
                name,
                {"kind": kind, "owner": owner, "description": description},
            )
            self.conn.execute("UPDATE graph_namespaces SET version=?, updated_at=? WHERE name=?", (seq, utc_now(), name))
            row = self.conn.execute("SELECT * FROM graph_namespaces WHERE name=?", (name,)).fetchone()
            return _namespace_from_row(row)

        return self._transaction(op)

    def list_namespaces(self) -> list[Namespace]:
        rows = self.conn.execute("SELECT * FROM graph_namespaces ORDER BY name").fetchall()
        return [_namespace_from_row(row) for row in rows]

    def _require_namespace(self, namespace: str) -> str:
        namespace = validate_namespace_name(namespace)
        row = self.conn.execute("SELECT 1 FROM graph_namespaces WHERE name=?", (namespace,)).fetchone()
        if not row:
            raise ValueError(f"namespace is not registered: {namespace}")
        return namespace

    # ── 写入校验 ───────────────────────────────────────────
    def _validate_kind_status(self, kind: str, status: str) -> None:
        if kind not in NODE_KINDS:
            raise ValueError(f"invalid node kind: {kind}")
        if status not in STATUSES:
            raise ValueError(f"invalid node status: {status}")

    def _validate_shared_admission(
        self,
        *,
        kind: str,
        assertion: str,
        risk: str,
        scope: str,
        conditions: str,
        exceptions: str,
        source: dict[str, Any] | None,
        tags: list[str],
    ) -> None:
        """shared:core 入门闸：共享层不是垃圾桶，必须能说明边界与稳定性。"""
        if kind not in SHARED_CORE_KINDS:
            raise ValueError("shared:core accepts only user_fact/preference/goal/pattern/strategy")
        if kind in USER_ASSERTED_KINDS and assertion not in ("user_asserted", "user_corrected"):
            raise ValueError(f"shared:core {kind} requires assertion='user_asserted' or the feedback lane's 'user_corrected'")
        if risk != "low":
            raise ValueError("shared:core accepts only low-risk knowledge")
        if not scope or not conditions or not exceptions:
            raise ValueError("shared:core requires explicit scope, conditions, and exceptions")
        src = source or {}
        if not optional_text(src.get("ref"), 500):
            raise ValueError("shared:core requires source.ref provenance")
        raw_norm = [normalized(tag) for tag in tags]
        agents = {tag for tag in raw_norm if tag.startswith("agent:")}
        domains = {tag for tag in raw_norm if tag.startswith("domain:")}
        cross_role = "agent:all" in agents or len(agents) >= 2 or "domain:all" in domains or len(domains) >= 2
        if not cross_role:
            raise ValueError("shared:core knowledge must declare relevance to all or at least two agents/domains")
        if not any(tag in STABILITY_TAGS for tag in raw_norm):
            raise ValueError("shared:core knowledge must carry a stable/durable tag")

    def _validate_self_layer(self, namespace: str, kind: str, statement: str) -> None:
        if namespace == "private:agent" and kind in OWNER_PREFIXED_KINDS and not _OWNER_PREFIX_RE.search(statement):
            raise ValueError(f"private:agent {kind} statements must carry an agent=<id> ownership prefix")

    def _prepare_node(
        self,
        *,
        namespace: str,
        kind: str,
        statement: str,
        aliases: Iterable[Any] | None,
        assertion: str,
        source: dict[str, Any] | None,
        scope: str,
        conditions: str,
        exceptions: str,
        confidence: float,
        risk: str,
        visibility: str | None,
        status: str,
        tags: Iterable[Any] | None,
        evidence_ids: Iterable[Any] | None,
    ) -> Node:
        namespace = self._require_namespace(namespace)
        kind = str(kind or "").strip()
        status = str(status or "active").strip()
        assertion = str(assertion or "inferred").strip()
        risk = str(risk or "low").strip()
        self._validate_kind_status(kind, status)
        if assertion not in ASSERTIONS:
            raise ValueError(f"invalid assertion: {assertion}")
        if risk not in RISKS:
            raise ValueError(f"invalid risk: {risk}")
        statement = clean_text(statement, "statement")
        scope = optional_text(scope, 500)
        conditions = optional_text(conditions, 800)
        exceptions = optional_text(exceptions, 800)
        tag_list = string_list(tags, 32, 80)
        if namespace == "shared:core":
            self._validate_shared_admission(
                kind=kind,
                assertion=assertion,
                risk=risk,
                scope=scope,
                conditions=conditions,
                exceptions=exceptions,
                source=source,
                tags=tag_list,
            )
        self._validate_self_layer(namespace, kind, statement)

        src = dict(source or {})
        ref = optional_text(src.get("ref"), 500) or "manual"
        summary = optional_text(src.get("summary"), 1000) or "no result"
        clean_source = dict(src)
        clean_source["ref"] = ref
        clean_source["summary"] = summary
        clean_source.setdefault("recordedAt", utc_now())

        now = utc_now()
        return Node(
            id=f"node-{uuid.uuid4()}",
            namespace=namespace,
            kind=kind,
            statement=statement,
            aliases=string_list(aliases),
            assertion=assertion,
            source=clean_source,
            scope=scope,
            conditions=conditions,
            exceptions=exceptions,
            confidence=clamp_confidence(confidence),
            risk=risk,
            visibility=visibility or ("core" if namespace in ("shared:core", "private:agent") else "private"),
            status=status,
            tags=tag_list,
            evidence_ids=string_list(evidence_ids, 32, 120),
            created_at=now,
            updated_at=now,
            version=0,
        )

    def _insert_node_tx(self, node: Node) -> None:
        self.conn.execute(
            "INSERT INTO graph_nodes(id,namespace,kind,statement,aliases,assertion,source,scope,conditions,exceptions,"
            "confidence,risk,visibility,status,tags,evidence_ids,created_at,updated_at,version)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                node.id,
                node.namespace,
                node.kind,
                node.statement,
                _json_text(node.aliases),
                node.assertion,
                _json_text(node.source),
                node.scope,
                node.conditions,
                node.exceptions,
                node.confidence,
                node.risk,
                node.visibility,
                node.status,
                _json_text(node.tags),
                _json_text(node.evidence_ids),
                node.created_at,
                node.updated_at,
                node.version,
            ),
        )

    # ── 节点 CRUD ─────────────────────────────────────────
    def add_node(
        self,
        *,
        namespace: str,
        kind: str,
        statement: str,
        aliases: Iterable[Any] | None = None,
        assertion: str = "inferred",
        source: dict[str, Any] | None = None,
        scope: str = "",
        conditions: str = "",
        exceptions: str = "",
        confidence: float = 0.7,
        risk: str = "low",
        visibility: str | None = None,
        status: str = "active",
        tags: Iterable[Any] | None = None,
        evidence_ids: Iterable[Any] | None = None,
        actor: str = "curator",
        force: bool = False,
    ) -> Node:
        """写入节点。默认按 namespace+kind+statement 精确幂等；`force=True` 才强制新增。"""
        def op() -> Node:
            ns = self._require_namespace(namespace)
            clean_statement = clean_text(statement, "statement")
            if not force:
                row = self.conn.execute(
                    "SELECT * FROM graph_nodes WHERE namespace=? AND kind=? AND lower(statement)=lower(?)"
                    " AND status IN ('verified','active','disputed') ORDER BY updated_at DESC LIMIT 1",
                    (ns, kind, clean_statement),
                ).fetchone()
                if row:
                    return _node_from_row(row)

            node = self._prepare_node(
                namespace=ns,
                kind=kind,
                statement=clean_statement,
                aliases=aliases,
                assertion=assertion,
                source=source,
                scope=scope,
                conditions=conditions,
                exceptions=exceptions,
                confidence=confidence,
                risk=risk,
                visibility=visibility,
                status=status,
                tags=tags,
                evidence_ids=evidence_ids,
            )
            seq = self._record_event_tx(
                actor,
                "node.written",
                node.namespace,
                "node",
                node.id,
                {"kind": node.kind, "statement": node.statement, "source": node.source},
            )
            node.version = seq
            self._insert_node_tx(node)
            self._bump_namespace_tx(node.namespace, seq)
            return node

        return self._transaction(op)

    # 语义别名：强调“namespace 写面”。
    def write_node(self, namespace: str, **kwargs: Any) -> Node:
        return self.add_node(namespace=namespace, **kwargs)

    def get_node(self, node_id: str) -> Node | None:
        row = self.conn.execute("SELECT * FROM graph_nodes WHERE id=?", (str(node_id or ""),)).fetchone()
        return _node_from_row(row) if row else None

    def _set_node_status_tx(self, node_id: str, status: str, *, actor: str, detail: str = "") -> Node:
        if status not in STATUSES:
            raise ValueError(f"invalid node status: {status}")
        row = self.conn.execute("SELECT * FROM graph_nodes WHERE id=?", (node_id,)).fetchone()
        if not row:
            raise ValueError("graph node not found")
        node = _node_from_row(row)
        seq = self._record_event_tx(
            actor,
            "node.status_changed",
            node.namespace,
            "node",
            node.id,
            {"from": node.status, "to": status, "detail": optional_text(detail, 1200)},
        )
        now = utc_now()
        self.conn.execute("UPDATE graph_nodes SET status=?,updated_at=?,version=? WHERE id=?", (status, now, seq, node_id))
        self._bump_namespace_tx(node.namespace, seq)
        updated = self.conn.execute("SELECT * FROM graph_nodes WHERE id=?", (node_id,)).fetchone()
        return _node_from_row(updated)

    def set_node_status(self, node_id: str, status: str, *, actor: str = "curator", detail: str = "") -> Node:
        return self._transaction(lambda: self._set_node_status_tx(node_id, status, actor=actor, detail=detail))

    # ── 查询 ───────────────────────────────────────────────
    def query(
        self,
        query: str = "",
        *,
        namespaces: Iterable[str] | None = None,
        kinds: Iterable[str] | None = None,
        limit: int = 12,
        include_inactive: bool = False,
        include_sensitive: bool = False,
        fresh_first: bool = False,
    ) -> list[Node]:
        """确定性词面查询。默认可见范围沿用生产设计：`shared:core + private:agent`。"""
        if namespaces is None:
            ns_list = list(DEFAULT_READ_NAMESPACES)
        else:
            ns_list = [validate_namespace_name(str(ns)) for ns in namespaces]
        if not ns_list:
            return []
        for ns in ns_list:
            self._require_namespace(ns)

        kind_list = [str(k).strip() for k in (kinds or []) if str(k).strip()]
        invalid = [k for k in kind_list if k not in NODE_KINDS]
        if invalid:
            raise ValueError(f"invalid node kind(s): {', '.join(invalid)}")
        limit = max(1, min(int(limit or 12), 50))
        statuses = list(STATUSES) if include_inactive else list(LIVE_STATUSES)

        ns_ph = ",".join("?" for _ in ns_list)
        st_ph = ",".join("?" for _ in statuses)
        kind_clause = ""
        args: list[Any] = [*ns_list, *statuses]
        if kind_list:
            kind_clause = " AND kind IN (" + ",".join("?" for _ in kind_list) + ")"
            args.extend(kind_list)
        rows = self.conn.execute(
            f"SELECT * FROM graph_nodes WHERE namespace IN ({ns_ph}) AND status IN ({st_ph}){kind_clause}",
            args,
        ).fetchall()

        q = str(query or "").strip()
        q_norm = normalized(q)
        q_terms = lexical_terms(q)
        scored: list[Node] = []
        for row in rows:
            node = _node_from_row(row)
            if node.risk == "sensitive" and not include_sensitive:
                continue
            haystack = normalized(" ".join([node.statement, " ".join(node.aliases), " ".join(node.tags)]))
            score = node.confidence * 0.3
            if q_norm:
                if q_norm in haystack:
                    score += 6.0
                for term in q_terms:
                    if term in haystack:
                        score += 2.0 if len(term) >= 4 else 1.0
                if score <= node.confidence * 0.3:
                    continue
            node.score = round(score, 4)
            scored.append(node)

        if fresh_first and not q:
            def recency_key(node: Node) -> str:
                return node.updated_at if re.match(r"^\d{4}-\d{2}-\d{2}", node.updated_at or "") else ""

            scored.sort(key=lambda n: (recency_key(n), n.confidence, n.id), reverse=True)
            deduped: list[Node] = []
            heads: set[str] = set()
            for node in scored:
                head = normalized(node.statement)[:80]
                if head in heads:
                    continue
                heads.add(head)
                deduped.append(node)
            scored = deduped
        else:
            scored.sort(key=lambda n: (n.score or 0.0, n.confidence, n.updated_at, n.namespace, n.id), reverse=True)
        return scored[:limit]

    def read_namespace(
        self,
        namespace: str,
        *,
        kinds: Iterable[str] | None = None,
        limit: int = 50,
        include_inactive: bool = False,
    ) -> list[Node]:
        """按 namespace 读取live 节点；这是联邦分区的最小读面。"""
        ns = self._require_namespace(namespace)
        return self.query("", namespaces=[ns], kinds=kinds, limit=limit, include_inactive=include_inactive, fresh_first=True)

    def neighbors(
        self,
        node_id: str,
        *,
        hops: int = 1,
        namespaces: Iterable[str] | None = None,
        limit: int = 48,
    ) -> dict[str, Any]:
        """沿边做一跳/两跳邻域遍历；边仍受 namespace 可见范围约束。"""
        start = self.get_node(node_id)
        if not start:
            raise ValueError("graph node not found")
        ns_list = list(namespaces or [start.namespace])
        for ns in ns_list:
            self._require_namespace(ns)
        hops = max(1, min(int(hops or 1), 2))
        limit = max(1, min(int(limit or 48), 100))
        visited = {node_id}
        frontier = [node_id]
        edges: list[Edge] = []
        for _ in range(hops):
            if not frontier:
                break
            fp = ",".join("?" for _ in frontier)
            nsp = ",".join("?" for _ in ns_list)
            rows = self.conn.execute(
                f"SELECT * FROM graph_edges WHERE namespace IN ({nsp}) AND (from_id IN ({fp}) OR to_id IN ({fp}))",
                [*ns_list, *frontier, *frontier],
            ).fetchall()
            nxt: list[str] = []
            for row in rows:
                edge = _edge_from_row(row)
                edges.append(edge)
                for end in (edge.from_id, edge.to_id):
                    if end not in visited:
                        visited.add(end)
                        nxt.append(end)
            frontier = nxt
        ids = list(visited)[:limit]
        if not ids:
            return {"start": start.to_dict(), "nodes": [], "edges": []}
        ph = ",".join("?" for _ in ids)
        rows = self.conn.execute(f"SELECT * FROM graph_nodes WHERE id IN ({ph})", ids).fetchall()
        return {
            "start": start.to_dict(),
            "nodes": [_node_from_row(row).to_dict() for row in rows],
            "edges": [edge.to_dict() for edge in edges],
        }

    # ── 边写入 ─────────────────────────────────────────────
    def _prepare_edge(
        self,
        *,
        namespace: str,
        from_id: str,
        to_id: str,
        type: str,
        evidence_statement: str,
        source: dict[str, Any] | None,
        mechanism: str,
        scope: str,
        conditions: str,
        exceptions: str,
        confidence: float,
        status: str,
        evidence_ids: Iterable[Any] | None,
    ) -> Edge:
        namespace = self._require_namespace(namespace)
        from_id = clean_text(from_id, "from_id", 200)
        to_id = clean_text(to_id, "to_id", 200)
        if from_id == to_id:
            raise ValueError("from_id and to_id must differ")
        if type not in EDGE_TYPES:
            raise ValueError(f"invalid edge type: {type}")
        if status not in STATUSES:
            raise ValueError(f"invalid edge status: {status}")
        evidence_statement = clean_text(evidence_statement, "evidence_statement", 1200)
        endpoints = self.conn.execute("SELECT id,namespace FROM graph_nodes WHERE id IN (?,?)", (from_id, to_id)).fetchall()
        if len(endpoints) != 2:
            raise ValueError("edge endpoints must exist before linking")
        if any(row["namespace"] != namespace for row in endpoints):
            raise ValueError("direct edges must stay inside one namespace")
        src = dict(source or {})
        src["ref"] = optional_text(src.get("ref"), 500) or "manual-edge"
        src["summary"] = optional_text(src.get("summary"), 1000) or evidence_statement
        src.setdefault("recordedAt", utc_now())
        now = utc_now()
        return Edge(
            id=f"edge-{uuid.uuid4()}",
            namespace=namespace,
            from_id=from_id,
            to_id=to_id,
            type=type,
            source=src,
            mechanism=optional_text(mechanism, 800),
            scope=optional_text(scope, 500),
            conditions=optional_text(conditions, 800),
            exceptions=optional_text(exceptions, 800),
            confidence=clamp_confidence(confidence),
            status=status,
            evidence_ids=string_list(evidence_ids, 32, 120),
            created_at=now,
            updated_at=now,
        )

    def _insert_edge_tx(self, edge: Edge) -> None:
        self.conn.execute(
            "INSERT INTO graph_edges(id,namespace,from_id,to_id,type,source,mechanism,scope,conditions,exceptions,"
            "confidence,status,evidence_ids,created_at,updated_at,version)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                edge.id,
                edge.namespace,
                edge.from_id,
                edge.to_id,
                edge.type,
                _json_text(edge.source),
                edge.mechanism,
                edge.scope,
                edge.conditions,
                edge.exceptions,
                edge.confidence,
                edge.status,
                _json_text(edge.evidence_ids),
                edge.created_at,
                edge.updated_at,
                edge.version,
            ),
        )

    def add_edge(
        self,
        *,
        namespace: str,
        from_id: str,
        to_id: str,
        type: str,
        evidence_statement: str,
        source: dict[str, Any] | None = None,
        mechanism: str = "",
        scope: str = "",
        conditions: str = "",
        exceptions: str = "",
        confidence: float = 0.7,
        status: str = "active",
        evidence_ids: Iterable[Any] | None = None,
        actor: str = "curator",
    ) -> Edge:
        """写入一条证据边。没有 evidence_statement 的关系不允许落盘。"""
        def op() -> Edge:
            edge = self._prepare_edge(
                namespace=namespace,
                from_id=from_id,
                to_id=to_id,
                type=type,
                evidence_statement=evidence_statement,
                source=source,
                mechanism=mechanism,
                scope=scope,
                conditions=conditions,
                exceptions=exceptions,
                confidence=confidence,
                status=status,
                evidence_ids=evidence_ids,
            )
            seq = self._record_event_tx(
                actor,
                "edge.written",
                edge.namespace,
                "edge",
                edge.id,
                {"type": edge.type, "from_id": edge.from_id, "to_id": edge.to_id, "evidence": evidence_statement},
            )
            edge.version = seq
            self._insert_edge_tx(edge)
            self._bump_namespace_tx(edge.namespace, seq)
            return edge

        return self._transaction(op)

    # ── 能力注册：共享自我层的标准用法 ─────────────────────
    def _find_capability_row(self, agent_id: str, name: str) -> sqlite3.Row | None:
        rows = self.conn.execute(
            "SELECT * FROM graph_nodes WHERE namespace='private:agent' AND kind='capability'"
            " AND status IN ('verified','active')"
        ).fetchall()
        pattern = re.compile(r"^\[能力\]\s*agent=" + re.escape(agent_id) + r"\s*【" + re.escape(name) + r"】\s*[:：]")
        for row in rows:
            if pattern.search(row["statement"] or ""):
                return row
        return None

    @staticmethod
    def capability_statement(
        agent_id: str,
        name: str,
        description: str,
        *,
        scope: str = "private",
        shared_with: Iterable[str] | None = None,
        resource: str = "",
        reuse: str = "",
    ) -> str:
        """组装生产版能力地图 statement：`[能力] agent=<id> 【name】：...`。"""
        agent_id = validate_agent_id(agent_id)
        name = clean_text(name, "capability name", 120)
        description = clean_text(description, "capability description", 500)
        scope = str(scope or "private").strip().lower()
        if scope not in ("private", "shared"):
            raise ValueError("scope must be private or shared")
        shared = [validate_agent_id(x) for x in (shared_with or []) if str(x).strip()]
        shared = list(dict.fromkeys(shared))
        if scope == "shared":
            if agent_id not in shared:
                shared.insert(0, agent_id)
            if len(shared) < 2:
                raise ValueError("scope=shared requires owner plus at least one other agent")
        elif shared:
            raise ValueError("scope=private must not carry shared_with")

        prefix = f"[能力] agent={agent_id} 【{name}】："
        metadata = f" | 范围：{scope}"
        if scope == "shared":
            metadata += " | 共享给：" + ",".join(shared)
        if resource:
            metadata += " | 资源：" + optional_text(resource, 180)
        if reuse:
            metadata += " | 复用：" + optional_text(reuse, 180)
        budget = max(0, 500 - len(prefix) - len(metadata))
        return prefix + description[:budget] + metadata

    def register_capability(
        self,
        *,
        agent_id: str,
        name: str,
        description: str,
        scope: str = "private",
        shared_with: Iterable[str] | None = None,
        resource: str = "",
        reuse: str = "",
        confidence: float = 0.8,
        actor: str = "capability-register",
    ) -> dict[str, Any]:
        """幂等注册/刷新能力；同一 agent+name 更新旧节点，不制造重复地图项。"""
        agent_id = validate_agent_id(agent_id)
        name = clean_text(name, "capability name", 120)
        statement = self.capability_statement(
            agent_id,
            name,
            description,
            scope=scope,
            shared_with=shared_with,
            resource=resource,
            reuse=reuse,
        )

        def op() -> dict[str, Any]:
            row = self._find_capability_row(agent_id, name)
            now = utc_now()
            if row:
                seq = self._record_event_tx(
                    actor,
                    "capability.registered",
                    "private:agent",
                    "node",
                    row["id"],
                    {"agent": agent_id, "name": name, "action": "updated"},
                )
                self.conn.execute(
                    "UPDATE graph_nodes SET statement=?,confidence=?,updated_at=?,version=? WHERE id=?",
                    (statement, clamp_confidence(confidence), now, seq, row["id"]),
                )
                self._bump_namespace_tx("private:agent", seq)
                return {"ok": True, "action": "updated", "node_id": row["id"], "statement": statement, "version": seq}

            node = self._prepare_node(
                namespace="private:agent",
                kind="capability",
                statement=statement,
                aliases=[name],
                assertion="machine_inferred",
                source={"ref": "capability-register", "summary": "Agent self-registered capability"},
                scope="能力注册",
                conditions="构建完成后",
                exceptions="复用前",
                confidence=confidence,
                risk="low",
                visibility=None,
                status="verified",
                tags=["capability", f"agent:{agent_id}"],
                evidence_ids=[],
            )
            seq = self._record_event_tx(
                actor,
                "capability.registered",
                "private:agent",
                "node",
                node.id,
                {"agent": agent_id, "name": name, "action": "created"},
            )
            node.version = seq
            self._insert_node_tx(node)
            self._bump_namespace_tx("private:agent", seq)
            return {"ok": True, "action": "created", "node_id": node.id, "statement": statement, "version": seq}

        return self._transaction(op)

    def retire_capability(self, *, agent_id: str, name: str, actor: str = "capability-register") -> dict[str, Any]:
        """退役能力：记录保留，live 查询与能力地图都不再显示。"""
        agent_id = validate_agent_id(agent_id)
        name = clean_text(name, "capability name", 120)

        def op() -> dict[str, Any]:
            row = self._find_capability_row(agent_id, name)
            if not row:
                return {"ok": False, "error": f"未找到 agent={agent_id} 名为【{name}】的在役能力", "retired": 0}
            node = self._set_node_status_tx(row["id"], "retired", actor=actor, detail="capability retired")
            return {"ok": True, "retired": 1, "node_id": node.id}

        return self._transaction(op)

    # ── Context Pack：夜间编译产物在库中的最小承载 ──────────
    def publish_context_pack(
        self,
        *,
        agent_id: str,
        content: str,
        mode: str = "default",
        scope_key: str = "default",
        expires_in_hours: int | None = None,
        diff_summary: str = "",
        actor: str = "context-compiler",
    ) -> dict[str, Any]:
        """发布一个 profile 的当前上下文包；旧 current 原子转为 superseded。"""
        agent_id = validate_agent_id(agent_id)
        mode = optional_text(mode, 120) or "default"
        scope_key = optional_text(scope_key, 160) or "default"
        content = clean_block(content, "context pack content", 100_000)
        token_estimate = math.ceil(len(content) / 2.5)
        if token_estimate > 40_000:
            raise ValueError("context pack exceeds the 40K token budget")
        now = utc_now()
        if expires_in_hours is None:
            expires_at = "9999-12-31T23:59:59.999Z"
        else:
            from datetime import datetime, timedelta, timezone

            hours = max(1, min(int(expires_in_hours), 30 * 24))
            expires_at = (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat(timespec="milliseconds").replace("+00:00", "Z")

        def op() -> dict[str, Any]:
            latest = self.conn.execute(
                "SELECT COALESCE(MAX(version),-1) AS version FROM graph_context_packs WHERE agent_id=? AND mode=? AND scope_key=?",
                (agent_id, mode, scope_key),
            ).fetchone()["version"]
            version = int(latest) + 1
            pack_id = f"pack-{uuid.uuid4()}"
            self.conn.execute(
                "UPDATE graph_context_packs SET state='superseded' WHERE agent_id=? AND mode=? AND scope_key=? AND state='current'",
                (agent_id, mode, scope_key),
            )
            seq = self._record_event_tx(
                actor,
                "pack.published",
                None,
                "pack",
                pack_id,
                {"agent_id": agent_id, "mode": mode, "scope_key": scope_key, "version": version, "token_estimate": token_estimate},
            )
            self.conn.execute(
                "INSERT INTO graph_context_packs(id,agent_id,mode,scope_key,version,content,token_estimate,created_at,expires_at,state,diff_summary)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (pack_id, agent_id, mode, scope_key, version, content, token_estimate, now, expires_at, "current", optional_text(diff_summary, 1000)),
            )
            return {"pack_id": pack_id, "version": version, "token_estimate": token_estimate, "expires_at": expires_at, "seq": seq}

        return self._transaction(op)

    def current_context_pack(self, agent_id: str, *, mode: str = "default", scope_key: str = "default") -> dict[str, Any] | None:
        agent_id = validate_agent_id(agent_id)
        row = self.conn.execute(
            "SELECT * FROM graph_context_packs WHERE agent_id=? AND mode=? AND scope_key=? AND state='current'"
            " ORDER BY version DESC LIMIT 1",
            (agent_id, optional_text(mode, 120) or "default", optional_text(scope_key, 160) or "default"),
        ).fetchone()
        if not row:
            return None
        if str(row["expires_at"]) < utc_now():
            return None
        return {
            "id": row["id"],
            "agent_id": row["agent_id"],
            "mode": row["mode"],
            "scope_key": row["scope_key"],
            "version": int(row["version"]),
            "content": row["content"],
            "token_estimate": int(row["token_estimate"]),
            "created_at": row["created_at"],
            "expires_at": row["expires_at"],
            "state": row["state"],
            "diff_summary": row["diff_summary"],
        }

    # ── 状态总览 ───────────────────────────────────────────
    def status(self) -> dict[str, Any]:
        """轻量运行状态：节点/边/反馈/候选/上下文包计数，不含任何 statement 内容。"""
        node_rows = self.conn.execute("SELECT namespace,COUNT(*) AS count FROM graph_nodes GROUP BY namespace ORDER BY namespace").fetchall()
        edge_rows = self.conn.execute("SELECT namespace,COUNT(*) AS count FROM graph_edges GROUP BY namespace ORDER BY namespace").fetchall()
        live = self.conn.execute("SELECT COUNT(*) AS c FROM graph_nodes WHERE status IN ('verified','active','disputed')").fetchone()["c"]
        seq = self.conn.execute("SELECT COALESCE(MAX(seq),0) AS s FROM graph_events").fetchone()["s"]
        packs = self.conn.execute("SELECT COUNT(*) AS c FROM graph_context_packs WHERE state='current'").fetchone()["c"]
        open_feedback = self.conn.execute("SELECT COUNT(*) AS c FROM graph_user_feedback WHERE status='open'").fetchone()["c"]
        pending_candidates = self.conn.execute("SELECT COUNT(*) AS c FROM graph_weaver_candidates WHERE status='pending'").fetchone()["c"]
        return {
            "ok": True,
            "as_of_seq": int(seq),
            "nodes": {
                "total": sum(int(r["count"]) for r in node_rows),
                "live": int(live),
                "by_namespace": {r["namespace"]: int(r["count"]) for r in node_rows},
            },
            "edges": {
                "total": sum(int(r["count"]) for r in edge_rows),
                "by_namespace": {r["namespace"]: int(r["count"]) for r in edge_rows},
            },
            "namespaces": [ns.to_dict() for ns in self.list_namespaces()],
            "context_packs": {"current": int(packs)},
            "feedback": {"open": int(open_feedback)},
            "weaver_candidates": {"pending": int(pending_candidates)},
        }
