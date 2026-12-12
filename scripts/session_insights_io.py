"""Explicit loopback only. Never forward credentials, proxy settings or redirects."""
from __future__ import annotations

import datetime as dt
import http.client
import json
import math
from urllib.parse import urlencode

from scripts import session_usage as usage
from scripts import session_quota as quota
from scripts.session_insights import account_view, TAIPEI, WEEK

V3 = ('ai_agent_token_usage_total{ai_agent_provider="openai",ai_agent_product="codex",'
      'accounting_schema="v3",service_namespace!~"^ai-collaboration(-cost|-role)?-fixture$",'
      'usage_class=~"input_uncached|input_cached|input_cache_write|output"}')
STATES = ("missing", "fresh", "stale", "conflict", "unavailable")
EVENT_LIMIT = 8


def _request(port: int, path: str, payload: dict | None = None) -> dict:
    if not 1 <= port <= 65535:
        raise usage.ReportError("invalid_loopback_port")
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        body = json.dumps(payload, allow_nan=False).encode() if payload is not None else None
        connection.request("POST" if body else "GET", path, body, {"Content-Type": "application/json"})
        response = connection.getresponse()
        if response.status != 200:
            raise usage.ReportError("local_request_failed")
        data = json.loads(response.read(1024 * 1024))
        if not isinstance(data, dict):
            raise usage.ReportError("local_response_invalid")
        return data
    except (OSError, http.client.HTTPException, json.JSONDecodeError, UnicodeError):
        raise usage.ReportError("local_request_failed") from None
    finally:
        connection.close()


def reconcile(period: dict, port: int) -> dict:
    seconds = int((period["end"] - period["start"]).total_seconds())
    # Prometheus ranges are left-open/right-closed at millisecond resolution.
    instant = int(period["end"].timestamp()) * 1000 - 1
    span = f"[{seconds}s]"
    counters = V3 + span
    up = 'up{job="otel-collector-exported"}' + span
    queries = {
        "increase": f"sum(increase({counters}))",
        "resets": f"sum(resets({counters}))",
        "series": f"count(count_over_time({counters}))",
        "usable": f"count(increase({counters}))",
        "min_samples": f"min(count_over_time({counters}))",
        "max_samples": f"max(count_over_time({counters}))",
        "scrapes": f"sum(count_over_time({up}))",
        "success": f"sum(sum_over_time({up}))",
    }
    result = {}
    for key, query in queries.items():
        params = urlencode({"time": f"{instant // 1000}.{instant % 1000:03}", "query": query})
        payload = _request(port, "/api/v1/query?" + params)
        try:
            if payload["status"] != "success" or payload.get("warnings") or payload["data"]["resultType"] != "vector":
                raise usage.ReportError("prometheus_partial_result")
            vector = payload["data"]["result"]
            value = float(vector[0]["value"][1]) if vector else None
            if len(vector) > 1 or (value is not None and not math.isfinite(value)):
                raise ValueError()
        except (KeyError, IndexError, ValueError, TypeError, OverflowError):
            raise usage.ReportError("prometheus_invalid_result") from None
        result[key] = value
    total = period["totals"]
    result["gap"] = (result["increase"] - total["total_tokens"]
                     if result["increase"] is not None and total["responses"] else None)
    result["expected"] = seconds / 30
    return result


