"""Local, single-account observations. Never allocate account changes to groups."""
from __future__ import annotations

import datetime as dt
from bisect import bisect_right
from collections import defaultdict
from decimal import Decimal, localcontext
from itertools import groupby

from scripts import session_quota as quota
from scripts import session_conversations as conversations
from scripts import session_usage as usage

TAIPEI = dt.timezone(dt.timedelta(hours=8), "Asia/Taipei")
WEEK = 7 * 24 * 60
FRESH_SECONDS = 3600
SLOTS = ("primary", "secondary")
DIMENSIONS = ("configured_model_id", "reasoning_effort", "configured_service_tier", "agent_role")


def local_time(value: str) -> dt.datetime:
    try:
        instant = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if instant.tzinfo is None:
            instant = instant.replace(tzinfo=TAIPEI)
        return instant.astimezone(TAIPEI)
    except (ValueError, OverflowError):
        raise usage.ReportError("invalid_period_timestamp") from None


def timeline(snapshots: list[dict]) -> tuple[list[dict], int]:
    """Collapse cross-thread copies, retaining a gap at conflicting instants."""
    rows = []
    duplicates = 0
    ordered = sorted(snapshots, key=lambda s: local_time(s["observed_at"]))
    for at, group in groupby(ordered, lambda s: local_time(s["observed_at"])):
        copies = list(group)
        values = [{k: s[k] for k in ("plan_type", *SLOTS)} for s in copies]
        conflict = any(s != values[0] for s in values[1:])
        if not conflict:
            duplicates += len(values) - 1
        row = dict.fromkeys(values[0]) if conflict else values[0]
        # An incompatible balance or grant count must not erase quota evidence.
        balances = [s["credits"] for s in copies]
        credits = balances[0] if not conflict and all(c == balances[0] for c in balances) else None
        counts = {s["available_resets"] for s in copies if "available_resets" in s}
        sources = sorted({s.get("source", "unknown") for s in copies})
        rows.append(dict(row, at=at, conflict=conflict, credits=credits, sources=sources,
                         available_resets=counts.pop() if len(counts) == 1 and not conflict else None))
    return quota.prepare(rows), duplicates


def _balance(row: dict) -> Decimal | None:
    credits = row["credits"]
    if credits and not credits["unlimited"] and credits["balance"] is not None:
        return Decimal(credits["balance"])
    return None


def _net(rows: list[dict]) -> Decimal | None:
    if len(rows) < 2:
        return None
    first = rows[0]
    if any(r["plan_type"] != first["plan_type"] or r["plan_type"] in (None, "unknown")
           or _balance(r) is None for r in rows):
        return None
    with localcontext() as ctx:
        ctx.prec = 260
        return _balance(rows[-1]) - _balance(first)


def _window(row: dict, minutes: int) -> dict | None:
    matches = [row[s] for s in SLOTS if row[s] and row[s]["window_minutes"] == minutes]
    return matches[0] if len(matches) == 1 else None


def _forecast(rows: list[dict], window: dict, now: dt.datetime) -> int | None:
    """Recent monotone segment only. Return epoch seconds, bounded by reset."""
    newest = rows[-1]
    end = newest["at"]
    if newest["plan_type"] == "unknown" or window["used_percent"] >= 100:
        return None
    segment = []
    for r in reversed(rows):
        w = _window(r, window["window_minutes"])
        if (not w or r["plan_type"] != newest["plan_type"] or w["resets_at"] != window["resets_at"]
                or (end - r["at"]).total_seconds() > 86400
                or (segment and ((segment[-1][0] - r["at"]).total_seconds() > 6 * 3600
                                 or w["used_percent"] > segment[-1][1]))):
            break
        segment.append((r["at"], w["used_percent"]))
    span = (end - segment[-1][0]).total_seconds() if segment else 0
    if span < 3600 or len({value for _, value in segment}) < 3:
        return None
    delta = window["used_percent"] - segment[-1][1]
    estimate = end.timestamp() + span * (100 - window["used_percent"]) / delta
    if now.timestamp() < estimate < window["resets_at"]:
        return int(estimate)
    return None


