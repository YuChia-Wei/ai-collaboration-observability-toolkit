"""Deterministic, aggregate-only Markdown for review before sharing."""
from __future__ import annotations

import datetime as dt

from scripts.session_insights import TAIPEI
from scripts.session_insights_io import V3
from scripts.session_quota import LABELS

NAMES = {"whole": "全期", "before": "切換前", "after": "切換後"}


def _fmt(value):
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:,.6f}".rstrip("0").rstrip(".") if abs(value) >= .000001 or value == 0 else f"{value:.4g}"
    if isinstance(value, int):
        return f"{value:,}"
    return str(value)


def _time(at):
    return at.isoformat(sep=" ").split("+")[0] if at else "—"


def _table(lines, headings, rows):
    lines.extend(("", "| " + " | ".join(headings) + " |", "|" + "---|" * len(headings)))
    lines.extend("| " + " | ".join(map(_fmt, row)) + " |" for row in rows)
    lines.append("")


def _tokens(t):
    if not t["responses"]:
        return [0] + [None] * 7
    return [t[k] for k in ("responses", "input_tokens", "cached_input_tokens", "cache_write_input_tokens",
                           "output_tokens", "reasoning_output_tokens", "total_tokens", "average")]


def _scheduled(seconds):
    if seconds is None:
        return None
    try:
        return _time(dt.datetime.fromtimestamp(seconds, TAIPEI))
    except (ValueError, OSError, OverflowError):
        return "超出範圍"


def _quota_history(lines, data):
    weekly = data["selected_week"]
    lines.extend(["## 訂閱窗口與重置紀錄", "",
                  f"選取期間共推定 {_fmt(weekly['resets'])} 次週窗口重置，觀測消耗 {_fmt(weekly['points'])} pp，"
                  f"週窗口中斷 {weekly['gaps']} 處。末筆可用贈送重置次數為 {_fmt(data['available_resets'])}。",
                  "可用次數不代表兌換。事件只能定位在前後觀測之間，缺口消耗未知。"
                  "同時異動的窗口分列，無法由預定時刻或餘額變化判定原因。"])
    if data["events"]:
        evidence = []
        for i, event in enumerate(data["events"], 1):
            for edge, label in (("before", "前"), ("after", "後")):
                point = event[edge]
                window = point["window"] or {}
                evidence.append([i, LABELS[event["kind"]], event["confidence"], label, _time(point["at"]),
                                 window.get("window_minutes"), window.get("used_percent"),
                                 _scheduled(window.get("resets_at")), point["available"], "、".join(point["sources"]),
                                 event["reason"], "有缺口", "未知"])
        _table(lines, ["序", "類別", "判定", "觀測", "時間", "分鐘", "已用 %", "預定重置", "可用次數",
                       "來源", "依據", "覆蓋", "原因"], evidence)
    else:
        lines.extend(["", "未見可列出的窗口異動。缺少連續觀測時仍可能漏掉事件。", ""])
    lines.extend(["### 分段觀測", "",
                  "選取期間保留跨日消耗。日內列不分攤跨午夜的差額，不能再與期間列相加。"
                  "窗口長度或方案不同時分列解讀。"])
    spans = [("選取期間", data["segments"])] + [(p["name"], p["segments"]) for p in data["days"]]
    _table(lines, ["範圍", "分鐘", "首觀測", "末觀測", "首值 %", "末值 %", "快照", "觀測 pp", "品質"],
           ([name, s["minutes"], _time(s["start"]), _time(s["end"]), s["first"], s["last"],
             s["samples"], s["points"], "單筆" if s["samples"] == 1 else
             "含回修" if s["corrected"] else "同窗口"] for name, segments in spans for s in segments))


