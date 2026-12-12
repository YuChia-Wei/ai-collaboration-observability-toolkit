"""Closed projection from approved observations to local history v1."""
from __future__ import annotations

import datetime as dt
import math
from decimal import Decimal, InvalidOperation

from examples.antigravity.antigravity_otel_exporter import model_settings
from scripts import session_usage as usage

TOOLS = {"codex": "openai", "agy": "google", "junie": "jetbrains", "claude_code": "anthropic",
         "organization": "openai"}
POOLS = {"codex": ("codex_shared", "codex_extra"), "agy": ("gemini", "third_party", "google_api"),
         "junie": ("included", "top_up", "byok"), "claude_code": ("anthropic_api", "claude_plan"),
         "organization": ("openai_api", "promotional", "purchased")}
SOURCES = ("signed", "agy_result", "agy_usage", "junie", "jetbrains", "claude_delta",
           "org_usage", "org_cost", "statement", "prometheus")
ERROR = usage.ReportError
UNKNOWN = "unknown"


def require(valid):
    if not valid:
        raise ERROR("invalid_history_observation")


def count(value):
    require(type(value) is int and 0 <= value <= 2**63 - 1)
    return value


def amount(value, *, signed=False):
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ERROR("invalid_history_amount") from None
    require(number.is_finite() and abs(number) < 10**16 and number.as_tuple().exponent >= -12
            and (signed or number >= 0))
    return format(number, "f")


def stamp(value):
    if type(value) is int:
        value = dt.datetime.fromtimestamp(value, dt.timezone.utc).isoformat()
    result = usage._timestamp(value)
    require(result is not None)
    return result


def choice(value, allowed):
    return value if isinstance(value, str) and value in allowed else UNKNOWN


def model(value):
    gpt = usage.normalize_model(value)
    return gpt if gpt != "unmapped" else model_settings(value)[0]


def vendor(name):
    return {"gpt": "openai", "gemini": "google", "claude": "anthropic"}.get(name.split("-")[0], UNKNOWN)


def base(source, tool, at, pool=UNKNOWN):
    require(tool in TOOLS and source in SOURCES)
    require(pool == UNKNOWN or pool in POOLS[tool])
    return dict(source=source, tool=tool, provider=TOOLS[tool], observed=stamp(at), pool=pool,
                funding={"codex_shared": "subscription", "codex_extra": "credits", "included": "subscription",
                         "top_up": "credits", "gemini": "subscription", "third_party": "subscription",
                         "claude_plan": "subscription", "promotional": "grant", "purchased": "paid",
                         "byok": "byok", "google_api": "api", "openai_api": "api",
                         "anthropic_api": "api"}.get(pool, UNKNOWN))


def settings(row, raw, configured, *, actual=None):
    name, proven = model(configured), model(actual)
    effort = choice(raw.get("effort"), usage.EFFORTS)
    row.update(configured=name, actual=proven, vendor=vendor(name if proven == UNKNOWN else proven),
               effort=effort if effort != UNKNOWN else model_settings(configured)[1],
               speed=usage._tier(raw.get("speed")),
               role=choice(raw.get("role"), ("primary", "subagent", "approval_reviewer")),
               interface=choice(raw.get("interface"), ("cli", "desktop", "ide", "headless", "api")))
    row["evidence"] = "reported" if proven != UNKNOWN else "configured" if name != UNKNOWN else UNKNOWN


def from_report(report):
    for item in report["responses"]:
        row = base("signed", "codex", item["timestamp"])
        settings(row, dict(role=item["agent_role"], effort=item["reasoning_effort"],
                           speed=item["configured_service_tier"]), item["configured_model_id"])
        if item["model_basis"] == "routing_ambiguous":
            row["evidence"] = "ambiguous"
        t = item["tokens"]
        row.update(kind="response", tokens_in=t["input_tokens"], cached=t["cached_input_tokens"],
                   written=t["cache_write_input_tokens"], tokens_out=t["output_tokens"],
                   reasoning=t["reasoning_output_tokens"], estimated=item.get("estimated_credits"))
        yield ("response", item["response_key"]), row
    for item in report.get("usage_metrics", {}).get("account_snapshots", []):
        snapshot = {k: item[k] for k in ("observed_at", "plan_type", "primary", "secondary", "credits",
                                         "available_resets", "source") if k in item}
        yield ("snapshot", item["observation_key"]), dict(
            base("signed", "codex", item["observed_at"], "codex_shared"), kind="snapshot", snapshot=snapshot)


