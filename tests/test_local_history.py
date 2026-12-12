import argparse
import csv
import datetime as dt
import io
import json
import re
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import yaml

from examples.antigravity import antigravity_otel_exporter as agy
from scripts import history_dashboards as charts, history_sources as src, local_history as history
from scripts import session_usage as usage


ROOT = Path(__file__).resolve().parents[1]
FEED = ROOT / "fixtures/history/mixed.jsonl"
RESET = ROOT / "fixtures/session-resets"
NOW = dt.datetime(2026, 12, 12, tzinfo=dt.UTC)
KEY = bytes(range(32))


class MappingTests(unittest.TestCase):
    def test_callback_fields_and_three_collector_family_allowlists(self):
        examples = [f"Gemini 4 {family} ({level})" for family in ("Neon", "Hydrogen", "Carbon")
                    for level in ("Low", "Medium", "High", "Extra High")]
        examples += [f"Claude {family} 5.5 ({level})" for family in ("Opus", "Sonnet")
                     for level in ("Low", "High", "Max", "Thinking")]
        examples += ["Orchestrator", "Orchestrator (Gemini 4 Neon Medium)",
                     "claude-opus-5-5-thinking-high", "gemini-4-neon-xhigh"]
        self.assertEqual(agy.model_family(examples[0]), "gemini-4-neon-low")
        self.assertEqual(agy.model_family(examples[-2]), "claude-opus-5.5")
        self.assertEqual(agy.model_family(examples[-1]), "gemini-4-neon-xhigh")
        for mode in ("core", "corporate", "evaluation"):
            lines = (ROOT / f"config/otel-collector/{mode}.yaml").read_text().splitlines()
            allow = next(line for line in lines if "&safe_model_family " in line).split('", "')[-1]
            pattern = re.search(r'"(\^.*\$)"', allow)[1]
            for label in examples:
                hook = agy._model_from_payload({"modelName": label})
                status = agy._model_from_payload({"model": {"id": "untrusted", "display_name": label}})
                self.assertEqual(hook, status)
                self.assertNotEqual(hook, "unknown")
                self.assertRegex(hook, pattern)
            for label in ("Gemini 4 Neon identifier", "name@example.org", "orchestrator-private"):
                self.assertEqual(agy.model_family(label), "unknown")
                self.assertNotRegex(label, pattern)

    def test_stream_ignores_steps_and_text(self):
        raw = json.loads(FEED.read_text().splitlines()[0])
        result = dict(raw["result"], response="sensitive", conversation_id="private")
        lines = [dict(event="init", init=dict(model="Orchestrator")),
                 dict(event="step_update", step_update=result), dict(event="result", result=result)]
        entries = list(history.result_stream(io.StringIO("\n".join(map(json.dumps, lines)))))
        self.assertEqual(len(entries), 1)
        row = entries[0][1]
        self.assertNotIn("sensitive", str(row))
        self.assertNotIn("private", str(row))
        self.assertEqual(row["configured"], "orchestrator")
        self.assertEqual(row["actual"], "unknown")

    def test_distinct_execution_and_cache_rules(self):
        row = next(history.feed(FEED))[1]
        self.assertEqual((row["provider"], row["vendor"], row["actual"]), ("google", "anthropic", "unknown"))
        _, other = src.project(dict(source="claude_delta", call="generic", observed=row["observed"],
                                    reported_model="claude-opus-5-5", role="subagent",
                                    usage=dict(input=3, output=4, cacheRead=6, cacheCreation=2)))
        self.assertEqual((other["tool"], other["vendor"], other["tokens_in"]), ("claude_code", "anthropic", 11))
        self.assertEqual(other["funding"], "unknown")
        self.assertEqual(other["actual"], row["configured"])
        self.assertEqual(src.project(dict(source="org_cost", state="denied", observed=row["observed"]))[1]
                         ["problem"], "denied")
        for raw in (dict(source="arbitrary"), dict(source="org_cost", complete=False),
                    dict(source="agy_usage", pool="private"), dict(source="statement", category="other")):
            with self.assertRaises((ValueError, KeyError)):
                src.project(raw)


class LocalHistoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        cli = argparse.ArgumentParser()
        history.register(cli.add_subparsers())
        self.args = cli.parse_args(["local-history", "--mode", "core", "--store", str(self.folder / "store"),
                                    "--key-file", str(self.folder / "key"), "--include-account-usage"])
        self.db = history.connect(self.args.store, KEY)
        self.addCleanup(self.db.close)

    def run_pass(self, at=NOW):
        history.update(self.db, self.args, KEY, at)
        return history.project(self.db)

    def test_archive_repeat_and_signed_overlap_no_double_count(self):
        archive = self.folder / "archive"
        archive.mkdir()
        self.args.source_root = [RESET, archive]
        first = self.run_pass()
        self.assertEqual(sum(x["kind"] == "response" for x in first), 4)
        (archive / "rotated.jsonl").write_bytes((RESET / "reset.jsonl").read_bytes())
        signed = usage.collect_report(RESET, KEY, include_account_usage=True)
        path = self.folder / "report.json"
        usage.write_report(signed, path)
        self.args.report = [path]
        self.assertEqual(first, self.run_pass(NOW + dt.timedelta(hours=1)))
        self.db.close()
        self.db = history.connect(self.args.store, KEY)
        self.addCleanup(self.db.close)
        self.args.report = self.args.source_root = []
        self.assertEqual(first, self.run_pass(NOW + dt.timedelta(days=1)))
        segments = {}
        for row in first:
            if row["kind"] == "quota":
                segments.setdefault(row["segment"], []).append(row["used"])
        self.assertEqual(sum(v[-1] - v[0] for v in segments.values()), 48)
        self.assertEqual([e["problem"] for e in first if e["kind"] == "boundary"], ["early"])
        signed["usage_metrics"]["account_snapshots"][0]["secondary"]["used_percent"] = 5
        usage.write_report(signed, path)
        self.args.report = [path]
        with self.assertRaises(usage.ReportError):
            self.run_pass()
        self.assertEqual(first, history.project(self.db))

    def test_delayed_result_recovers_missing_baseline_and_protects_identity(self):
        first, second = list(history.feed(FEED))[:2]
        def add(items):
            with self.db:
                history.put(self.db, items, KEY, src.stamp(NOW.isoformat()), "", Counter())
            return history.project(self.db)
        self.assertEqual(add([second])[0]["problem"], "missing_baseline")
        rows = add([first, second])
        self.assertEqual(sum(r["tokens_in"] + r["tokens_out"] for r in rows), 200)
        self.assertEqual(rows[1]["latency"], 1000)
        self.assertEqual(rows[1]["cached"], 40)
        self.assertEqual(rows[1]["caller"], "unknown")
        self.assertNotIn("example", history.serialize(rows))
        self.assertEqual(src.agy_delta(first[1], dict(second[1], tokens_in=1))["problem"], "counter_gap")
        with self.assertRaisesRegex(usage.ReportError, "history_conflict"):
            add([(first[0], dict(first[1], tokens_in=100))])
        self.assertEqual(rows, history.project(self.db))

    def test_feed_roles_money_and_no_private_projection(self):
        self.args.feed = [FEED]
        self.args.source_root = [RESET]
        self.args.summary = self.folder / "anonymous.md"
        self.args.a_from, self.args.a_to = "2026-10-09", "2026-10-10"
        self.args.b_from, self.args.b_to = "2026-10-10", "2026-10-11"
        rows = self.run_pass()
        self.assertEqual(len([r for r in rows if r["kind"] == "response"]), 6)
        self.assertNotIn("claude_code", {r["tool"] for r in rows})
        self.assertEqual({r["category"] for r in rows if r["kind"] == "finance"},
                         {"token", "non_token", "cash", "grant", "grant_balance", "applied"})
        self.assertFalse(any("tokens_in" in r for r in rows if r["tool"] == "junie"))
        csv = (self.args.store / "read/history.csv").read_text(encoding="utf-8")
        summary = self.args.summary.read_text(encoding="utf-8")
        self.assertIn("結論", summary)
        for token in ("session_key", "observation_key", "plan_type", "synthetic-", "response_key",
                      str(self.folder), "example", "signature"):
            self.assertNotIn(token, csv + summary)
        for token in ("grant_balance", "USD", "餘額", "credits", "remaining"):
            self.assertNotIn(token, summary)
        self.assertEqual(self.run_pass(), rows)
        with self.assertRaises(usage.ReportError):
            history.connect(self.args.store, bytes(32))

    def test_changed_during_read_or_partial_feed_rolls_back(self):
        path = self.folder / "observations.jsonl"
        self.args.feed = [path]
        path.write_bytes(FEED.read_bytes() + b'{"source":')
        with self.assertRaises(ValueError):
            self.run_pass()
        path.write_bytes(FEED.read_bytes())
        with patch.object(history, "revision", side_effect=["before", "after"]):
            with self.assertRaises(usage.ReportError):
                self.run_pass()
        self.assertFalse(history.project(self.db))
        self.assertTrue(self.run_pass())

    def test_idle_heartbeat_only_replaces_the_small_scan_and_replay_keeps_history(self):
        self.args.source_root = [RESET]
        self.args.watch_seconds = 2
        rows = self.run_pass()
        events = self.args.store / "read/history.csv"
        scan = self.args.store / "read/scan.csv"
        original = events.read_bytes()
        first = scan.read_bytes()
        self.assertNotIn(b'"scan"', original)
        with (patch.object(history, "project", side_effect=AssertionError("idle projection")),
              patch.object(usage, "write_text", wraps=usage.write_text) as writes):
            history.update(self.db, self.args, KEY, NOW + dt.timedelta(seconds=2), skip_idle=True)
            writes.assert_not_called()
            history.update(self.db, self.args, KEY, NOW + dt.timedelta(seconds=60),
                           skip_idle=True, heartbeat=True)
            self.assertEqual([call.args[1] for call in writes.call_args_list], [scan])
        self.assertNotEqual(first, scan.read_bytes())
        with scan.open(encoding="utf-8") as f:
            status, = [json.loads(line[0]) for line in csv.reader(f)]
        self.assertEqual(status["kind"], "scan")
        self.assertEqual(status["imported"], "2026-12-12T00:01:00.000000Z")
        self.assertLess(scan.stat().st_size, events.stat().st_size)
        archive = self.folder / "archive"
        archive.mkdir()
        (archive / "copy.jsonl").write_bytes((RESET / "reset.jsonl").read_bytes())
        self.args.source_root.append(archive)
        with patch.object(usage, "write_text", wraps=usage.write_text) as writes:
            self.assertEqual(rows, self.run_pass(NOW + dt.timedelta(minutes=2)))
            self.assertEqual([call.args[1] for call in writes.call_args_list], [scan])
        self.assertEqual(original, events.read_bytes())
        events.unlink()
        history.update(self.db, self.args, KEY, NOW + dt.timedelta(minutes=3), skip_idle=True)
        self.assertEqual(original, events.read_bytes())
        self.args.retain_days = 1
        history.update(self.db, self.args, KEY, NOW + dt.timedelta(minutes=4), skip_idle=True)
        self.assertEqual(events.read_bytes(), b"")
        self.assertTrue(scan.is_file())

    def test_failed_projection_does_not_advance_scan(self):
        self.run_pass()
        scan = self.args.store / "read/scan.csv"
        before = scan.read_bytes()
        self.args.source_root = [RESET]
        with (patch.object(history, "_write_if_changed", side_effect=OSError()),
              self.assertRaises(OSError)):
            self.run_pass(NOW + dt.timedelta(hours=1))
        self.assertEqual(before, scan.read_bytes())
        self.assertFalse(history.project(self.db))
        self.assertTrue(self.run_pass(NOW + dt.timedelta(hours=2)))

    def test_retention_and_overlap(self):
        path = self.folder / "buckets"
        self.args.feed = [path]
        original = json.loads(FEED.read_text().splitlines()[6])
        path.write_text(json.dumps(original))
        self.assertTrue(self.run_pass(NOW + dt.timedelta(days=100)))
        path.write_text(json.dumps(dict(original, start_time="2026-10-09T02:00:00Z")))
        with self.assertRaises(usage.ReportError):
            self.run_pass()
        self.args.retain_days = 1
        self.assertFalse(self.run_pass())

    def test_filtered_summary_and_time_boundaries(self):
        self.args.source_root = [RESET]
        rows = self.run_pass()
        a = history.bounds("2026-10-09T22:30", "2026-10-09T23:15")
        b = history.bounds("2026-10-09T23:15", "2026-10-10T02:00")
        text = history.share(rows, a, b, (["effort=high"], ["configured=gpt-9-mini"]))
        self.assertIn("A 樣本涵蓋 codex/gpt-8-mini", text)
        self.assertIn("B 樣本涵蓋 codex/gpt-9-mini", text)
        self.assertIn("排除 1 筆", text)
        with self.assertRaises(usage.ReportError):
            history.share(rows, a, b, (["secret=unknown"], []))

    def test_reconciliation_is_per_range_and_preserves_scan_time(self):
        self.args.source_root = [RESET]
        self.args.prometheus_port = 12345
        with patch("scripts.session_insights_io.reconcile", return_value={"resets": 2, "gap": None}):
            self.args.a_from, self.args.a_to = "2026-10-09", "2026-10-10"
            self.run_pass()
            self.args.a_from, self.args.a_to = "2026-10-10", "2026-10-11"
            result = self.run_pass()
        checks = [r for r in result if r["kind"] == "check"]
        self.assertEqual([r["local_tokens"] for r in checks], [3000, 1000])
        self.assertEqual(len({r["imported"] for r in checks}), 1)
        self.assertEqual(len({r["observed"] for r in checks}), 2)

    def test_omitted_account_flag_does_not_import_snapshots(self):
        self.args.include_account_usage = False
        self.args.source_root = [RESET]
        self.assertEqual({r["kind"] for r in self.run_pass()}, {"response"})
        self.args.include_account_usage = True
        self.assertIn("quota", {r["kind"] for r in self.run_pass()})
        self.assertEqual(sum(r["kind"] == "response" for r in self.run_pass()), 4)

    def test_watch_retries_then_stops_without_installing_a_schedule(self):
        self.args.key_file.write_text(KEY.hex())
        self.args.watch_seconds = 900
        with (patch.object(history, "update", side_effect=[OSError(), None]) as update,
              patch.object(history.time, "sleep", side_effect=[None, KeyboardInterrupt]) as sleep,
              patch("sys.stdout", new_callable=io.StringIO) as stdout,
              patch("sys.stderr", new_callable=io.StringIO) as stderr):
            history.command(self.args)
        self.assertEqual(update.call_count, 2)
        sleep.assert_called_with(900)
        self.assertIn("history_updated", stdout.getvalue())
        self.assertIn("history_update_failed_retrying", stderr.getvalue())
        self.assertIn("history_stopped", stderr.getvalue())

    def test_opt_in_no_host_ports_and_six_time_aware_views(self):
        overlay = yaml.safe_load((ROOT / "compose.history.yaml").read_text())
        self.assertTrue(overlay["networks"]["history"]["internal"])
        postgres = overlay["services"]["history"]
        self.assertNotIn("ports", postgres)
        self.assertNotIn("latest", postgres["image"])
        self.assertTrue(all(v.endswith(":ro") for v in postgres["volumes"]))
        self.assertNotIn("private.sqlite", str(overlay))
        data = charts.dashboards([])
        self.assertEqual(len(data), 12)
        for uid, _ in charts.PAGES:
            page = data[uid]
            self.assertEqual(page["timezone"], "Asia/Taipei")
            sql = " ".join(t.get("rawSql", "") for p in page["panels"] for t in p.get("targets", []))
            self.assertIn(charts.WINDOW, sql)
            self.assertNotIn("LIMIT 8", sql)
            self.assertNotIn(":raw", sql)
        self.assertIn("A_configured:sqlstring", str(data["codex-local-efficiency"]))
        self.assertIn("B_from:sqlstring", str(data["codex-local-efficiency"]))
        panel = next(p for p in data["local-coverage"]["panels"] if p["id"] == 1190)
        expr = panel["targets"][0]["expr"]
        self.assertIn("count_over_time(antigravity_session_tokens", expr)
        self.assertIn('model_family=~"unknown|unmapped|"', expr)
