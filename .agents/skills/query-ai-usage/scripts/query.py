"""Read-only local Codex aggregates. No persistent key, report or network."""
import argparse
from collections import defaultdict
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import secrets
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))
from scripts import session_insights as insights, session_usage as usage


def attached_keys(roots, key):
    """Only the first metadata owner can establish direct attachment."""
    flags = defaultdict(set)
    for root in roots:
        for path in root.rglob("*.jsonl"):
            if path.is_symlink():
                continue
            with path.open(encoding="utf-8") as stream:
                for line in stream:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(event, dict) or event.get("type") != "session_meta":
                        continue
                    meta = event.get("payload")
                    if isinstance(meta, dict) and isinstance(meta.get("id"), str):
                        owner = usage._pseudonym(key, "session", meta["id"])
                        flags[owner].add(meta.get("attached_thread") is True)
                    break
    return {owner for owner, values in flags.items() if values == {True}}


def totals(rows):
    result = {k: sum(r["tokens"][k] for r in rows) for k in usage.TOKEN_FIELDS}
    return dict(responses=len(rows), threads=len({r["session_key"] for r in rows}), **result)


def grouped(rows, field):
    groups = defaultdict(list)
    for row in rows:
        groups[field(row)].append(row)
    return {name: totals(group)["total_tokens"] for name, group in sorted(groups.items())}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source-root", type=Path, action="append")
    p.add_argument("--end")
    begin = p.add_mutually_exclusive_group()
    begin.add_argument("--start")
    begin.add_argument("--hours", type=int)
    p.add_argument("--split-at")
    for flag in ("hourly", "groups", "side"):
        p.add_argument("--" + flag, action="store_true")
    args = p.parse_args()
    local = insights.local_time
    end = local(args.end) if args.end else datetime.now(insights.TAIPEI).replace(microsecond=0)
    start = local(args.start) if args.start else end.replace(hour=0, minute=0, second=0)
    if args.hours is not None:
        start = end - timedelta(hours=args.hours)
    split = local(args.split_at) if args.split_at else None
    if start >= end or (split and not start < split < end):
        p.error("invalid time range")
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    roots = args.source_root or [home / name for name in ("sessions", "archived_sessions")
                                 if (home / name).is_dir()]
    if not roots:
        p.error("no Codex source directories")
    key = secrets.token_bytes(32)
    report = usage.collect_report(roots[0], key, additional_roots=roots[1:], include_account_usage=True)
    data = insights.analyze(report, start, end, split)
    side = set()
    if args.side:
        if "conversations" in data["periods"][0]:
            side = {s["session_key"] for s in report["sessions"]
                    if s.get("conversation_kind") == "attached"}
        else:
            side = attached_keys(roots, key)
    rows = [(local(r["timestamp"]), r) for r in report["responses"]]
    samples = [s for s in data["series"] if start <= s["at"] < end]
    view = insights.account_view(samples, end)
    result = dict(sources=len(roots), start=start, end_exclusive=end,
                  total=data["totals"], daily={d["name"]: d["totals"] for d in data["days"]},
                  scan_complete=data["complete"], scan=report["diagnostics"],
                  snapshot=samples[-1]["at"] if samples else None,
                  state=view["state"], windows=view["windows"],
                  weekly=data["selected_week"], periods=[])
    result["events"] = [dict(kind=e["kind"], before=e["before"]["at"], after=e["after"]["at"])
                        for e in data["events"]]
    for period in data["periods"]:
        subset = [r for t, r in rows if period["start"] <= t < period["end"]]
        item = {k: period[k] for k in ("name", "start", "end", "first", "last", "weekly")}
        item.update(totals=totals(subset),
                    excluding_review=totals([r for r in subset if r["agent_role"] != "approval_reviewer"]),
                    by_role=grouped(subset, lambda r: r["agent_role"]),
                    by_model=grouped(subset, lambda r: r["model_id"]))
        if args.groups:
            item["groups"] = period["groups"]
        if args.hourly:
            item["hours"] = grouped(subset, lambda r: local(r["timestamp"]).strftime("%Y-%m-%d %H"))
        if args.side:
            item["attached"] = totals([r for r in subset if r["session_key"] in side])
            if "conversations" in period:
                item["conversations"] = period["conversations"]
                if args.groups:
                    item["conversation_groups"] = period["conversation_groups"]
        result["periods"].append(item)
    print(json.dumps(result, default=str, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (usage.ReportError, OSError, ValueError, OverflowError) as error:
        sys.exit(str(error) if isinstance(error, usage.ReportError) else type(error).__name__)