def telemetry(analysis: dict, now: dt.datetime) -> dict:
    """Build fixed gauges from aggregates only, with a common batch timestamp."""
    metrics = {}
    milliseconds = int(now.timestamp() * 1000)
    timestamp = str(milliseconds * 1_000_000)

    def emit(name, value, **labels):
        if value is None:
            return
        attributes = [{"key": k, "value": {"stringValue": v}} for k, v in labels.items()]
        points = metrics.setdefault(name, [])
        points.append({"timeUnixNano": timestamp, "asDouble": float(value), "attributes": attributes})

    emit("export_seconds", milliseconds / 1000)
    view = account_view(analysis["series"], now)
    emit("account_state", STATES.index(view["state"]))
    emit("observed_seconds", view["observed"])
    emit("credits_balance", view["balance"])
    emit("credits_net", view["net"])
    emit("available_resets", view.get("available_resets"))
    # Import-time gauges, never backdated counter increments. The bounds of
    # the observation interval are values and the slot vocabulary is fixed.
    events = analysis["events"]
    emit("quota_start_seconds", analysis["start"].timestamp())
    emit("quota_end_seconds", analysis["end"].timestamp())
    emit("quota_observed_points", analysis["selected_week"]["points"])
    emit("quota_weekly_resets", analysis["selected_week"]["resets"])
    for kind in quota.KINDS:
        if kind in quota.RESET_KINDS and not analysis["has_quota_pair"]:
            continue
        emit("quota_transitions", sum(event["kind"] == kind for event in events), type=kind)
    for rank, event in enumerate(reversed(events[-EVENT_LIMIT:])):
        window = event["after"]["window"] or event["before"]["window"]
        labels = dict(stage=f"e{rank}", type="weekly" if window and window["window_minutes"] == WEEK else "other")
        emit("quota_event_batch", milliseconds / 1000, **labels)
        emit("quota_event_kind", quota.KINDS.index(event["kind"]) + 1, **labels)
        for edge in ("before", "after"):
            emit("quota_event_" + edge, event[edge]["at"].timestamp(), **labels)
    for slot, window in view["windows"].items():
        for key in ("window_minutes", "used_percent", "remaining_percent", "resets_at", "exhaustion"):
            emit(key, window[key], type=slot)
    for day in view["days"]:
        for key in ("weekly", "balance", "net"):
            emit("daily_" + key, day[key], stage="d" + str(day["age"]))

    for p in analysis["periods"]:
        stage = p["name"]
        emit("start_seconds", p["start"].timestamp(), stage=stage)
        emit("end_seconds", p["end"].timestamp(), stage=stage)
        emit("metadata_complete", int(analysis["complete"]), stage=stage)
        weekly = p["weekly"]
        for key in ("points", "aligned_points", "per_million", "per_100", "tokens_per_point",
                    "samples", "resets", "excluded", "gaps"):
            emit("weekly_" + key, weekly[key], stage=stage)
        if weekly["matched"]:
            for key in ("responses", "total_tokens"):
                emit("matched_" + key, weekly["matched"][key], stage=stage)
        emit("period_mix", 1 if p["mix"].startswith("單一") else 2 if p["mix"].startswith("混用") else 0, stage=stage)
        emit("weekly_status", {"快照不足": 1, "同時快照衝突": 2, "方案變動或未知": 3,
                               "週窗口不足或不唯一": 4, "跨重置": 5, "窗口已過期": 6,
                               "窗口內回落": 7, "無回應": 8, "證據不足": 9}.get(
                                   weekly["status"], 10 if weekly["partial"] else 0), stage=stage)
        if len(p["groups"]) > 128:
            raise usage.ReportError("too_many_local_groups")
        for group in p["groups"]:
            model = group["configured_model_id"]
            for key in (*usage.TOKEN_FIELDS, "responses"):
                emit(key, group[key], stage=stage,
                     type=group["reasoning_effort"], tier=group["configured_service_tier"],
                     agent_role=group["agent_role"],
                     **({"gen_ai.request.model": model} if model != "unmapped" else {}))
    return {"resourceMetrics": [{
        "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "codex-local-insights"}}]},
        "scopeMetrics": [{"metrics": [{"name": "codex_local_" + name, "gauge": {"dataPoints": points}}
                                      for name, points in metrics.items()]}],
    }]}


def publish(analysis: dict, port: int) -> None:
    payload = telemetry(analysis, dt.datetime.now(TAIPEI))
    result = _request(port, "/v1/metrics", payload)
    if result.get("partialSuccess"):
        raise usage.ReportError("local_export_partial")