def _conversations(lines, data, headings, focus):
    lines.extend(["## 側邊對話候選與衍生用量", "",
                  "attached 為直接附屬候選，attached_descendant 為其衍生子代理，regular 有非附屬證據，"
                  "unknown 無法判定。此訊號尚未證實涵蓋所有桌面側聊。",
                  f"全檔有 {data['threads_without_responses']} 個執行緒沒有可計回應。"
                  "短命或未落盤的對話可能漏收，缺樣不能當成零。快取率為快取讀取除以輸入。"])
    _table(lines, ["全期分類", "執行緒", "快取率 %", *headings],
           ([g["conversation_kind"], g["threads"], g["cache_percent"], *_tokens(g)]
            for g in data["conversations"]))
    lines.append(("明細僅列出 " + focus if focus else "明細列出全部分類")
                 + "。全期與帳戶觀測保持原範圍。跨設定或跨時段的執行緒數不可相加。")
    rows = [[NAMES.get(p["name"], p["name"]), g["conversation_kind"], g["conversation_evidence"],
             g["configured_model_id"], g["reasoning_effort"], g["configured_service_tier"],
             g["agent_role"], g["threads"], g["cache_percent"], *_tokens(g)]
            for p in data["periods"] for g in p["conversation_groups"]
            if not focus or g["conversation_kind"] == focus]
    if rows:
        _table(lines, ["時段", "分類", "證據", "設定模型", "推理強度", "速度", "角色", "執行緒",
                       "快取率 %", *headings], rows)
    else:
        lines.extend(["", "此範圍沒有可用觀測，用量未知。", ""])


