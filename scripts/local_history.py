"""Opt-in local ledger. Only a replaceable, key-free projection is mounted."""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import sqlite3
import sys
import time
from collections import Counter
from pathlib import Path

from scripts import history_sources as src
from scripts import session_insights as insights
from scripts import session_conversations as conversations
from scripts import session_quota, session_usage as usage

ROOT = Path(__file__).resolve().parents[1]
FAILURES = (OSError, ValueError, TypeError, OverflowError, ArithmeticError, KeyError, AttributeError,
            sqlite3.Error, RecursionError, RuntimeError)


def connect(folder, key):
    src.require(not folder.is_symlink())
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in ("private.sqlite", "read", "dashboards"):
        src.require(not (folder / name).is_symlink())
    db = sqlite3.connect(folder / "private.sqlite", timeout=15)
    db.executescript("""
        PRAGMA temp_store=MEMORY;
        CREATE TABLE IF NOT EXISTS metadata(name TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, revision TEXT);
        CREATE TABLE IF NOT EXISTS observations(
          identity TEXT PRIMARY KEY, chain TEXT, observed TEXT, imported TEXT, payload TEXT);
        CREATE INDEX IF NOT EXISTS observed ON observations(observed);
        CREATE TABLE IF NOT EXISTS lineage(
          owner TEXT PRIMARY KEY, parent TEXT, role TEXT, kind TEXT, evidence TEXT, seen TEXT);
    """)
    tag = "v1." + usage._key_id(key)
    with db:
        db.execute("INSERT OR IGNORE INTO metadata VALUES('format',?)", (tag,))
    if db.execute("SELECT value FROM metadata WHERE name='format'").fetchone()[0] != tag:
        db.close()
        raise usage.ReportError("history_key_mismatch")
    return db


def revision(path):
    src.require(path.is_file() and not path.is_symlink())
    info = path.stat()
    return f"{info.st_ino}:{info.st_size}:{info.st_mtime_ns}"


def _same_rollout(path, expected):
    """Only a changed or vanished file is retryable. Reject symlinks and other bad inputs."""
    try:
        return revision(path) == expected
    except (FileNotFoundError, usage.ReportError):
        if path.exists() or path.is_symlink():
            raise
        return False


def feed(path):
    with path.open("r", encoding="utf-8-sig") as stream:
        for line in stream:
            if line.strip():
                yield src.project(json.loads(line, object_pairs_hook=usage.unique_keys))


def result_stream(stream):
    """Project the final result immediately. No transcript spooling or echo."""
    configured = None
    for line in stream:
        if not line.strip():
            continue
        item = json.loads(line, object_pairs_hook=usage.unique_keys)
        if item.get("event") == "init":
            configured = item.get("init", {}).get("model")
        elif item.get("event") in (None, "result"):
            result = item.get("result", item)
            yield src.execution(dict(source="agy_result", observed=dt.datetime.now(dt.UTC).isoformat(),
                                     call=result["conversation_id"], result=result, configured=configured))


def sources(args, db, key, counters, now, cutoff):
    revisions = {}

    def changed(path):
        name = usage._pseudonym(key, "local-file", str(path.resolve()))
        if name in revisions:
            return None
        current = revision(path)
        if db.execute("SELECT revision FROM files WHERE path=?", (name,)).fetchone() == (current,):
            return None
        revisions[name] = (path, current)
        return name

    roots = args.source_root
    if roots:
        src.require(all(p.is_dir() and not p.is_symlink() for p in roots))
        changed_paths = {}
        for root in roots:
            for path in root.rglob("*.jsonl"):
                try:
                    if name := changed(path):
                        changed_paths[path] = name
                except (FileNotFoundError, usage.ReportError):
                    if not args.watch_seconds or path.exists() or path.is_symlink():
                        raise
                    counters["unstable"] += 1
        # In watch mode a single actively written file must not starve shorter, stable siblings.
        batches = ([p] for p in changed_paths) if args.watch_seconds else [list(changed_paths)]
        for batch in batches:
            if not batch:
                continue
            if args.watch_seconds:
                name = changed_paths[batch[0]]
                path, expected = revisions.pop(name)
            try:
                report = usage.collect_report(roots[0], key, additional_roots=roots[1:], changed_files=batch,
                                              include_account_usage=args.include_account_usage,
                                              threads_db=args.threads_db)
            except usage.ReportError as error:
                if (not args.watch_seconds or str(error) not in ("source_read_failed", "ambiguous_session_metadata")
                        or _same_rollout(path, expected)):
                    raise
                counters["unstable"] += 1
                continue
            if args.watch_seconds:
                if not _same_rollout(path, expected):
                    counters["unstable"] += 1
                    continue
                # A later append or rotation will be picked up by the next pass.
                db.execute("INSERT OR REPLACE INTO files VALUES(?,?)", (name, expected))
            usage.verify_collected_report(report, key)
            yield from records(report, args, counters, db, now, cutoff)
    for path in args.report:
        if changed(path):
            from scripts import session_usage_exchange as exchange
            yield from records(exchange.merge_reports([path], key, local_only=True), args, counters, db, now, cutoff)
    for path in args.feed:
        if changed(path):
            yield from feed(path)
    # Reject a moving input before committing any part of the scan.
    for name, (path, value) in revisions.items():
        src.require(value == revision(path))
        db.execute("INSERT OR REPLACE INTO files VALUES(?,?)", (name, value))


