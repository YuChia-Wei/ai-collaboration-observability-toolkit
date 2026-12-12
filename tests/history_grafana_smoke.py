"""Explicit synthetic smoke only. Run from the repository root with python -m tests... or file."""
import argparse
import datetime as dt
import http.client
import json
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import history_dashboards, toolkit


def generate(root):
    root.mkdir()
    start = dt.datetime(2026, 4, 1, tzinfo=dt.UTC)
    rows = [dict(type="session_meta", timestamp=start.isoformat(), payload=dict(id="generated"))]
    for i in range(13):
        cycle = start + dt.timedelta(days=7*i)
        for hour, value in enumerate((0, 30)):
            limits = dict(plan_type="plus", secondary=dict(window_minutes=10080, used_percent=value,
                                                           resets_at=int(cycle.timestamp()) + 604800))
            rows.append(dict(timestamp=(cycle + dt.timedelta(hours=hour)).isoformat(), type="event_msg",
                             payload=dict(type="token_count", rate_limits=limits)))
    (root / "history.jsonl").write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")


def request(path, payload=None):
    # The caller explicitly selects the isolated Grafana through environment variables.
    port = int(os.environ["GRAFANA_PORT"])
    if port == 3000 or not os.environ.get("GRAFANA_ADMIN_PASSWORD"):
        raise RuntimeError("Use an isolated Grafana with explicit settings")
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        headers = {**toolkit.grafana_headers(), "Content-Type": "application/json"}
        client.request("POST" if payload else "GET", path, json.dumps(payload) if payload else None, headers)
        response = client.getresponse()
        if response.status != 200:
            raise RuntimeError(f"Grafana HTTP {response.status}")
        return json.load(response)
    finally:
        client.close()


def epoch(text):
    return str(int(dt.datetime.fromisoformat(text + "+00:00").timestamp() * 1000))


def query(panel, values, start="2026-10-09T00:00:00", end="2026-10-10T06:00:00"):
    target = panel["targets"][0].copy()
    target["rawSql"] = re.sub(r"\$\{(\w+):sqlstring\}", lambda m: "'" + values[m[1]].replace("'", "''") + "'",
                              target["rawSql"])
    payload = {"queries": [dict(target, intervalMs=60000, maxDataPoints=1000)],
               "from": epoch(start), "to": epoch(end)}
    result = request("/api/ds/query", payload)["results"]["A"]
    if result.get("error"):
        raise RuntimeError("Synthetic Grafana query failed")
    return [list(item) for frame in result.get("frames", []) for item in zip(*frame["data"]["values"])]


def check():
    count = 0
    results = {}
    for uid, _ in history_dashboards.PAGES:
        page = request("/api/dashboards/uid/" + uid)["dashboard"]
        values = {v["name"]: v["current"].get("value") for v in page["templating"]["list"] if v.get("current")}
        for panel in page["panels"]:
            if panel.get("datasource", {}).get("uid") != "local-history":
                continue
            results[uid, panel["id"]] = query(panel, values)
            count += 1
            if (uid, panel["id"]) == ("codex-local-quota", 1004):
                old = query(panel, values, "2026-04-01T00:00:00", "2026-07-01T00:00:00")
                assert [row[2] for row in old] == ["scheduled"] * 12
            if (uid, panel["id"]) == ("codex-local-efficiency", 1002):
                picks = dict(values, A_from="2026-10-09T22:00:00+08:00", A_to="2026-10-09T23:10:00+08:00",
                             B_from="2026-10-10T00:00:00+08:00", B_to="2026-10-10T01:30:00+08:00",
                             A_tool="codex", B_tool="codex", A_configured="gpt-8-mini", B_configured="gpt-8-mini")
                assert [row[7] for row in query(panel, picks)] == [47, 1]
                assert all(r[7] is None for r in results[uid, panel["id"]])
    assert results["codex-local-quota", 1002][0][5:7] == [48, 2]
    assert len(results["local-delegation", 1000]) == 1
    assert sum(r[6] for r in results["ai-agent-usage", 1001]) == 4200
    assert results["local-api-costs", 1001][0][2:7] == [4, 1, 0, 0.012, 0.001]
    print(f"PASS: {count} historical panels, 12 old resets, 48 pp, independent A/B, delegation and USD")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--generate", type=Path)
    mode.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if args.check:
        check()
    else:
        generate(args.generate)
