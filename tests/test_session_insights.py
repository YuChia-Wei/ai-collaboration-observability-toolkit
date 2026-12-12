"""No account access, networking, or environment-dependent wall clock."""
import datetime as dt
import json
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import yaml

from scripts import session_insights as insights
from scripts import session_insights_io as io
from scripts import session_insights_report as markdown
from scripts import session_usage
from scripts.codex_account_usage import normalize_rate_limits

ROOT = Path(__file__).resolve().parents[1]
START = insights.local_time("2026-10-10T22:00")
HOUR = dt.timedelta(hours=1)


def snapshot(hour, used, balance="50", plan="plus", slot="secondary", reset=48):
    return normalize_rate_limits({
        "plan_type": plan, "other_private_data": "NEVER_EXPORT",
        slot: {"used_percent": used, "resets_at": int((START + reset * HOUR).timestamp()),
               "window_minutes": insights.WEEK},
        "credits": {"has_credits": True, "unlimited": False, "balance": balance},
    }, (START + hour * HOUR).isoformat())


def response(hour, model="gpt-8-mini", role="primary"):
    return dict(timestamp=(START + hour * HOUR).isoformat(), configured_model_id=model,
                reasoning_effort="high", configured_service_tier="fast", agent_role=role,
                model_basis="configured" if model != "unmapped" else "unknown",
                session_key="NEVER_EXPORT", response_key="NEVER_EXPORT",
                tokens=dict(input_tokens=800, cached_input_tokens=350, cache_write_input_tokens=100,
                            output_tokens=200, reasoning_output_tokens=100, total_tokens=1000))


def analyze(observations, rows=None, split=None):
    return insights.analyze(dict(usage_metrics={"account_snapshots": observations},
                                 responses=rows or [], diagnostics={}, summary={"metadata_complete": True},
                                 rate_card_version="synthetic"), START, START + 4 * HOUR, split)


def account(observations, hour=3):
    return insights.account_view(insights.timeline(observations)[0], START + hour * HOUR)