def records(report, args, counters, db, now, cutoff):
    diag = report["diagnostics"]
    counters["duplicates"] += diag["duplicate_response_records"]
    counters["invalid"] += sum(diag[k] for k in ("invalid_json_lines", "invalid_usage_records",
                                                "invalid_session_metadata", "unsupported_sessions"))
    for session in report["sessions"]:
        owner, parent = session["session_key"], session["parent_session_key"]
        role, seen = session["agent_role"], session["last_seen"] or now
        if seen < cutoff:
            continue
        signal = conversations.read(session)
        old = db.execute("SELECT parent,role,kind,evidence,seen FROM lineage WHERE owner=?", (owner,)).fetchone()
        if old:
            src.require(old[:2] == (parent, role))
            signal = conversations.combine(old[2:4], signal)
            seen = max(old[4], seen)
        db.execute("INSERT OR REPLACE INTO lineage VALUES(?,?,?,?,?,?)", (owner, parent, role, *signal, seen))
    owners = {r["response_key"]: r["session_key"] for r in report["responses"]}
    for identity, row in src.from_report(report):
        if row["kind"] == "response":
            row["_owner"] = owners[identity[1]]
        if row["kind"] != "snapshot" or args.include_account_usage:
            yield identity, row


def put(db, entries, key, now, cutoff, counters):
    last = None
    for identity, row in entries:
        source, at = row["source"], row["observed"]
        if at < cutoff:
            counters["outside"] += 1
            continue
        src.require(at <= now)
        digest = usage._pseudonym(key, "local-event", *identity)
        chain = (usage._pseudonym(key, "local-chain", identity[2]) if source == "agy_result"
                 else row.pop("_owner", None))
        payload = json.dumps(row, sort_keys=True, allow_nan=False, separators=(",", ":"))
        previous = db.execute("SELECT payload,chain FROM observations WHERE identity=?", (digest,)).fetchone()
        if previous:
            old = json.loads(previous[0])
            if source == "agy_result":
                old["observed"] = at
            if old != row:
                raise usage.ReportError("history_conflict")
            if chain and source == "signed":
                src.require(previous[1] in (None, chain))
                if previous[1] is None:
                    db.execute("UPDATE observations SET chain=? WHERE identity=?", (chain, digest))
            counters["duplicates"] += 1
            continue
        if last is None:
            last = dict(db.execute("SELECT json_extract(payload,'$.source'),max(observed) FROM observations GROUP BY 1"))
        counters["late"] += int(at < last.get(source, ""))
        db.execute("INSERT INTO observations VALUES(?,?,?,?,?)", (digest, chain, at, now, payload))