def account_view(series: list[dict], now: dt.datetime) -> dict:
    """Display the newest point, never carry an old field into a newer reading."""
    rows = [r for r in series if r["at"] <= now]
    result = {"observed": None, "state": "missing", "windows": {}, "balance": None,
              "net": None, "days": []}
    if not rows:
        return result
    latest = rows[-1]
    result["observed"] = latest["at"].timestamp()
    days = defaultdict(list)
    for r in rows:
        age = (now.date() - r["at"].date()).days
        if age < 7:
            days[age].append(r)
    for age, samples in sorted(days.items()):
        last = samples[-1]
        weekly = _window(last, WEEK)
        result["days"].append({"age": age, "balance": _balance(last), "net": _net(samples),
                               "weekly": weekly["used_percent"] if weekly and
                               weekly["resets_at"] > last["at"].timestamp() and
                               (last["plan_type"] == "unknown" or WEEK in last["valid_windows"]) else None})
    if latest["conflict"]:
        result["state"] = "conflict"
    elif (now - latest["at"]).total_seconds() > FRESH_SECONDS:
        result["state"] = "stale"
    else:
        result.update(state="fresh", balance=_balance(latest), net=_net(days[0]),
                      available_resets=latest["available_resets"])
        for slot in SLOTS:
            w = latest[slot]
            if (w and w["resets_at"] > now.timestamp()
                    and (latest["plan_type"] == "unknown" or w["window_minutes"] in latest["valid_windows"])):
                result["windows"][slot] = {
                    **w, "remaining_percent": 100 - w["used_percent"],
                    "exhaustion": _forecast(rows, w, now),
                }
        if not result["windows"] and result["balance"] is None and result["available_resets"] is None:
            result["state"] = "unavailable"
    return result


def _totals(rows: list[dict]) -> dict:
    counts = usage._total(rows)
    return dict(counts, responses=len(rows),
                average=counts["total_tokens"] / len(rows) if rows else None)


def mix(rows: list[dict]) -> str:
    if not rows:
        return "無回應"
    models = {r["configured_model_id"] for r in rows if r["configured_model_id"] != "unmapped"}
    unknown = any(r["model_basis"] != "configured" for r in rows)
    if len(models) > 1:
        return "混用" + ("（含未確定）" if unknown else "")
    return "未確定" if unknown or not models else "單一設定 " + next(iter(models))


def _weekly(samples, rows, history):
    """Compute the observation total and the narrower efficiency numerator separately."""
    segments = [s for s in history["segments"] if s["minutes"] == WEEK]
    events = [e for e in history["events"] if any(
        (e[side]["window"] or {}).get("window_minutes") == WEEK for side in ("before", "after"))]
    eligible = sum(WEEK in s["valid_windows"] for s in samples) >= 2
    resets = sum(e["kind"] in quota.RESET_KINDS for e in events) if eligible else None
    result = dict(samples=len(samples), points=None, aligned_points=None, per_million=None, per_100=None,
                  tokens_per_point=None, matched=None, status="快照不足", start=None, end=None,
                  resets=resets, gaps=len(events), partial=True, excluded=len(rows))
    if len(samples) < 2:
        return dict(result, status="同時快照衝突" if samples and samples[0]["conflict"] else "快照不足")
    plans = {s["plan_type"] for s in samples} - {None, "unknown"}
    if len(plans) > 1 or not plans:
        return dict(result, status="方案變動或未知")
    comparable = [s for s in segments if s["points"] is not None]
    if not comparable:
        if any(s["conflict"] for s in samples):
            return dict(result, status="同時快照衝突")
        if any(s["corrected"] for s in segments):
            return dict(result, status="窗口內回落")
        if any(not _window(s, WEEK) for s in samples):
            return dict(result, status="週窗口不足或不唯一")
        if any(_window(s, WEEK)["resets_at"] <= s["at"].timestamp() for s in samples):
            return dict(result, status="窗口已過期")
        return dict(result, status="跨重置" if resets else "證據不足")
    aligned, numerator = [], Decimal(0)
    for segment in comparable:
        lo = bisect_right(rows, segment["start"], key=lambda r: r["at"])
        hi = bisect_right(rows, segment["end"], key=lambda r: r["at"])
        if any(r["tokens"]["total_tokens"] for r in rows[lo:hi]):
            aligned.extend(rows[lo:hi])
            numerator += segment["points"]
    matched = _totals(aligned)
    tokens, count = matched["total_tokens"], matched["responses"]
    delta = sum(s["points"] for s in comparable)
    result.update(points=float(delta), start=comparable[0]["start"], end=comparable[-1]["end"],
                  matched=matched, excluded=len(rows) - count, status=mix(aligned),
                  partial=bool(events or len(rows) != count or not count or numerator != delta
                               or any(s["corrected"] for s in segments)))
    if tokens and count:
        points = float(numerator)
        result.update(aligned_points=points, per_million=points * 1_000_000 / tokens,
                      per_100=points * 100 / count, tokens_per_point=tokens / points if points else None)
    return result


