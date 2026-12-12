"""Infer subscription-window boundaries from ordered point observations only."""
from __future__ import annotations

from decimal import Decimal
from itertools import zip_longest

DRIFT_SECONDS = 60
KINDS = ("scheduled", "early", "plan_change", "insufficient")
RESET_KINDS = KINDS[:2]
LABELS = {"scheduled": "排定週期到期", "early": "提前重置", "plan_change": "方案變更",
          "insufficient": "證據不足"}


def _windows(row):
    """Match by actual length, including a weekly window that changes slots."""
    windows = {}
    for key in ("primary", "secondary"):
        window = row[key]
        if window:
            length = window["window_minutes"]
            windows[length] = window if length not in windows else None
    return windows


def prepare(samples):
    """Reject late observations of a previous cycle even across day/split bounds."""
    high_water, retired = {}, {}
    last_plan = None
    for row in samples:
        plan = row["plan_type"]
        valid = {}
        if plan not in (None, "unknown"):
            if plan != last_plan:
                high_water.clear()
                retired.clear()
            last_plan = plan
            for minutes, window in _windows(row).items():
                if not window:
                    continue
                reset = window["resets_at"]
                tolerance = min(DRIFT_SECONDS, minutes * 6)
                # A return to an already superseded schedule is a replay.
                # A previously unseen earlier deadline is only a correction:
                # display it, break comparability and do not infer a reset.
                if (reset <= row["at"].timestamp()
                        or reset <= retired.get(minutes, 0) + tolerance):
                    continue
                valid[minutes] = window
                prior = high_water.get(minutes)
                if prior and reset > prior + tolerance:
                    retired[minutes] = prior
                high_water[minutes] = reset
        row["valid_windows"] = valid
    return samples


def _boundary(a, b, old, new, invalid, anchor):
    if a["conflict"] or b["conflict"]:
        return "insufficient", "同時快照衝突"
    if "unknown" in (a["plan_type"], b["plan_type"]):
        return "insufficient", "方案未知"
    if a["plan_type"] != b["plan_type"]:
        return "plan_change", "方案不同，分母不可比"
    if not old or not new:
        return "insufficient", "窗口缺漏或不唯一"
    if old["window_minutes"] != new["window_minutes"]:
        return "insufficient", "窗口長度變動"
    left, right = a["at"].timestamp(), b["at"].timestamp()
    prior, following = old["resets_at"], new["resets_at"]
    span = new["window_minutes"] * 60
    if invalid or prior <= left or following <= right:
        return "insufficient", "已過期或延遲的快照"
    if right - left >= span:
        return "insufficient", "間隔達一個窗口，可能漏掉週期"
    tolerance = min(DRIFT_SECONDS, span // 10)
    if abs(following - anchor) <= tolerance:
        if right >= min(prior, anchor):
            return "insufficient", "舊排程已到期，未確認新週期"
        return None, None
    if following <= prior + tolerance:
        return "insufficient", "排程回退或累積漂移"
    if following > right + span + tolerance or prior > left + span + tolerance:
        return "insufficient", "重置時間超出窗口"
    if left < prior <= right:
        return "scheduled", "觀測跨過原到期時刻且排程已推進"
    if (right + tolerance < prior and new["used_percent"] < old["used_percent"]
            and left - tolerance <= following - span <= right + tolerance):
        return "early", "原到期前用量下降，新週期起點與觀測區間相符"
    return "insufficient", "排程改變，未確認週期切換"


def _point(row, window):
    return {"at": row["at"], "sources": row["sources"], "plan": row["plan_type"],
            "window": window, "available": row["available_resets"]}


def _segment(points):
    first, last = points[0], points[-1]
    values = [Decimal(str(point["window"]["used_percent"])) for point in points]
    delta = values[-1] - values[0]
    corrected = any(a > b for a, b in zip(values, values[1:]))
    return {"start": first["at"], "end": last["at"], "minutes": first["window"]["window_minutes"],
            "plan": first["plan"], "reset": first["window"]["resets_at"],
            "first": values[0], "last": values[-1], "samples": len(points),
            "points": delta if len(points) >= 2 and delta >= 0 else None, "corrected": corrected}


def history(samples):
    """Return disjoint same-window spans and evidence for every interrupted edge."""
    segments, events = [], []
    active, previous = {}, {}
    for index, row in enumerate(samples):
        current = _windows(row)
        valid = row["valid_windows"]
        if index:
            prior = samples[index - 1]
            # Match common durations first. A replacement or missing slot is a gap.
            common = sorted(previous.keys() & current.keys())
            removed = sorted(previous.keys() - current.keys())
            added = sorted(current.keys() - previous.keys())
            pairs = [(m, m) for m in common]
            pairs.extend(zip_longest(removed, added))
            if not pairs and prior["plan_type"] != row["plan_type"]:
                pairs.append((None, None))
            for before, after in pairs:
                old, new = previous.get(before), current.get(after)
                points = active.get(before)
                anchor = points[0]["window"]["resets_at"] if points else None
                kind, reason = _boundary(prior, row, old, new, not points or after not in valid, anchor)
                if not kind:
                    continue
                if points:
                    segments.append(_segment(active.pop(before)))
                events.append({"kind": kind, "reason": reason, "cause": "unknown", "complete": False,
                               "confidence": "推定" if kind in RESET_KINDS else
                                             "已觀測" if kind == "plan_change" else "無法判定",
                               "before": _point(prior, old), "after": _point(row, new)})
        for minutes, w in valid.items():
            active.setdefault(minutes, []).append(_point(row, w))
        previous = current
    segments.extend(_segment(points) for points in active.values())
    return {"segments": sorted(segments, key=lambda s: (s["start"], s["minutes"])), "events": events}
