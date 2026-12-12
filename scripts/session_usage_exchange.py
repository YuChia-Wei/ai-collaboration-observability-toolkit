#!/usr/bin/env python3
"""Validate and merge signed, pseudonymous session reports; export summary CSV."""
from __future__ import annotations

import csv
import datetime as dt
import hashlib
import hmac
import io
import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import SchemaError

from scripts import session_usage as usage
from scripts import session_conversations as conversations


SCHEMA_PATH = Path(__file__).resolve().parents[1] / "schemas/session-usage-report.schema.json"
TOKEN_FIELDS = (
    "input_tokens", "cached_input_tokens", "cache_write_input_tokens",
    "output_tokens", "reasoning_output_tokens", "total_tokens",
)
CSV_COLUMNS = (
    "rate_card_version", "session_key", "root_session_key", "session_status",
    "agent_role", "configured_model_id", "actual_model_id", "model_id",
    "model_basis", "reasoning_effort", "configured_service_tier", "tier_basis",
    "response_count", *TOKEN_FIELDS, "estimated_credits", "unpriced_tokens",
    "pricing_status",
)
POLICY_CSV_COLUMNS = (
    "operation", "operation_basis", "charge_class", "pricing_basis", "non_billable_tokens",
    "pricing_policy_version", "pricing_policy_sha256", "policy_scope", "policy_sources",
    "policy_temporal_basis", "policy_local_activation", "policy_official_effective_from",
)
_DESCRIPTOR_METADATA = ("parent_session_key", "agent_role")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise usage.ReportError("invalid_report_json")
        result[key] = value
    return result


def _reject_constant(_value: str) -> None:
    raise usage.ReportError("invalid_report_json")


def _load_json(path: Path, error_code: str) -> Any:
    try:
        return json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
    except usage.ReportError:
        raise
    except (OSError, UnicodeError, ValueError, RecursionError):
        raise usage.ReportError(error_code) from None


def _validator() -> Draft202012Validator:
    schema = _load_json(SCHEMA_PATH, "report_schema_unavailable")
    try:
        Draft202012Validator.check_schema(schema)
        return Draft202012Validator(schema, format_checker=FormatChecker())
    except (SchemaError, ValueError, TypeError, RecursionError):
        # Schema diagnostics must not disclose local paths or input payloads.
        raise usage.ReportError("report_schema_unavailable") from None


def _validate_report(report: Any, validator: Draft202012Validator) -> None:
    try:
        valid = validator.is_valid(report)
    except (ValueError, TypeError, RecursionError):
        valid = False
    if not valid:
        raise usage.ReportError("invalid_report_schema")


def _merge_descriptor(current: dict[str, Any], incoming: dict[str, Any]) -> None:
    if any(current[field] != incoming[field] for field in _DESCRIPTOR_METADATA):
        raise usage.ReportError("conflicting_session_metadata")
    if current["status"] != incoming["status"]:
        current["status"] = "partial"
    current.update(conversations.fields(conversations.combine(conversations.read(current),
                                                              conversations.read(incoming))))
    for field, choose in (("first_seen", min), ("last_seen", max)):
        values = [value for value in (current.get(field), incoming.get(field)) if value]
        current[field] = choose(
            values, key=lambda value: dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        ) if values else None


def _validate_response(response: dict[str, Any], card: dict[str, Any]) -> None:
    if usage._tokens(response["tokens"]) is None:
        raise usage.ReportError("invalid_response_tokens")
    if (
        (response["model_basis"] == "configured" and (
            response["model_id"] == "unmapped"
            or response["model_id"] != response["configured_model_id"]
        ))
        or (response["model_basis"] != "configured" and response["model_id"] != "unmapped")
        or ((response["tier_basis"] == "configured")
            != (response["configured_service_tier"] != "unknown"))
    ):
        raise usage.ReportError("invalid_response_metadata")
    modern = "operation_policy" in card
    if modern:
        bases = {"approval_auto_review": {"codex_auto_review_signal"},
                 "model_response": {"turn_context", "thread_settings"}, "unknown": {"missing_context"}}
        if (response["operation_basis"] not in bases[response["operation"]]
                or (response["operation_basis"] == "thread_settings" and (
                    response["configured_model_id"] == "unmapped" or response["model_basis"] == "unknown"))
                or (response["operation"] == "approval_auto_review" and (
                    response["agent_role"] != "approval_reviewer"
                    or response["configured_model_id"] != "unmapped"
                    or response["model_id"] != "unmapped"
                    or response["model_basis"] == "configured"))
                or (response["operation"] == "unknown" and response["model_basis"] == "configured")):
            raise usage.ReportError("invalid_response_operation")
    expected = dict(response)
    usage._price(expected, card)
    pricing_fields = ("estimated_credits", "unpriced_tokens", "pricing_status", "credit_multiplier")
    if modern:
        pricing_fields += ("non_billable_tokens", "charge_class", "pricing_basis")
    if any(response[field] != expected[field] for field in pricing_fields):
        raise usage.ReportError("invalid_response_pricing")


