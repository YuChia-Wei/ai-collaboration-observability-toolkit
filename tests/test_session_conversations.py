"""All owners, tokens, and the optional SQLite snapshot here are synthetic."""
import argparse
import copy
import datetime as dt
import json
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import local_history as history
from scripts import session_conversations as conversations
from scripts import session_insights as insights
from scripts import session_insights_report as markdown
from scripts import session_usage as usage
from scripts import session_usage_exchange as exchange

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures/session-conversations"
KEY = bytes(range(32))
NOW = dt.datetime(2026, 11, 2, tzinfo=dt.UTC)
START = insights.local_time("2026-11-01")
END = insights.local_time("2026-11-02")


class ConversationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.live = self.folder / "live"
        self.archive = self.folder / "archive"
        self.live.mkdir()
        self.archive.mkdir()

    def snapshot(self):
        path = self.folder / "snapshot.sqlite"
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE threads(id TEXT PRIMARY KEY, attached_thread_parent_id TEXT, title TEXT)")
            db.executemany("INSERT INTO threads VALUES (?,?, 'NEVER_EXPORT')", [
                ("sample-left", "sample-root"), ("sample-right", "sample-root"),
                ("sample-root", None), ("sample-missing", "sample-root")])
        db.close()
        return path

    def export(self, report, name):
        path = self.folder / name
        usage.write_report(report, path)
        return path

    def test_siblings_and_descendant_preserve_roles_totals_and_anonymous_breakdown(self):
        snapshot = self.snapshot()
        before = snapshot.read_bytes()
        shutil.copyfile(FIXTURE / "left.jsonl", self.archive / "replay.jsonl")
        report = usage.collect_report(FIXTURE, KEY, additional_roots=[self.archive], threads_db=snapshot)
        self.assertEqual(before, snapshot.read_bytes())
        self.assertEqual(report["summary"]["session_count"], 5)
        self.assertEqual(report["diagnostics"]["duplicate_response_records"], 2)
        self.assertCountEqual([conversations.read(s) for s in report["sessions"]],
                              [("regular", "header"), ("attached", "both"), ("attached", "both"),
                               ("attached", "threads"), ("attached_descendant", "parent")])
        self.assertNotIn("sample-", json.dumps(report))
        self.assertNotIn("NEVER_EXPORT", json.dumps(report))
        base = usage.collect_report(FIXTURE, KEY)
        self.assertEqual(report["responses"], base["responses"])
        self.assertEqual(report["summary"], base["summary"])
        result = insights.analyze(base, START, END, insights.local_time("2026-11-01T11:00"))
        self.assertEqual(result["totals"]["total_tokens"], 600)
        rows = {g["conversation_kind"]: g for g in result["conversations"]}
        self.assertEqual({k: (g["responses"], g["threads"], g["total_tokens"]) for k, g in rows.items()},
                         {"attached": (3, 2, 300), "attached_descendant": (1, 1, 100),
                          "regular": (1, 1, 100), "unknown": (1, 1, 100)})
        self.assertEqual(rows["attached"]["cache_percent"], 50)
        self.assertEqual(rows["attached_descendant"]["cache_percent"], 45)
        self.assertEqual(result["periods"][0]["totals"]["responses"], 3)
        text = markdown.render(result, conversation_kind="attached_descendant")
        self.assertIn("attached_descendant | parent | gpt-8-mini | high | standard | subagent", text)
        self.assertNotIn("attached | header |", text)
        legacy = {k: v for k, v in result.items() if k not in ("conversations", "conversation_groups",
                                                                "threads_without_responses")}
        self.assertIn("600 tokens", markdown.render(legacy))
        for item in report["sessions"]:
            self.assertNotIn(item["session_key"], text)
        selected = usage.collect_report(FIXTURE, KEY, session_id="sample-child")
        self.assertEqual(selected["sessions"][0]["conversation_kind"], "attached_descendant")

    def test_missing_invalid_negative_conflict_and_empty_observations(self):
        for index, value in enumerate((None, "true", 1, False, True)):
            rows = (FIXTURE / "left.jsonl").read_text().splitlines()
            rows[0] = json.dumps(dict(type="session_meta", payload=dict(id="sample-left", attached_thread=value)))
            path = self.live / "rollout.jsonl"
            path.write_text("\n".join(rows))
            report = usage.collect_report(self.live, KEY)
            self.assertEqual(conversations.read(report["sessions"][0]),
                             ("unknown", "invalid") if index < 3 else
                             ("regular" if index == 3 else "attached", "header"))
            if value is False:
                conflict = usage.collect_report(self.live, KEY, threads_db=self.snapshot())
                self.assertEqual(conversations.read(conflict["sessions"][0]), conversations.CONFLICT)
        (self.archive / "contradiction.jsonl").write_text(rows[0].replace("true", "false"))
        conflict = usage.collect_report(self.live, KEY, additional_roots=[self.archive])
        self.assertEqual(conversations.read(conflict["sessions"][0]), conversations.CONFLICT)
        path.write_text(rows[0])
        data = insights.analyze(usage.collect_report(self.live, KEY), START, END)
        self.assertEqual(data["threads_without_responses"], 1)
        self.assertFalse(data["conversations"])
        self.assertIn("用量未知", markdown.render(data))
        with self.assertRaisesRegex(usage.ReportError, "invalid_threads_snapshot"):
            usage.collect_report(self.live, KEY, threads_db=path)

    def test_owner_header_and_reviewer_are_independent_of_replayed_parent(self):
        left = (FIXTURE / "left.jsonl").read_text().splitlines()
        root = (FIXTURE / "root.jsonl").read_text().splitlines()
        path = self.live / "nested.jsonl"
        path.write_text("\n".join([left[0], *root, left[1].replace("gpt-8-mini", "codex-auto-review"), left[2]]))
        report = usage.collect_report(self.live, KEY)
        self.assertEqual(report["diagnostics"]["inherited_usage_records_ignored"], 1)
        self.assertEqual(report["summary"]["tokens"]["total_tokens"], 100)
        self.assertEqual(report["sessions"][0]["conversation_kind"], "attached")
        self.assertEqual(report["responses"][0]["agent_role"], "approval_reviewer")
        self.assertEqual(insights.analyze(report, START, END)["conversation_groups"][0]["agent_role"],
                         "approval_reviewer")
        # A prepended header alone must not steal the sole response owner's usage.
        path.write_text("\n".join([left[0], *root]))
        report = usage.collect_report(self.live, KEY)
        self.assertEqual(report["sessions"][0]["conversation_kind"], "regular")
        self.assertEqual(report["summary"]["tokens"]["total_tokens"], 100)

    def test_legacy_versions_missing_pair_and_snapshot_sidecar(self):
        card = usage.load_rate_card(usage.ARCHIVED_RATE_CARD)
        for include, version in [(False, "v1"), (True, "v2")]:
            old = usage.collect_report(FIXTURE, KEY, rate_card=card, include_account_usage=include)
            for session in old["sessions"]:
                del session["conversation_kind"], session["conversation_evidence"]
            path = self.export(usage._sign(old, KEY), version + ".json")
            merged = exchange.merge_reports([path], KEY, rate_card=card, local_only=True)
            self.assertEqual(merged["schema_version"], "session-usage/" + version)
            self.assertEqual(merged["responses"], old["responses"])
            self.assertEqual(merged["summary"], old["summary"])
        snapshot = self.snapshot()
        Path(str(snapshot) + "-wal").write_bytes(b"pending")
        with self.assertRaisesRegex(usage.ReportError, "invalid_threads_snapshot"):
            usage.collect_report(FIXTURE, KEY, threads_db=snapshot)

    def test_old_and_new_authenticated_overlap_and_parent_recovery(self):
        report = usage.collect_report(FIXTURE, KEY)
        legacy = copy.deepcopy(report)
        for item in legacy["sessions"]:
            del item["conversation_kind"], item["conversation_evidence"]
        old = self.export(usage._sign(legacy, KEY), "old.json")
        new = self.export(report, "new.json")
        verified = exchange.merge_reports([old], KEY, local_only=True)
        self.assertTrue(all(s["conversation_kind"] == "unknown" for s in verified["sessions"]))
        for paths in ([old, new, new], [new, old]):
            merged = exchange.merge_reports(paths, KEY)
            self.assertEqual(merged["sessions"], report["sessions"])
            self.assertEqual(merged["responses"], report["responses"])
        report["sessions"][0].update(conversation_kind="unknown", conversation_evidence="conflict")
        self.assertRaisesRegex(usage.ReportError, "invalid_report_signature", exchange.merge_reports,
                               [self.export(report, "tampered.json")], KEY)
        report["sessions"][0]["conversation_evidence"] = "unsafe"
        self.assertRaisesRegex(usage.ReportError, "invalid_report_schema", exchange.merge_reports,
                               [self.export(usage._sign(report, KEY), "bad.json")], KEY)
        paths = []
        for name in ("child", "left"):
            partial = usage.collect_report(FIXTURE, KEY, changed_files=[FIXTURE / (name+".jsonl")])
            paths.append(self.export(partial, name+".json"))
        self.assertIn("attached_descendant", {s["conversation_kind"]
                                              for s in exchange.merge_reports(paths, KEY)["sessions"]})

    def test_signed_child_evidence_survives_legacy_parent_but_not_a_contradiction(self):
        child = usage.collect_report(FIXTURE, KEY, session_id="sample-child")
        selected = self.export(child, "selected.json")
        legacy = usage.collect_report(FIXTURE, KEY)
        for row in legacy["sessions"]:
            del row["conversation_kind"], row["conversation_evidence"]
        old = self.export(usage._sign(legacy, KEY), "legacy.json")
        negative = (FIXTURE / "left.jsonl").read_text().replace("true", "false")
        (self.live / "parent.jsonl").write_text(negative)
        contrary = self.export(usage.collect_report(self.live, KEY), "contrary.json")
        for paths in ([old, selected], [selected, old]):
            for extra, expected in (([], ("attached_descendant", "parent")),
                                    ([contrary], ("unknown", "conflict"))):
                with self.subTest(legacy_first=paths[0] == old, conflict=bool(extra)):
                    merged = exchange.merge_reports([*paths, *extra], KEY)
                    self.assertEqual(merged["responses"], legacy["responses"])
                    agent = next(s for s in merged["sessions"] if s["agent_role"] == "subagent")
                    self.assertEqual(conversations.read(agent), expected)

    def test_nested_cyclic_and_orphan_edges(self):
        rows = {i: dict(agent_role="subagent", parent_session_key=i-1) for i in range(1, 5)}
        self.assertEqual(conversations.resolve(rows)[4], ("unknown", "parent_missing"))
        rows[0] = dict(agent_role="primary", parent_session_key=None, **conversations.fields(conversations.DIRECT))
        self.assertEqual(conversations.resolve(rows)[4], ("attached_descendant", "parent"))
        rows[1]["parent_session_key"] = 4
        self.assertEqual(conversations.resolve(rows)[3], conversations.CONFLICT)

    def history_args(self):
        cli = argparse.ArgumentParser()
        history.register(cli.add_subparsers())
        return cli.parse_args(["local-history", "--mode", "core", "--store", str(self.folder / "store"),
                               "--key-file", str(self.folder / "key"), "--source-root", str(self.live),
                               "--source-root", str(self.archive), "--watch-seconds", "1"])

    def test_short_lived_replay_late_parent_reopen_retention_and_no_identifiers(self):
        args = self.history_args()
        db = history.connect(args.store, KEY)
        self.addCleanup(db.close)
        child = self.live / "ephemeral.jsonl"
        shutil.copyfile(FIXTURE / "child.jsonl", child)
        history.update(db, args, KEY, NOW)
        self.assertEqual(history.project(db)[0]["conversation_evidence"], "parent_missing")
        child.unlink()
        shutil.copyfile(FIXTURE / "left.jsonl", child)
        history.update(db, args, KEY, NOW)
        child.rename(self.archive / "later.jsonl")
        history.update(db, args, KEY, NOW)
        (self.archive / "later.jsonl").unlink()
        rows = history.project(db)
        self.assertEqual([r["conversation_kind"] for r in rows], ["attached", "attached", "attached_descendant"])
        self.assertEqual(sum(r["first_retained"] for r in rows), 2)
        db.close()
        db = history.connect(args.store, KEY)
        self.addCleanup(db.close)
        history.update(db, args, KEY, NOW + dt.timedelta(minutes=5))
        self.assertEqual(rows, history.project(db))
        summary = history.share(rows, (START, END), (START, END),
                                (["conversation_kind=attached"], ["conversation_kind=attached_descendant"]))
        self.assertIn("| 2 | 160 | 120 | 40 | 10 | 200 |", summary)
        self.assertIn("| 1 | 80 | 36 | 20 | 5 | 100 |", summary)
        csv = (args.store / "read/history.csv").read_text(encoding="utf8")
        for marker in ["sample-", "ephemeral", "session_key", "_owner", usage._pseudonym(KEY, "session", "sample-left")]:
            self.assertNotIn(marker, csv + summary)
        self.assertNotIn("sample-", "\n".join(db.iterdump()))
        history.update(db, args, KEY, NOW + dt.timedelta(days=402))
        self.assertFalse(history.project(db))
        self.assertFalse(db.execute("SELECT * FROM lineage").fetchall())

    def test_watch_does_not_lose_stable_siblings_during_rotation(self):
        args = self.history_args()
        for name in ("left", "right"):
            shutil.copyfile(FIXTURE / (name + ".jsonl"), self.live / (name + ".jsonl"))
        db = history.connect(args.store, KEY)
        self.addCleanup(db.close)
        collect = usage.collect_report

        def rotate(*a, **kw):
            result = collect(*a, **kw)
            if kw["changed_files"][0].name == "left.jsonl":
                kw["changed_files"][0].unlink()
            return result

        with patch.object(usage, "collect_report", side_effect=rotate):
            history.update(db, args, KEY, NOW)
        self.assertEqual(len(history.project(db)), 1)
        self.assertIn("unstable", (args.store / "read/history.csv").read_text())
        with patch.object(usage, "collect_report", side_effect=AssertionError("unchanged replay")):
            self.assertFalse(history.update(db, args, KEY, NOW, skip_idle=True))

    def test_prior_ledger_without_owner_enriches_only_on_authenticated_replay(self):
        args = self.history_args()
        args.watch_seconds = None
        db = history.connect(args.store, KEY)
        self.addCleanup(db.close)
        shutil.copyfile(FIXTURE / "left.jsonl", self.live / "first.jsonl")
        history.update(db, args, KEY, NOW)
        original = history.project(db)
        with db:
            db.execute("DELETE FROM lineage")
            db.execute("UPDATE observations SET chain=NULL")
            db.execute("UPDATE metadata SET value='[400,false]' WHERE name='options'")
        self.assertEqual({r["conversation_kind"] for r in history.project(db)}, {"unknown"})
        history.update(db, args, KEY, NOW + dt.timedelta(hours=1))
        self.assertEqual(history.project(db), original)
        args.threads_db = self.snapshot()
        history.update(db, args, KEY, NOW + dt.timedelta(hours=2))
        enriched = history.project(db)
        self.assertEqual([r["conversation_evidence"] for r in enriched], ["both", "both"])
        self.assertEqual([r["imported"] for r in enriched], [r["imported"] for r in original])

    def test_watch_retries_parse_error_only_for_a_changed_rollout(self):
        args = self.history_args()
        db = history.connect(args.store, KEY)
        self.addCleanup(db.close)
        shutil.copyfile(FIXTURE / "right.jsonl", self.live / "stable.jsonl")
        transient = self.live / "moving.jsonl"
        transient.write_bytes(b'\xe4')
        collect = usage.collect_report

        def finish_write(*a, **kw):
            try:
                return collect(*a, **kw)
            except usage.ReportError:
                transient.write_bytes((FIXTURE / "left.jsonl").read_bytes())
                raise

        with patch.object(usage, "collect_report", side_effect=finish_write):
            history.update(db, args, KEY, NOW)
        self.assertEqual(len(history.project(db)), 1)
        history.update(db, args, KEY, NOW)
        self.assertEqual(len(history.project(db)), 3)
        transient.write_bytes(b'\xe4')
        with self.assertRaisesRegex(usage.ReportError, "source_read_failed"):
            history.update(db, args, KEY, NOW)
        self.assertEqual(len(history.project(db)), 3)