def quotas(samples, imported):
    """Reuse the signed timeline and boundary algorithm. Never expose the plan."""
    series, _ = insights.timeline(samples)
    history = session_quota.history(series)
    starts = {(s["start"], s["minutes"]) for s in history["segments"]}
    epoch, active, plan = 0, {}, None
    for sample in series:
        at = sample["at"]
        if plan != sample["plan_type"]:
            epoch += 1
            plan = sample["plan_type"]
        row = src.base("signed", "codex", at.isoformat(), "codex_shared")
        row.update(imported=imported[at], basis=epoch, evidence="+".join(sample["sources"]))
        balance = insights._balance(sample)
        yield dict(row, kind="balance", pool="codex_extra", funding="credits", unit="credits",
                   remaining=str(balance) if balance is not None else None, grants=sample["available_resets"],
                   problem="conflict" if sample["conflict"] else None)
        for minutes, window in session_quota._windows(sample).items():
            valid = minutes in sample["valid_windows"]
            if (at, minutes) in starts:
                active[minutes] = src.stamp(at.isoformat())
            used = window["used_percent"] if window else None
            forecast = insights._forecast(series, window, at) if valid and sample is series[-1] else None
            yield dict(row, kind="quota", minutes=minutes, used=used, unit="percent",
                       forecast=src.stamp(forecast) if forecast else None,
                       remaining=100 - used if used is not None else None,
                       deadline=src.stamp(window["resets_at"]) if window else None,
                       segment=active[minutes] if valid else None,
                       problem=None if valid else "not_comparable")
    for event in history["events"]:
        before, after = event["before"], event["after"]
        old, new = before["window"] or {}, after["window"] or {}
        row = src.base("signed", "codex", after["at"].isoformat(), "codex_shared")
        yield dict(row, kind="boundary", imported=max(imported[after["at"]], imported[before["at"]]),
                   prior=src.stamp(before["at"].isoformat()), problem=event["kind"],
                   evidence=event["confidence"], reason=event["reason"], minutes=new.get("window_minutes"),
                   old_minutes=old.get("window_minutes"), used=new.get("used_percent"),
                   old_used=old.get("used_percent"), origin="+".join(before["sources"]) + " → " +
                   "+".join(after["sources"]), old_deadline=src.stamp(old["resets_at"]) if old else None,
                   deadline=src.stamp(new["resets_at"]) if new else None)


def project(db):
    samples, imported, previous, ends = [], {}, {}, {}
    lineage = {owner: dict(parent_session_key=parent, agent_role=role, conversation_kind=kind,
                           conversation_evidence=evidence)
               for owner, parent, role, kind, evidence in db.execute("SELECT owner,parent,role,kind,evidence FROM lineage")}
    signals = conversations.resolve(lineage)
    seen = set()
    rows = []
    for chain, received, payload in db.execute(
            "SELECT chain,imported,payload FROM observations ORDER BY observed,identity"):
        row = json.loads(payload)
        at = insights.local_time(row["observed"])
        if row["kind"] == "snapshot":
            samples.append(row["snapshot"])
            imported[at] = max(imported.get(at, ""), received)
            continue
        if row["source"] == "signed" and row["kind"] == "response":
            row.update(conversations.fields(signals.get(chain, conversations.MISSING)))
            if chain:
                row["first_retained"] = chain not in seen
                seen.add(chain)
        elif chain:
            current = row
            row = src.agy_delta(previous.get(chain), current)
            previous[chain] = current
            row.pop("turn")
        if row["source"] in ("org_usage", "org_cost"):
            group = row["source"]
            detail = row["configured"] != src.UNKNOWN, row.get("category") != "unclassified"
            if group in ends:
                start, end, old_detail = ends[group]
                if start == row["observed"]:
                    src.require(end == row["until"] and old_detail == detail)
                else:
                    src.require(end <= row["observed"])
            ends[group] = (row["observed"], row["until"], detail)
        rows.append(dict(row, imported=received))
    rows.extend(quotas(samples, imported))
    return rows


def serialize(rows):
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    for row in rows:
        writer.writerow([json.dumps(row, ensure_ascii=False, allow_nan=False, separators=(",", ":"))])
    return output.getvalue()


def _write_if_changed(path, text):
    """Skip atomic replacement on exact replays. Never follow a pre-existing output symlink."""
    if not path.is_symlink() and path.is_file():
        data = memoryview(text.encode("utf-8"))
        if path.stat().st_size == len(data):
            chunk = 64 * 1024
            with path.open("rb") as current:
                if all(current.read(chunk) == data[i:i + chunk] for i in range(0, len(data), chunk)):
                    return
    usage.write_text(text, path)