def execution(raw):
    """One explicit terminal result per execution. Never infer linkage by time."""
    source = raw["source"]
    tool = {"agy_result": "agy", "junie": "junie", "claude_delta": "claude_code"}[source]
    row = base(source, tool, raw["observed"], raw.get("pool", UNKNOWN))
    settings(row, raw, raw.get("configured"), actual=raw.get("reported_model") if source == "claude_delta" else None)
    row.update(kind="activity", caller="codex" if raw.get("caller") == "codex" and raw.get("linked") is True
               else UNKNOWN, outcome=choice(raw.get("status"), ("success", "error")))
    if "elapsed_ms" in raw:
        row["latency"] = count(raw["elapsed_ms"])
    # No stable, prompt-free Junie token contract has been verified.
    if source == "junie":
        row["problem"] = "unsupported"
    elif source == "claude_delta":
        t = raw["usage"]
        read, write = count(t["cacheRead"]), count(t["cacheCreation"])
        row.update(kind="response", tokens_in=count(count(t["input"]) + read + write), cached=read,
                   written=write, tokens_out=count(t["output"]))
    else:
        row["interface"] = "headless"
        result = raw["result"]
        row["outcome"] = choice(str(result["status"]).lower(), ("success", "error"))
        row["turn"] = count(result["num_turns"])
        require(row["turn"] > 0)
        if "duration_seconds" in result:
            seconds = result["duration_seconds"]
            require(type(seconds) in (float, int) and math.isfinite(seconds) and 0 <= seconds < 10**10)
            row["latency"] = round(seconds * 1000)
        if row["outcome"] == "success" and result.get("usage"):
            t = result["usage"]
            row.update(tokens_in=count(t["input_tokens"]), tokens_out=count(t["output_tokens"]))
            require(count(t["total_tokens"]) == row["tokens_in"] + row["tokens_out"])
            for name, field in (("cached", "cache_read_tokens"), ("reasoning", "thinking_tokens")):
                if field in t:
                    row[name] = count(t[field])
        else:
            row["problem"] = "no_usage"
    call = raw.get("call")
    require(usage._identity(call))
    return ("call", tool, call, row.get("turn", 1)), row


def agy_delta(previous, current):
    row = current.copy()
    if ((not previous and current["turn"] > 1) or (previous and (
            previous["turn"] + 1 != current["turn"] or previous["observed"] >= current["observed"]))):
        row["problem"] = "missing_baseline"
    for field in ("tokens_in", "tokens_out", "cached", "reasoning", "latency"):
        if field not in current:
            continue
        if previous:
            if field not in previous or current[field] < previous[field]:
                row.pop(field)
                if field in ("tokens_in", "tokens_out"):
                    row["problem"] = "counter_gap"
                continue
            row[field] -= previous[field]
    if row.get("problem"):
        for key in ("tokens_in", "tokens_out", "cached", "reasoning", "latency"):
            row.pop(key, None)
    else:
        row["kind"] = "response"
        for key, total in (("cached", "tokens_in"), ("reasoning", "tokens_out")):
            if row.get(key, 0) > row[total]:
                row.pop(key)
                row["problem"] = "subset_unknown"
    return row


def account(raw):
    source = raw["source"]
    tool = "agy" if source == "agy_usage" else "junie"
    pool = raw["pool"]
    require(pool in POOLS[tool] and pool not in ("byok", "google_api"))
    row = base(source, tool, raw["observed"], pool)
    unit = raw["unit"]
    require(unit in ("percent", "count", "ai_credits"))
    minutes = count(raw["minutes"]) if "minutes" in raw else None
    require(minutes is None or 0 < minutes <= 525960)
    row.update(kind="quota", unit=unit, minutes=minutes, remaining=amount(raw["remaining"]),
               deadline=stamp(raw["resets_at"]) if "resets_at" in raw else None,
               expires=stamp(raw["expires"]) if "expires" in raw else None)
    if unit == "percent":
        require(Decimal(row["remaining"]) <= 100)
        row["used"] = str(100 - Decimal(row["remaining"]))
    if unit == "count":
        count(raw["remaining"])
    return (source, pool, row["observed"], unit, minutes), row


def organization(raw):
    """One complete, disjoint organization bucket. Never import line item text."""
    source = raw["source"]
    row = base(source, "organization", raw["start_time"], "openai_api")
    row.update(until=stamp(raw["end_time"]), interface="api")
    require(row["observed"] < row["until"] and raw.get("complete") is True)
    if source == "org_usage":
        row.update(kind="api", tokens_in=count(raw["input_tokens"]), tokens_out=count(raw["output_tokens"]),
                   requests=count(raw["num_model_requests"]), configured=model(raw.get("model")))
        if "input_cached_tokens" in raw:
            row["cached"] = count(raw["input_cached_tokens"])
            require(row["cached"] <= row["tokens_in"])
        return (source, row["observed"], row["configured"]), row
    require(raw["amount"]["currency"] == "usd")
    category = raw["category"]
    require(category in ("token", "non_token", "unclassified"))
    row.update(kind="finance", category=category, value=amount(raw["amount"]["value"], signed=True),
               configured=model(raw.get("model")))
    return (source, row["observed"], category, row["configured"]), row


def statement(raw):
    category = raw["category"]
    require(category in ("grant", "grant_balance", "paid_balance", "applied", "cash", "subscription",
                         "list_estimate", "reported"))
    pool = {"grant": "promotional", "grant_balance": "promotional", "paid_balance": "purchased",
            "applied": "openai_api"}.get(category, UNKNOWN)
    tool = raw.get("tool", "organization")
    require(pool == UNKNOWN or tool == "organization")
    row = base("statement", tool, raw["observed"], pool)
    require(raw["currency"] == "usd")
    row.update(kind="finance", category=category, value=amount(raw["value"], signed=category == "cash"))
    if "expires" in raw:
        require(category in ("grant", "grant_balance", "paid_balance"))
        row["expires"] = stamp(raw["expires"])
    return ("statement", tool, category, row["observed"]), row


def project(raw):
    source = raw["source"]
    if "state" in raw:
        state = raw["state"]
        require(source in SOURCES and state in ("disabled", "unsupported", "no_activity", "error", "denied"))
        row = dict(source=source, kind="state", observed=stamp(raw["observed"]), problem=state)
        return ("state", source, row["observed"]), row
    if source in ("agy_result", "junie", "claude_delta"):
        return execution(raw)
    if source in ("agy_usage", "jetbrains"):
        return account(raw)
    if source in ("org_usage", "org_cost"):
        return organization(raw)
    require(source == "statement")
    return statement(raw)