def render(data, *, conversation_kind=None):
    periods = data["periods"]
    total = data["totals"]
    source = ("本機指定目錄的全執行緒資料，於記憶體內簽署及核對" if data.get("in_memory")
              else "單份已驗簽的本機全執行緒匯出")

    def names(p):
        return NAMES.get(p["name"], p["name"])

    lines = ["# Codex 模型用量效率", "", "## 摘要", "",
             f"台北時間（UTC+8）{_time(periods[0]['start'])} 至 {_time(periods[-1]['end'])}，含起點、不含終點。",
             f"共 {_fmt(total['responses'])} 筆去重回應，"
             f"{_fmt(total['total_tokens']) if total['responses'] else '無可用'} tokens，平均 {_fmt(total['average'])} tokens／筆。",
             f"全檔中繼資料覆蓋{'完整' if data['complete'] else '不完整'}。來源為{source}，費率卡 {data['card']}。",
             "", "## 結論", ""]
    for p in periods:
        w = p["weekly"]
        lines.append(f"- {names(p)}為{p['mix']}，每筆平均 {_fmt(p['totals']['average'])} tokens。"
                     + (f"各可比區段觀測到週用量增加 {_fmt(w['points'])} 個百分點，對齊樣本為{w['status']}。"
                        + ("僅部分覆蓋。" if w["partial"] else "")
                        if w["points"] is not None else f"{w['status']}，無法計算週額度效率。"))
    if len(periods) == 2 and all(p["totals"]["average"] is not None for p in periods):
        change = periods[1]["totals"]["average"] - periods[0]["totals"]["average"]
        lines.append(f"- 每筆平均 tokens 的變化（切換後減切換前）為 {_fmt(change)}。工作內容、快取與角色組合可能同時改變。")
        before, after = (p["weekly"] for p in periods)
        if before["per_million"] is not None and after["per_million"] is not None:
            lines.append(f"- 帳戶每百萬 tokens 的週額度變化由 {_fmt(before['per_million'])} 到 "
                         f"{_fmt(after['per_million'])} pp，每百筆由 {_fmt(before['per_100'])} 到 "
                         f"{_fmt(after['per_100'])} pp。兩段的對齊回應數分別為 "
                         f"{before['matched']['responses']} 與 {after['matched']['responses']}。")
    lines.extend(["", "這些數字只描述期間共變，無法推論單一模型或對話的扣額、節省比例或任務品質。",
                  "", "## 樣本範圍與每日用量", ""])
    _table(lines, ["時段", "起", "迄（不含）", "首筆", "末筆", "設定組成"],
           ([names(p), _time(p["start"]), _time(p["end"]), _time(p["first"]), _time(p["last"]), p["mix"]]
            for p in periods))
    headings = ["回應", "輸入", "快取讀取", "快取寫入", "輸出", "推理", "總 tokens", "平均／筆"]
    all_periods = periods + data["days"]
    _table(lines, ["時段", *headings], ([names(p), *_tokens(p["totals"])] for p in all_periods))
    lines.extend(["## 依設定與角色分組", "",
                  "primary 為主代理，subagent 為子代理，approval_reviewer 為審核角色。unknown 或 unmapped 代表缺乏證據。"])
    _table(lines, ["時段", "設定模型", "推理強度", "速度", "角色", *headings],
           ([names(p), g["configured_model_id"], g["reasoning_effort"], g["configured_service_tier"],
             g["agent_role"], *_tokens(g)] for p in all_periods for g in p["groups"]))
    if "conversations" in data:
        _conversations(lines, data, headings, conversation_kind)
    _quota_history(lines, data)
    lines.extend(["## 帳戶期間觀察", "",
                  "週額度使用百分點（pp），額外 Credits 淨變化為同方案快照末值減首值。"
                  "正值可包含加值。兩欄均與估算 Credits、API USD 分開。"])
    _table(lines, ["時段", "快照", "重置", "中斷", "排除回應", "對齊回應", "對齊 tokens", "觀測 pp", "對齊 Δpp",
                   "pp／百萬 tokens", "pp／百筆", "tokens／pp", "樣本或限制", "Credits 淨變化"],
           ([names(p), w["samples"], w["resets"], w["gaps"], w["excluded"], (w["matched"] or {}).get("responses"),
             (w["matched"] or {}).get("total_tokens"), w["points"], w["aligned_points"], w["per_million"], w["per_100"],
             w["tokens_per_point"], w["status"] + ("（部分）" if w["partial"] else ""), p["net"]]
            for p in all_periods for w in [p["weekly"]]))
    if "prometheus" in periods[0]:
        lines.extend(["## Prometheus v3 同期對帳", "", f"來源為本機 Prometheus 的 `{V3}`。",
                      "同一時段在結束前 1 ms 求值。差額為逐序列 increase 加總減去逐筆總量。"])
        _table(lines, ["時段", "逐筆 tokens", "v3 increase", "差額", "resets", "可算序列", "觀測序列",
                       "最少樣本", "最多樣本", "每序列理論樣本（30s）", "成功抓取", "抓取樣本"],
               ([names(p), p["totals"]["total_tokens"] if p["totals"]["responses"] else None,
                 *[p["prometheus"][key] for key in ("increase", "gap", "resets", "usable", "series", "min_samples",
                                                   "max_samples", "expected", "success", "scrapes")]] for p in periods))
        lines.extend(["resets 計算每條序列的下降次數，無法換算遺失 tokens。increase 已調整可見下降並外推邊界。"
                      "首次取樣前的用量、短命序列、留存、缺抓、30 秒規則、來源範圍與逐筆缺漏都可能造成差距。"
                      "兩來源不可相加。", ""])
    lines.extend(["## 公式與限制", "",
                  "- tokens = 輸入 + 輸出。快取已含於輸入，推理已含於輸出。平均為總 tokens 除以回應筆數，回應可包含工具步驟。",
                  "- 週窗口採 10,080 分鐘。同方案的各可比區段以末值減首值，回修後淨負值留空。"
                  "效率只累計有回應且有 tokens 的區段 Δpp，T 與 N 為各段首快照之後到末快照（含）的 tokens 及回應數，排除缺口。",
                  "- pp／百萬 tokens = Δpp × 1,000,000 ÷ T，pp／百筆 = Δpp × 100 ÷ N，tokens／pp = T ÷ Δpp。"
                  "分母為零或資料不足顯示 —。零變化可能來自取整或更新延遲。",
                  "- 只列出有觀測的日期。分日與切換前後是重疊視角，請勿加總。設定不證明實際路由。"
                  "帳戶可能包含並行或其他裝置用量。本機沒有紀錄不表示實際用量為零。",
                  "", "### 全檔診斷", "",
                  f"同時重複快照 {data['duplicates']} 筆，同時衝突 {sum(r['conflict'] for r in data['series'])} 個時間點。"])
    _table(lines, ["來源", "非零計數項", "數量"],
           ([src, key, value] for src, diag in (("逐筆", data["diagnostics"]), ("快照", data["account_diagnostics"]))
            for key, value in sorted(diag.items()) if value))
    return "\n".join(lines)