def update(db, args, key, now, extra=(), *, skip_idle=False, heartbeat=False):
    from scripts import history_dashboards

    at = src.stamp(now.isoformat())
    counters = Counter()
    with db:
        db.execute("BEGIN IMMEDIATE")
        before = db.total_changes
        old = db.execute("SELECT value FROM metadata WHERE name='options'").fetchone()
        days = args.retain_days or (json.loads(old[0])[0] if old else 400)
        cutoff = src.stamp((now - dt.timedelta(days=days)).isoformat())
        snapshot = (usage._pseudonym(key, "threads-snapshot", str(args.threads_db.resolve()), revision(args.threads_db))
                    if args.threads_db else None)
        options = json.dumps([days, args.include_account_usage, "conversations-v1", snapshot])
        if old != (options,):
            db.execute("DELETE FROM files")
            db.execute("INSERT OR REPLACE INTO metadata VALUES('options',?)", (options,))
        counters["pruned"] = db.execute("DELETE FROM observations WHERE observed<?", (cutoff,)).rowcount
        db.execute("DELETE FROM lineage WHERE seen<?", (cutoff,))
        put(db, sources(args, db, key, counters, at, cutoff), key, at, cutoff, counters)
        if extra:
            put(db, extra, key, at, cutoff, counters)
        dest = args.store / "read"
        events = dest / "history.csv"
        scan = dest / "scan.csv"
        if args.watch_seconds and args.source_root:
            counters.setdefault("unstable", 0)
        status = serialize([dict(kind="scan", observed=at, imported=at, prior=cutoff, **counters)])
        if (skip_idle and db.total_changes == before and not args.prometheus_port
                and not events.is_symlink() and events.is_file() and not scan.is_symlink() and scan.is_file()):
            if not heartbeat and not counters["unstable"]:
                return False
            # Do not read or serialize all retained observations just to advance scan time.
            usage.write_text(status, scan)
            return
        rows = project(db)
        if args.prometheus_port:
            from scripts import session_insights_io
            start, end = bounds(args.a_from, args.a_to)
            chosen = [r for r in rows if r["kind"] == "response" and r["tool"] == "codex"
                      and start <= insights.local_time(r["observed"]) < end]
            tokens = sum(r["tokens_in"] + r["tokens_out"] for r in chosen)
            values = session_insights_io.reconcile(dict(start=start, end=end,
                                                        totals=dict(responses=len(chosen), total_tokens=tokens)),
                                                   args.prometheus_port)
            check = dict(kind="check", source="prometheus", observed=src.stamp(start.isoformat()),
                         until=src.stamp(end.isoformat()), local_tokens=tokens, **values)
            src.require(cutoff <= check["observed"] < check["until"] <= at)
            identity = usage._pseudonym(key, "check", check["observed"], check["until"])
            db.execute("INSERT OR REPLACE INTO observations VALUES(?,NULL,?,?,?)",
                       (identity, check["observed"], at, json.dumps(check)))
            rows = project(db)
        if args.summary:
            summary = share(rows, bounds(args.a_from, args.a_to), bounds(args.b_from, args.b_to),
                            (args.a_filter, args.b_filter))
        # Keep the writer lock through the atomic replace. Rebuild after interruptions.
        dest.mkdir(mode=0o700, exist_ok=True)
        history_dashboards.install(args.store / "dashboards", rows)
        if args.summary:
            _write_if_changed(args.summary, summary)
        _write_if_changed(events, serialize(rows))
        # Publish freshness last. An interrupted refresh must not claim newer coverage.
        usage.write_text(status, scan)


def bounds(left, right):
    src.require(left and right)
    a, b = insights.local_time(left), insights.local_time(right)
    src.require(a < b and not a.microsecond and not b.microsecond)
    return a, b


def share(rows, a, b, filters=((), ())):
    lines = ["# 匿名用量比較 · v1", "", "台北時間，含起點、不含終點。只列有可加總用量的回應。",
             "", "| 期間 | 回應 | 輸入 | 快取讀取 | 輸出 | 推理 | 總 tokens | 每筆 |",
             "|---|---:|---:|---:|---:|---:|---:|---:|"]
    means, totals, labels = [], [], []
    for label, (left, right), spec in zip("AB", (a, b), filters):
        options = dict(pair.split("=", 1) for pair in spec)
        src.require(options.keys() <= {"tool", "configured", "effort", "speed", "role", "conversation_kind",
                                       "conversation_evidence"})
        window = [r for r in rows if left <= insights.local_time(r["observed"]) < right]
        sample = [row for row in window if row["kind"] == "response"
                  and all(row.get(k) == v for k, v in options.items())]
        n = len(sample)

        def total(field):
            return sum(r[field] for r in sample) if sample and all(field in r for r in sample) else "未知"

        tokens = sum(r["tokens_in"] + r["tokens_out"] for r in sample)
        totals.append(tokens)
        means.append(tokens / n if n else None)
        names = sorted({r["tool"] + "/" + r["configured"] for r in sample})
        excluded = sum(r["kind"] in ("response", "activity") for r in window) - n
        uncertain = sum(r["evidence"] in ("ambiguous", "unknown") for r in sample)
        kinds = sorted({r["conversation_kind"] for r in sample if "conversation_kind" in r})
        labels.append(f"{label} 樣本涵蓋 " + ("、".join(names) or "無回應")
                      + ("，對話分類 " + "、".join(kinds) if kinds else "")
                      + f"。排除 {excluded} 筆，設定缺漏或路由有歧義 {uncertain} 筆。")
        values = [f"{label} {left:%F %T} – {right:%F %T}", n, total("tokens_in"), total("cached"),
                  total("tokens_out"), total("reasoning"), tokens if n else "未知",
                  round(tokens / n, 2) if n else "未知"]
        lines.append("| " + " | ".join(map(str, values)) + " |")
    lines.extend(["", *labels, "", "~~~text", "總 tokens（同一比例）"])
    for label, value, mean in zip("AB", totals, means):
        lines.append(label + " " + ("█" * round(28 * value / max(1, *totals)) if mean is not None else "未知"))
    conclusion = ("B 與 A 每筆相差 {:+.2f} tokens。".format(means[1] - means[0])
                  if None not in means else "樣本不足，無法比較。")
    lines.extend(["~~~", "", "結論　" + conclusion, "", "每筆 =（輸入 + 輸出）÷ 回應數。快取與推理已含在相應母項。",
                  "排除無基準的累計、帳戶快照、組織桶及缺值。未證明活動完整、實際扣額、品質或生產力。",
                  "建議在相同工作負荷及角色下擴大樣本，另核對來源缺口。", ""])
    return "\n".join(lines)