def merge_reports(
    paths: Iterable[Path], key: bytes, *, rate_card: dict | None = None,
    local_only: bool = False,
) -> dict:
    """Merge authenticated response records, recalculating every aggregate.

    Response overlap is idempotent. Diagnostic counters are source-report maxima,
    so partial or invalid source observations survive overlap without becoming
    purported company-wide sums. CSV exports are deliberately not importable.
    """
    if not isinstance(key, bytes) or len(key) != 32:
        raise usage.ReportError("invalid_hmac_key")
    validator = _validator()
    card = rate_card if rate_card is not None else usage.load_rate_card()
    usage._validate_card(card)
    expected_key_id = usage._key_id(key)
    expected_digest = usage._card_digest(card)
    expected_version = card.get("rate_card_version", card.get("version"))
    responses: dict[str, dict[str, Any]] = {}
    descriptors: dict[str, dict[str, Any]] = {}
    diagnostics: dict[str, int] = {}
    includes_subagents = False
    report_count = 0
    metric_sources = []

    for path in paths:
        report_path = Path(path)
        if report_path.is_symlink():
            raise usage.ReportError("symlink_report_rejected")
        report = _load_json(report_path, "invalid_report_json")
        _validate_report(report, validator)
        if report["key_id"] != expected_key_id:
            raise usage.ReportError("company_key_mismatch")
        unsigned = {name: value for name, value in report.items() if name != "signature"}
        signature = hmac.new(key, usage._canonical(unsigned), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, report["signature"]):
            raise usage.ReportError("invalid_report_signature")
        if local_only and (report_count or report["scope"]["selection"] != "all_sessions"
                           or not report["scope"]["includes_subagents"]):
            raise usage.ReportError("requires_single_all_sessions_export")
        if (
            report["rate_card_version"] != expected_version
            or report["rate_card_sha256"] != expected_digest
        ):
            raise usage.ReportError("rate_card_mismatch")
        if "operation_policy" in card:
            if (report["schema_version"] != "session-usage/v3"
                    or report["pricing_policy"] != card["operation_policy"]
                    or report["pricing_policy_sha256"] != usage._card_digest(card["operation_policy"])):
                raise usage.ReportError("pricing_policy_mismatch")
        elif report["schema_version"] == "session-usage/v3":
            raise usage.ReportError("pricing_policy_mismatch")
        report_count += 1
        if "usage_metrics" in report:
            from scripts.session_usage_metrics import validate_metrics
            validate_metrics(report["usage_metrics"], {row["session_key"] for row in report["sessions"]}, key)
            metric_sources.append(report["usage_metrics"])
        includes_subagents = includes_subagents or report["scope"]["includes_subagents"]
        for name, count in report["diagnostics"].items():
            diagnostics[name] = max(diagnostics.get(name, 0), count)
        for descriptor in report["sessions"]:
            session_key = descriptor["session_key"]
            if session_key in descriptors:
                _merge_descriptor(descriptors[session_key], descriptor)
            else:
                descriptors[session_key] = dict(descriptor)
        for response in report["responses"]:
            response_key = response["response_key"]
            previous = responses.get(response_key)
            if previous is not None and previous != response:
                raise usage.ReportError("conflicting_response_records")
            _validate_response(response, card)
            responses[response_key] = response

    if not report_count:
        raise usage.ReportError("no_reports_selected")
    if any(response["session_key"] not in descriptors for response in responses.values()):
        raise usage.ReportError("invalid_report_relationships")
    for response in responses.values():
        descriptor = descriptors[response["session_key"]]
        if (
            response["parent_session_key"] != descriptor["parent_session_key"]
            or (response["agent_role"] != descriptor["agent_role"]
                and response["agent_role"] != "approval_reviewer")
        ):
            raise usage.ReportError("invalid_report_relationships")
    result = usage._assemble_report(
        list(responses.values()), list(descriptors.values()), diagnostics, key, card,
        selection="merged_reports", includes_subagents=includes_subagents,
    )
    if metric_sources:
        from scripts.session_usage_metrics import attach_metrics, merge_metrics
        result = attach_metrics(result, merge_metrics(metric_sources, key), key)
    _validate_report(result, validator)
    return result


