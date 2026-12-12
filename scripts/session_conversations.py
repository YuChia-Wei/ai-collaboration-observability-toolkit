"""Bounded evidence for attached conversations, independent of response roles."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

MISSING = ("unknown", "missing")
CONFLICT = ("unknown", "conflict")
DIRECT = ("attached", "header")
DATABASE = ("attached", "threads")
BOTH = ("attached", "both")
NEGATIVE = ("regular", "header")


def fields(pair):
    return dict(conversation_kind=pair[0], conversation_evidence=pair[1])


def read(row):
    return row.get("conversation_kind", "unknown"), row.get("conversation_evidence", "missing")


def header(payload):
    if "attached_thread" not in payload:
        return MISSING
    value = payload["attached_thread"]
    if type(value) is not bool:
        return "unknown", "invalid"
    return DIRECT if value else NEGATIVE


def combine(a, b):
    """Join repeated owner evidence without treating an absent field as false."""
    if a == b:
        return a
    if CONFLICT in (a, b):
        return CONFLICT
    if a[0] == b[0] == "unknown":
        return max((a, b), key=lambda v: ("missing", "parent_missing", "invalid").index(v[1]))
    if a[0] == "unknown":
        return b
    if b[0] == "unknown":
        return a
    if a[0] != b[0]:
        return CONFLICT
    return BOTH if a[0] == "attached" else min(a, b)


def supplement(metadata, path: Path):
    """Opt-in offline snapshot. Only obtain a predicate for each selected owner."""
    if not path.is_file() or path.is_symlink() or any(
            p.exists() and p.stat().st_size for p in (Path(str(path) + suffix) for suffix in ("-wal", "-journal"))):
        raise ValueError("invalid_threads_snapshot")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='threads'").fetchone():
            raise ValueError("invalid_threads_snapshot")
        db.execute("SELECT id,attached_thread_parent_id FROM threads LIMIT 0")
        for owner, meta in metadata.items():
            result = db.execute("""
                SELECT CASE WHEN attached_thread_parent_id IS NULL THEN 0
                       WHEN typeof(attached_thread_parent_id)='text' AND trim(attached_thread_parent_id)<>''
                       AND attached_thread_parent_id<>id THEN 1 ELSE -1 END
                FROM threads WHERE id=? LIMIT 2""", (owner,)).fetchall()
            if result == [(1,)]:
                meta["signal"] = combine(meta["signal"], DATABASE)
            elif result and result != [(0,)]:
                meta["signal"] = CONFLICT


def resolve(sessions):
    """Use only explicit spawn edges. No guesses from time, model or a common root."""
    resolved = {}
    for key in sessions:
        trail = []
        current = key
        seen = set()
        while current in sessions and current not in resolved:
            if current in seen:
                resolved[current] = CONFLICT
                break
            seen.add(current)
            row = sessions[current]
            signal = read(row)
            parent = row["parent_session_key"]
            if row["agent_role"] != "subagent" or signal[0] == "attached" or signal == CONFLICT:
                resolved[current] = signal
                break
            if parent not in sessions:
                # Preserve a previously resolved, signed subset when its parent is absent.
                resolved[current] = signal if signal[1] in ("parent", "invalid") else ("unknown", "parent_missing")
                break
            trail.append(current)
            current = parent
        for child in reversed(trail):
            kind, evidence = resolved[current]
            if kind == "unknown":
                result = CONFLICT if evidence == "conflict" else ("unknown", "parent_missing")
            else:
                result = ("regular" if kind == "regular" else "attached_descendant", "parent")
            # A signed subset can already attest ancestry. A legacy parent adds
            # no evidence, while an opposite classification is a conflict.
            prior = read(sessions[child])
            if prior[1] == "parent":
                result = combine(prior, result)
            resolved[child] = result
            current = child
    return resolved