def register(sub):
    cli = sub.add_parser("local-history", help="Build private Grafana history from explicitly selected files.")
    cli.add_argument("--mode", required=True, choices=("core", "evaluation"))
    for name in ("store", "key-file"):
        cli.add_argument("--" + name, required=True, type=Path)
    for name in ("source-root", "report", "feed"):
        cli.add_argument("--" + name, type=Path, default=[], action="append")
    cli.add_argument("--include-account-usage", action="store_true")
    cli.add_argument("--threads-db", type=Path, help="Optional offline threads SQLite snapshot for rollout roots.")
    cli.add_argument("--agy-stdin", action="store_true")
    cli.add_argument("--retain-days", type=int, help="Initial default 400. Omit to keep the store policy.")
    for side in ("a", "b"):
        cli.add_argument("--" + side + "-filter", action="append", default=[], help="Summary field=value")
    cli.add_argument("--watch-seconds", type=int)
    cli.add_argument("--summary", type=Path)
    cli.add_argument("--prometheus-port", type=int)
    for name in ("a-from", "a-to", "b-from", "b-to"):
        cli.add_argument("--" + name)


def command(args):
    try:
        store = args.store.resolve()
        src.require(not store.is_relative_to(ROOT) and (args.retain_days is None or 1 <= args.retain_days <= 3650))
        src.require(not args.agy_stdin or args.watch_seconds is None)
        src.require(args.watch_seconds is None or args.watch_seconds >= 1)
        src.require(not args.threads_db or args.source_root)
        inputs = [args.key_file, *args.source_root, *args.report, *args.feed]
        if args.threads_db:
            inputs.append(args.threads_db)
        for path in inputs:
            src.require(not path.resolve().is_relative_to(store) and not store.is_relative_to(path.resolve()))
        if args.summary:
            src.require(args.summary.suffix == ".md" and not args.summary.resolve().is_relative_to(store)
                        and not args.summary.resolve().is_relative_to(ROOT)
                        and all(args.summary.resolve() != p.resolve() for p in inputs))
        key = usage.read_key(args.key_file)
        db = connect(args.store, key)
        try:
            if args.agy_stdin:
                # Never wait for CLI input while holding the writer lock.
                for entry in result_stream(sys.stdin):
                    update(db, args, key, dt.datetime.now(dt.UTC), [entry])
                    print("history_updated", flush=True)
                return
            refresh = 0
            while True:
                try:
                    # Fast watch polls file revisions, rebuilding only on change or heartbeat.
                    if update(db, args, key, dt.datetime.now(dt.UTC), skip_idle=bool(refresh),
                              heartbeat=time.monotonic() >= refresh) is not False:
                        refresh = time.monotonic() + 60
                        print("history_updated", flush=True)
                except FAILURES:
                    refresh = 0
                    if not args.watch_seconds:
                        raise
                    print("history_update_failed_retrying", file=sys.stderr, flush=True)
                if not args.watch_seconds:
                    break
                time.sleep(args.watch_seconds)
        except KeyboardInterrupt:
            print("history_stopped", file=sys.stderr)
        finally:
            db.close()
    except FAILURES as error:
        code = str(error) if isinstance(error, usage.ReportError) and str(error).startswith("history_") else "history_update_failed"
        raise RuntimeError(code) from None