def render_csv(report: dict) -> str:
    """Render approved group columns only, retaining unsupported session rows."""
    _validate_report(report, _validator())
    output = io.StringIO(newline="")
    metric_columns = (
        "record_type", "observed_at", "observation_key", "metric_source", "metric_scope",
        "plan_type", "has_credits", "unlimited_credits", "credit_balance", "ordinary_usage_allowed", "available_resets",
        "primary_used_percent", "primary_window_minutes", "primary_resets_at",
        "secondary_used_percent", "secondary_window_minutes", "secondary_resets_at",
        "official_estimate_status", "official_estimated_credits", "estimated_usage_credits_micros",
        "estimated_usage_usd_micros", "official_speed", "net_new_input_tokens",
    ) if "usage_metrics" in report else ()
    policy_columns = POLICY_CSV_COLUMNS if report["schema_version"] == "session-usage/v3" else ()
    local_columns = (*CSV_COLUMNS, *policy_columns)
    columns = (*local_columns, *metric_columns)
    policy_metadata = {}
    if policy_columns:
        policy = report["pricing_policy"]
        policy_metadata = dict(pricing_policy_version=policy["version"], pricing_policy_sha256=report["pricing_policy_sha256"],
                               policy_scope=policy["scope"], policy_sources=";".join(policy["sources"]),
                               policy_temporal_basis=policy["temporal_basis"], policy_local_activation=policy["local_activation"],
                               policy_official_effective_from=policy["official_effective_from"])
    writer = csv.DictWriter(output, fieldnames=columns, lineterminator="\n")
    writer.writeheader()
    descriptors = {item["session_key"]: item for item in report["sessions"]}
    rows: list[dict[str, Any]] = []
    grouped_sessions: set[str] = set()
    for group in report["groups"]:
        session_key = group["session_key"]
        grouped_sessions.add(session_key)
        row = {column: group.get(column, "") for column in local_columns}
        row["rate_card_version"] = report["rate_card_version"]
        row["session_status"] = descriptors.get(session_key, {}).get("status", "partial")
        row.update(policy_metadata)
        if metric_columns:
            row["record_type"] = "local_estimate"
        for field in TOKEN_FIELDS:
            row[field] = group["tokens"][field]
        rows.append(row)
    for descriptor in report["sessions"]:
        if descriptor["session_key"] in grouped_sessions:
            continue
        rows.append({
            "rate_card_version": report["rate_card_version"],
            "session_key": descriptor["session_key"],
            "session_status": descriptor["status"],
            "agent_role": descriptor["agent_role"],
            **policy_metadata,
            **({"record_type": "local_unavailable"} if metric_columns else {}),
        })
    if metric_columns:
        from decimal import Decimal
        for snapshot in report["usage_metrics"]["account_snapshots"]:
            credits = snapshot["credits"] or {}
            row = {"record_type": "account_snapshot", "session_key": snapshot["observed_in_session_key"],
                   "observed_at": snapshot["observed_at"], "observation_key": snapshot["observation_key"],
                   "metric_source": snapshot["source"], "metric_scope": snapshot["scope"],
                   "plan_type": snapshot["plan_type"], "has_credits": credits.get("has_credits"),
                   "unlimited_credits": credits.get("unlimited"), "credit_balance": credits.get("balance"),
                   "available_resets": snapshot.get("available_resets"),
                   "ordinary_usage_allowed": snapshot["ordinary_usage_allowed"]}
            for period in ("primary", "secondary"):
                window = snapshot[period] or {}
                for name in ("used_percent", "window_minutes", "resets_at"):
                    row[f"{period}_{name}"] = window.get(name)
            rows.append(row)
        for estimate in report["usage_metrics"]["thread_estimates"]:
            base = {"session_key": estimate["session_key"], "observed_at": estimate["observed_at"],
                    "observation_key": estimate["observation_key"], "metric_source": estimate["source"],
                    "metric_scope": estimate["scope"], "official_estimate_status": estimate["status"]}
            micros = estimate["estimated_usage_credits_micros"]
            rows.append({**base, "record_type": "official_thread_total" if micros is not None else "official_thread_unavailable",
                         "estimated_usage_credits_micros": micros,
                         "estimated_usage_usd_micros": estimate["estimated_usage_usd_micros"],
                         "official_estimated_credits": usage._number(Decimal(micros) / Decimal(1_000_000)) if micros is not None else None})
            for group in estimate["groups"]:
                rows.append({**base, "record_type": "official_thread_group", "model_id": group["model_id"],
                             "reasoning_effort": group["reasoning_effort"], "official_speed": group["speed"],
                             **{name: group[name] for name in ("net_new_input_tokens", "cached_input_tokens", "input_tokens", "output_tokens", "total_tokens")},
                             "estimated_usage_credits_micros": group["estimated_usage_credits_micros"],
                             "official_estimated_credits": usage._number(Decimal(group["estimated_usage_credits_micros"]) / Decimal(1_000_000))})
    for row in sorted(rows, key=lambda item: tuple(str(item.get(column) or "") for column in CSV_COLUMNS)):
        writer.writerow(row)
    return output.getvalue()