class InsightTests(unittest.TestCase):
    def test_scheduled_expiry_preserves_source_bounds_and_no_redemption_inference(self):
        a = dict(snapshot(0, 80, reset=1), source="rollout", available_resets=3)
        b = dict(snapshot(1.5, 4, reset=169), source="app_server", available_resets=2)
        result = analyze([b, a, b])
        self.assertEqual(len(result["events"]), 1)
        event = result["events"][0]
        self.assertEqual(event["kind"], "scheduled")
        self.assertEqual(event["cause"], "unknown")
        self.assertFalse(event["complete"])
        self.assertEqual(event["before"]["sources"], ["rollout"])
        self.assertEqual(event["after"]["sources"], ["app_server"])
        self.assertEqual(event["before"]["at"], START)
        self.assertEqual(event["after"]["at"], START + 1.5 * HOUR)
        self.assertEqual(event["before"]["window"], a["secondary"])
        self.assertEqual(event["after"]["window"], b["secondary"])
        self.assertIsNone(result["selected_week"]["points"])
        self.assertEqual(result["available_resets"], 2)
        self.assertIn("排定週期到期", markdown.render(result))
        self.assertIn("未知", markdown.render(result))

    def test_drift_corrections_and_available_count_are_not_resets(self):
        samples = [dict(snapshot(i / 2, pct), available_resets=i)
                   for i, pct in enumerate([39, 44, 41, 44, 42, 45])]
        for i, s in enumerate(samples):
            s["secondary"]["resets_at"] += i % 3
        result = analyze(samples)
        self.assertEqual(result["events"], [])
        self.assertEqual(result["selected_week"]["points"], 6)
        self.assertTrue(result["segments"][0]["corrected"])
        self.assertFalse(analyze([snapshot(0, 40), snapshot(1, 0)])["events"])

    def test_no_false_resets_after_delays_or_window_and_plan_switches(self):
        first = snapshot(0, 80)
        new = snapshot(1, 0, reset=169)
        delayed = snapshot(2, 80)
        again = snapshot(3, 1, reset=169)
        result = analyze([again, new, first, delayed, first])
        self.assertEqual(result["selected_week"]["resets"], 1)
        self.assertEqual([event["kind"] for event in result["events"]],
                         ["early", "insufficient", "insufficient"])
        # After rejecting the late old cycle only one usable sample remains.
        self.assertIsNone(result["days"][1]["weekly"]["resets"])
        self.assertIsNone(result["days"][1]["weekly"]["points"])
        self.assertFalse(account([first, new, delayed], hour=2)["windows"])
        switched = snapshot(1, 0, reset=4)
        switched["secondary"]["window_minutes"] = 300
        for other in (switched, dict(new, secondary=None), snapshot(1, 0, reset=50),
                      snapshot(1, 0, reset=170), snapshot(1, 0, reset=1)):
            uncertain = analyze([first, other])
            self.assertIn(uncertain["selected_week"]["resets"], (None, 0))
            self.assertEqual(uncertain["events"][0]["kind"], "insufficient")
        changed = analyze([snapshot(0, 39), snapshot(1, 86),
                           snapshot(2, 0, plan="pro", reset=170), snapshot(3, 1, plan="pro", reset=170)])
        self.assertIsNone(changed["selected_week"]["points"])
        self.assertEqual(changed["events"][0]["kind"], "plan_change")
        self.assertEqual([s["points"] for s in changed["segments"]], [47, 1])

    def test_only_covered_segments_contribute_to_efficiency_and_split_edges(self):
        samples = [snapshot(0, 39), snapshot(1, 86), snapshot(2, 0, reset=170), snapshot(3, 1, reset=170)]
        result = analyze(samples, [response(1), response(1.5)], START + 2 * HOUR)
        weekly = result["selected_week"]
        self.assertEqual(weekly["points"], 48)
        self.assertEqual(weekly["aligned_points"], 47)
        self.assertEqual(weekly["per_million"], 47000)
        self.assertEqual(weekly["excluded"], 1)
        self.assertEqual(len(result["events"]), 1)
        self.assertEqual([p["weekly"]["points"] for p in result["periods"]], [47, 1])
        self.assertIsNone(result["periods"][1]["weekly"]["per_100"])

    def test_double_window_and_missing_samples_do_not_reconstruct_unobserved_periods(self):
        a = snapshot(0, 30)
        b = snapshot(1, 50)
        c = snapshot(2, 70)
        for i, point in enumerate((a, b, c)):
            point["primary"] = {"window_minutes": 300, "used_percent": [80, 5, 20][i],
                                "resets_at": int((START + (1 if i == 0 else 6) * HOUR).timestamp())}
        result = analyze([a, b, c])
        self.assertEqual(result["selected_week"]["points"], 40)
        self.assertEqual(result["selected_week"]["resets"], 0)
        self.assertEqual([e["kind"] for e in result["events"]], ["scheduled"])
        self.assertEqual([s["points"] for s in result["segments"] if s["minutes"] == 300], [None, 15])
        gap = insights.analyze({"usage_metrics": {"account_snapshots": [snapshot(0, 80),
                               snapshot(250, 5, reset=300)]}, "responses": [], "diagnostics": {},
                               "summary": {"metadata_complete": False}, "rate_card_version": "synthetic"},
                               START, START + 260 * HOUR)
        self.assertEqual(gap["events"][0]["kind"], "insufficient")
        self.assertEqual(gap["selected_week"]["resets"], 0)
        self.assertIsNone(gap["selected_week"]["points"])

    def test_bounded_event_timeline_keeps_observation_time_distinct_from_import(self):
        samples = [snapshot(i / 4, 10, plan="plus" if i % 2 else "pro") for i in range(13)]
        result = analyze(samples)
        for hour in (3, 4):
            batch = io.telemetry(result, START + hour * HOUR)
            by_name = {m["name"]: m["gauge"]["dataPoints"]
                       for m in batch["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]}
            self.assertEqual(len(by_name["codex_local_quota_event_kind"]), io.EVENT_LIMIT)
            self.assertEqual(by_name["codex_local_quota_event_after"][0]["asDouble"], (START + 3 * HOUR).timestamp())
            self.assertEqual(by_name["codex_local_quota_event_batch"][0]["asDouble"], (START + hour * HOUR).timestamp())
            self.assertEqual(sum(p["asDouble"] for p in by_name["codex_local_quota_transitions"]), 12)
            self.assertEqual(by_name["codex_local_quota_weekly_resets"][0]["asDouble"], 0)
            for point in by_name["codex_local_quota_event_kind"]:
                self.assertEqual({a["key"] for a in point["attributes"]}, {"stage", "type"})
                for a in point["attributes"]:
                    self.assertRegex(a["value"]["stringValue"], r"^(e[0-7]|weekly|other)$")

    def test_early_reset_across_midnight_keeps_two_aligned_segments(self):
        observations = [snapshot(0, 39), snapshot(1, 86), snapshot(2, 0, reset=170),
                        snapshot(3, 1, reset=170)]
        rows = [response(.5), response(1.25), response(2), response(2.5)]
        result = analyze(observations, rows)
        weekly = result["periods"][0]["weekly"]
        self.assertEqual(weekly["points"], 48)
        self.assertEqual(weekly["resets"], 1)
        self.assertEqual(weekly["matched"]["total_tokens"], 2000)
        self.assertEqual(weekly["per_million"], 24000)
        self.assertEqual(weekly["per_100"], 2400)
        self.assertEqual(result["totals"]["total_tokens"], 4000)
        self.assertEqual([day["weekly"]["points"] for day in result["days"]], [47, 1])
        self.assertTrue(weekly["partial"])
        self.assertEqual(result["periods"][0]["net"], 0)
        self.assertEqual(len(result["events"]), 1)
        self.assertEqual(result["events"][0]["kind"], "early")
        self.assertEqual(result["events"][0]["cause"], "unknown")
        rendered = markdown.render(result)
        self.assertIn("提前重置", rendered)
        self.assertIn("48 pp", rendered)
        self.assertIn("僅部分覆蓋", rendered)
        self.assertNotIn("-38", rendered)

    def test_week_only_reordered_and_overlapping_snapshots(self):
        old, mid, last = snapshot(2, 60), snapshot(2.5, 65), snapshot(3, 70, "40.22")
        other = {**last, "observed_in_session_key": "NEVER_EXPORT", "source": "app_server"}
        series, duplicates = insights.timeline([last, mid, other, old])
        self.assertEqual(duplicates, 1)
        view = insights.account_view(series, START + 3 * HOUR)
        self.assertEqual(view["state"], "fresh")
        self.assertEqual(view["balance"], Decimal("40.22"))
        self.assertEqual(view["net"], Decimal("-9.78"))
        self.assertEqual(set(view["windows"]), {"secondary"})
        self.assertEqual(view["windows"]["secondary"]["remaining_percent"], 30)
        self.assertEqual(view["windows"]["secondary"]["exhaustion"], int((START + 6 * HOUR).timestamp()))
        self.assertEqual(view["days"][0]["weekly"], 70)

    def test_stale_future_missing_expired_and_conflicting_observations(self):
        row = snapshot(3, 40)
        for hour, state in [(2, "missing"), (5, "stale")]:
            view = account([row], hour)
            self.assertEqual(view["state"], state)
            self.assertIsNone(view["balance"])
            self.assertFalse(view["windows"])
        self.assertEqual(account([row, snapshot(3, 41)])["state"], "conflict")
        self.assertFalse(account([snapshot(3, 15, reset=2)])["windows"])
        empty = dict(row, credits=None, secondary=None)
        self.assertEqual(account([snapshot(2, 1), empty])["state"], "unavailable")
        self.assertIsNone(account([dict(row, credits={**row["credits"], "unlimited": True})])["balance"])
        self.assertIsNone(account([snapshot(2, 0), snapshot(3, 10, plan="pro")])["net"])

    def test_insufficient_evidence_for_exhaustion(self):
        for observations in (
            [snapshot(2, 40), snapshot(3, 50)],
            [snapshot(1, 10), snapshot(2, 20), snapshot(3, 21, plan="pro")],
            [snapshot(1, 10), snapshot(2, 20), snapshot(3, 21, reset=20)],
            [snapshot(1, 10), snapshot(2, 20), snapshot(3, 19)],
            [snapshot(1, 10), snapshot(2, 11), snapshot(3, 12)],
            [snapshot(1, 10), snapshot(2, 11), snapshot(3, 11)],
            [snapshot(2.8, 30), snapshot(2.9, 40), snapshot(3, 50)],
        ):
            with self.subTest(observations=observations):
                self.assertIsNone(account(observations)["windows"]["secondary"]["exhaustion"])

    def test_exact_coverage_and_role_totals_do_not_allocate_credits(self):
        rows = [response(0), response(1), response(1.5, "gpt-9-mini", "subagent"),
                response(2, "unmapped", "approval_reviewer"), response(4)]
        data = analyze([snapshot(0, 20), snapshot(1.5, 22, slot="primary"),
                        snapshot(2, 24), snapshot(3, 24)], rows, START + 2 * HOUR)
        before, after = data["periods"]
        self.assertEqual(before["totals"]["total_tokens"], 3000)
        self.assertEqual(before["totals"]["average"], 1000)
        self.assertEqual(before["mix"], "混用")
        self.assertEqual(after["totals"]["responses"], 1)
        self.assertEqual(after["mix"], "未確定")
        self.assertEqual([day["name"] for day in data["days"]], ["2026-10-10", "2026-10-11"])
        self.assertEqual(data["totals"]["responses"], 4)
        w = before["weekly"]
        self.assertEqual(w["matched"]["responses"], 2)
        self.assertEqual(w["per_million"], 1000)
        self.assertEqual(w["per_100"], 100)
        self.assertEqual(w["tokens_per_point"], 1000)
        self.assertIsNone(after["weekly"]["tokens_per_point"])
        self.assertTrue(all("points" not in g for g in before["groups"]))
        rendered = markdown.render(data)
        self.assertEqual(rendered, markdown.render(analyze([snapshot(0, 20), snapshot(1.5, 22, slot="primary"),
                                                          snapshot(2, 24), snapshot(3, 24)], rows, START + 2 * HOUR)))
        for label in ("摘要", "結論", "樣本範圍", "公式與限制", "混用", "approval_reviewer", "subagent"):
            self.assertIn(label, rendered)
        self.assertNotIn("NEVER_EXPORT", rendered)

    def test_limits_and_reset_not_replaced_by_zero(self):
        self.assertIsNone(analyze([])["selected_week"]["resets"])
        self.assertIsNone(analyze([snapshot(0, 10)])["selected_week"]["resets"])
        for samples, status in (
            ([], "快照不足"), ([snapshot(1, 10)], "快照不足"),
            ([snapshot(1, 10), snapshot(2, 5, reset=100)], "證據不足"),
            ([snapshot(1, 10), snapshot(2, 5, reset=170)], "跨重置"),
            ([snapshot(1, 10), snapshot(2, 5)], "窗口內回落"),
            ([snapshot(1, 10), snapshot(2, 30, plan="free")], "方案變動或未知"),
            ([snapshot(1, 10), snapshot(1, 11)], "同時快照衝突"),
            ([snapshot(1, 10), dict(snapshot(2, 20), secondary=None)], "週窗口不足或不唯一"),
        ):
            w = analyze(samples, [response(1.5)])["periods"][0]["weekly"]
            self.assertEqual(w["status"], status)
            self.assertIsNone(w["points"])
            self.assertIsNone(w["per_million"])
        p = analyze([snapshot(0, 1), snapshot(2, 1)], [response(1)])["periods"][0]
        self.assertEqual(p["weekly"]["per_million"], 0)
        self.assertIsNone(p["weekly"]["tokens_per_point"])

    def test_loopback_telemetry_has_no_identifiers(self):
        data = analyze([snapshot(3, 20)], [response(1), response(2, "unmapped", "approval_reviewer")])
        payload = io.telemetry(data, START + 3 * HOUR)
        rendered = json.dumps(payload)
        for forbidden in ("NEVER_EXPORT", "session", "plan_type", "response_id", "thread", "plus", "estimated"):
            self.assertNotIn(forbidden, rendered)
        metrics = payload["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
        for m in metrics:
            self.assertTrue(m["name"].startswith("codex_local_"))
            for p in m["gauge"]["dataPoints"]:
                keys = {a["key"] for a in p["attributes"]}
                self.assertTrue(keys <= {"type", "stage", "tier", "gen_ai.request.model", "agent_role"})
        with patch.object(io, "_request", return_value={"partialSuccess": {"rejectedDataPoints": 1}}):
            with self.assertRaisesRegex(session_usage.ReportError, "local_export_partial"):
                io.publish(data, 4318)
        with self.assertRaisesRegex(session_usage.ReportError, "invalid_loopback_port"):
            io._request(0, "/")

    def test_prometheus_v3_same_half_open_range_coverage_and_resets(self):
        period = analyze([], [response(1)])["periods"][0]
        responses = iter([850, 3, 7, 5, 1, 480, 1438, 1420])
        def query(port, path):
            self.assertEqual(port, 9090)
            params = parse_qs(urlsplit(path).query)
            self.assertEqual(float(params["time"][0]), period["end"].timestamp() - .001)
            expr = params["query"][0]
            self.assertIn("[14400s]", expr)
            self.assertTrue(io.V3 in expr or 'up{job="otel-collector-exported"}' in expr)
            return {"status": "success", "data": {"resultType": "vector", "result": [{"value": [0, str(next(responses))]}]}}
        with patch.object(io, "_request", side_effect=query):
            result = io.reconcile(period, 9090)
        self.assertEqual(result["gap"], -150)
        self.assertEqual(result["resets"], 3)
        self.assertEqual(result["expected"], 480)
        with patch.object(io, "_request", return_value={"status": "success", "data": {"resultType": "vector", "result": []}}):
            self.assertIsNone(io.reconcile(period, 9090)["gap"])

    def test_opt_in_provisioning_and_corporate_block(self):
        base = ROOT / "config/grafana"
        default = yaml.safe_load((base / "provisioning/dashboards/dashboards.yml").read_text())["providers"]
        opt_in = yaml.safe_load((base / "insights-provider.yaml").read_text())["providers"]
        self.assertEqual(opt_in[:-1], default)
        self.assertEqual(set(yaml.safe_load((ROOT / "compose.insights.yaml").read_text())["services"]), {"grafana"})
        self.assertIn('IsMatch(metric.name, "^codex[._]local[._]")',
                      (ROOT / "config/otel-collector/corporate.yaml").read_text(encoding="utf8"))
        boards = [json.loads(path.read_text(encoding="utf8")) for path in (base / "insights").glob("*.json")]
        self.assertEqual({b["title"] for b in boards}, {"Codex 訂閱額度與 Credits 監控", "模型用量效率"})
        for board in boards:
            self.assertEqual(board["timezone"], "Asia/Taipei")
            if board["uid"] == "codex-local-quota":
                timeline = next(panel for panel in board["panels"] if panel["type"] == "state-timeline")
                expr = timeline["targets"][0]["expr"]
                for field in ("quota_event_before", "quota_event_after", "quota_event_batch", "quota_event_kind"):
                    self.assertIn("codex_local_" + field, expr)
                self.assertIn("@ end()", expr)
                self.assertNotIn("sum_over_time", expr)
            self.assertEqual(len(board["panels"]), len({p["id"] for p in board["panels"]}))
            for panel in board["panels"]:
                self.assertTrue(panel["description"])
                for target in panel.get("targets", []):
                    self.assertIn("codex_local_", target["expr"])
                    self.assertNotIn("session_key", target["expr"])
                    self.assertNotIn("ai_agent_token_usage_total", target["expr"])