def _conversation_groups(rows, dimensions):
    groups = defaultdict(list)
    for row in rows:
        groups[tuple(row[k] for k in dimensions)].append(row)
    result = []
    for key, group in sorted(groups.items()):
        totals = _totals(group)
        inputs = totals["input_tokens"]
        threads = {r.get("session_key") for r in group}
        result.append(dict(zip(dimensions, key), **totals,
                           threads=len(threads) if None not in threads else None,
                           cache_percent=100 * totals["cached_input_tokens"] / inputs if inputs else None))
    return result


def _period(name, start, end, rows, samples):
    history = quota.history(samples)
    groups = defaultdict(list)
    for row in rows:
        groups[tuple(row[key] for key in DIMENSIONS)].append(row)
    return dict(name=name, start=start, end=end, totals=_totals(rows), mix=mix(rows),
                conversations=_conversation_groups(rows, ("conversation_kind",)),
                conversation_groups=_conversation_groups(rows, ("conversation_kind", "conversation_evidence",
                                                               *DIMENSIONS)),
                groups=[dict(zip(DIMENSIONS, key), **_totals(group)) for key, group in sorted(groups.items())],
                weekly=_weekly(samples, rows, history), net=_net(samples), **history,
                first=rows[0]["at"] if rows else None, last=rows[-1]["at"] if rows else None)


def analyze(report: dict, start: dt.datetime, end: dt.datetime, split: dt.datetime | None = None) -> dict:
    if (end <= start or (split and not start < split < end)
            or start.microsecond or end.microsecond or (split and split.microsecond)):
        raise usage.ReportError("invalid_period_bounds")
    metrics = report.get("usage_metrics", {})
    series, duplicates = timeline(metrics.get("account_snapshots", []))
    sessions = report.get("sessions", [])
    signals = {s["session_key"]: conversations.read(s) for s in sessions}
    rows = []
    for r in report["responses"]:
        signal = signals.get(r.get("session_key"), conversations.MISSING)
        rows.append(dict(r, at=local_time(r["timestamp"]), **conversations.fields(signal)))
    rows.sort(key=lambda r: r["at"])
    rows = [r for r in rows if start <= r["at"] < end]
    samples = [s for s in series if start <= s["at"] < end]
    bounds = [("before", start, split), ("after", split, end)] if split else [("whole", start, end)]
    periods = [_period(name, a, b, [r for r in rows if a <= r["at"] < b],
                       [s for s in samples if a <= s["at"] < b]) for name, a, b in bounds]
    daily_rows, daily_samples = defaultdict(list), defaultdict(list)
    for r in rows:
        daily_rows[r["at"].date()].append(r)
    for s in samples:
        daily_samples[s["at"].date()].append(s)
    days = []
    for date in sorted(daily_rows.keys() | daily_samples.keys()):
        midnight = dt.datetime.combine(date, dt.time(), TAIPEI)
        days.append(_period(date.isoformat(), max(start, midnight), min(end, midnight + dt.timedelta(days=1)),
                            daily_rows[date], daily_samples[date]))
    selected = _period("whole", start, end, rows, samples) if split else periods[0]
    return dict(periods=periods, days=days, totals=selected["totals"], series=series, duplicates=duplicates,
                conversations=selected["conversations"], conversation_groups=selected["conversation_groups"],
                threads_without_responses=sum(s.get("response_count") == 0 for s in sessions),
                events=selected["events"], segments=selected["segments"],
                selected_week=selected["weekly"], start=start, end=end,
                has_quota_pair=sum(bool(s["valid_windows"]) for s in samples) >= 2,
                available_resets=samples[-1]["available_resets"] if samples else None,
                diagnostics=report["diagnostics"], account_diagnostics=metrics.get("diagnostics", {}),
                complete=report["summary"]["metadata_complete"], card=report["rate_card_version"])
