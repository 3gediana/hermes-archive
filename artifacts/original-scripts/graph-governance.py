"""graph-governance.py — autonomous graph hygiene for the federated graph.

Runs nightly to keep the knowledge graph clean WITHOUT human intervention
(user requirement: the system maintains itself). Conservative by design:

  1. Duplicate consolidation — same namespace+kind+statement recorded multiple
     times (verified/active): keep the highest-confidence (ties: newest), mark
     the rest archived. Evidence is preserved, never deleted.
  2. (disabled) Contradiction demotion — deliberately OFF. Historical-stage
     records (e.g. "大一" at 2026-01) are NOT contradictions of the current
     authority ("大二"): they are the user's growth timeline and must be
     preserved. A naive keyword heuristic demotes real history, so this step
     is disabled by default rather than risk data loss.
  3. Stale-supersede cleanup — superseded nodes older than 90 days that are
     not referenced by any live edge are archived (soft tombstone).
  4. Placeholder-superseded cleanup — a "[世界感知] <topic>：已主动了解"
     placeholder (written on first world_sense, low confidence) is superseded
     when a richer "[世界感知] <topic>：<details>" record exists (high
     confidence). Keeps one authoritative world-knowledge record per topic.

Everything is archived/superseded, never deleted. Safe to run every night;
idempotent (re-running finds nothing new).

Usage:
  python graph-governance.py [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths as P

GRAPH_DB = P.GRAPH_DB
DRY = False


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _log(conn, actor: str, event: str, ns: str, node_id: str, detail: dict) -> int:
    seq = conn.execute("SELECT COALESCE(MAX(seq),0)+1 FROM graph_events").fetchone()[0]
    conn.execute(
        "INSERT INTO graph_events(seq,event_id,occurred_at,actor,event_type,namespace,entity_kind,entity_id,payload,schema_version) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (seq, f"evt-governance-{seq}", now_iso(), actor, event, ns, "node", node_id,
         json.dumps(detail, ensure_ascii=False), 1),
    )
    return seq


def consolidate_duplicates(conn) -> list[str]:
    """Keep 1 verified/active node per (ns,kind,statement); archive the rest."""
    acted = []
    rows = conn.execute("""
        SELECT id, namespace, kind, statement, confidence, updated_at,
               ROW_NUMBER() OVER (PARTITION BY namespace, kind, statement
                                  ORDER BY confidence DESC, updated_at DESC) AS rn
        FROM graph_nodes
        WHERE status IN ('verified','active')
    """).fetchall()
    for r in rows:
        if r[6] > 1:  # duplicate
            if not DRY:
                seq = _log(conn, "graph_governance", "maintenance.duplicate_archived",
                           r[1], r[0], {"statement": r[3], "confidence": r[4]})
                conn.execute("UPDATE graph_nodes SET status='archived', updated_at=?, version=? WHERE id=?",
                             (now_iso(), seq, r[0]))
            acted.append(f"archived dup: {r[3][:40]}")
    return acted


def demote_contradictions(conn) -> list[str]:
    """Demote low-confidence statements that contradict a high-confidence authority.

    DISABLED by default: a keyword heuristic would demote the user's real
    growth timeline (大一 in Jan → 大二 now), losing historical truth. Kept as
    a hook; a future semantic (embedding-verified) contradiction check may
    enable it, but only after evidence that it doesn't erase valid history.
    """
    return []  # intentionally off — see module docstring.


def tombstone_stale_superseded(conn) -> list[str]:
    """Archive superseded nodes >90 days old with no live edges."""
    acted = []
    cutoff = (datetime.now(timezone.utc) - __import__("datetime").timedelta(days=90)).isoformat()
    rows = conn.execute("""
        SELECT id, namespace, updated_at FROM graph_nodes
        WHERE status='superseded' AND updated_at < ?
          AND NOT EXISTS (SELECT 1 FROM graph_edges e
                          WHERE (e.from_id=graph_nodes.id OR e.to_id=graph_nodes.id)
                            AND e.status IN ('verified','active'))
    """, (cutoff,)).fetchall()
    for rid, ns, upd in rows:
        if not DRY:
            seq = _log(conn, "graph_governance", "maintenance.stale_superseded_archived",
                       ns, rid, {"updated_at": upd})
            conn.execute("UPDATE graph_nodes SET status='archived', updated_at=?, version=? WHERE id=?",
                         (now_iso(), seq, rid))
        acted.append(f"archived stale superseded: {rid[:16]}")
    return acted


def supersede_placeholders(conn) -> list[str]:
    """Supersede low-conf "[世界感知] X：已主动了解" placeholders when a richer
    "[世界感知] X：<details>" record for the same topic exists."""
    acted = []
    rows = conn.execute("""
        SELECT id, statement, confidence FROM graph_nodes
        WHERE namespace='private:agent' AND kind='world_knowledge'
          AND status IN ('verified','active') AND confidence < 0.7
          AND statement LIKE '[世界感知]%：已主动了解%'
    """).fetchall()
    for pid, pstmt, pconf in rows:
        topic = pstmt.replace("[世界感知]", "").split("：")[0].strip()
        if not topic:
            continue
        # find a richer record on the same topic (high confidence, not placeholder)
        richer = conn.execute("""
            SELECT id FROM graph_nodes
            WHERE namespace='private:agent' AND kind='world_knowledge'
              AND status IN ('verified','active') AND confidence >= 0.7
              AND statement LIKE ? AND statement NOT LIKE '%：已主动了解%'
            LIMIT 1
        """, (f"[世界感知] {topic}%",)).fetchone()
        if richer and not DRY:
            seq = _log(conn, "graph_governance", "maintenance.placeholder_superseded",
                       "private:agent", pid, {"statement": pstmt, "confidence": pconf,
                                              "detail": richer[0]})
            conn.execute("UPDATE graph_nodes SET status='superseded', updated_at=?, version=? WHERE id=?",
                         (now_iso(), seq, pid))
        acted.append(f"superseded placeholder: {pstmt[:40]}")
    return acted


def main() -> int:
    global DRY
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    DRY = args.dry_run

    conn = sqlite3.connect(GRAPH_DB)
    try:
        dup = consolidate_duplicates(conn)
        contra = demote_contradictions(conn)
        stale = tombstone_stale_superseded(conn)
        ph = supersede_placeholders(conn)
        if not DRY:
            conn.commit()
        print(json.dumps({
            "ok": True,
            "role": "graph-governance",
            "dry_run": DRY,
            "duplicates_archived": len(dup),
            "contradictions_superseded": len(contra),
            "stale_superseded_archived": len(stale),
            "placeholders_superseded": len(ph),
        }, ensure_ascii=False))
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
