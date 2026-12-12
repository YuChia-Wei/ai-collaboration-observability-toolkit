"""Render bounded Grafana controls from the same closed history projection."""
from __future__ import annotations

import json
from pathlib import Path

from scripts import session_usage as usage
from scripts.history_sources import SOURCES

BASE = Path(__file__).resolve().parents[1] / "config/grafana"
DS = {"type": "grafana-postgresql-datasource", "uid": "local-history"}
PAGES = [
    ("ai-agent-usage", "01 使用總覽"), ("codex-local-quota", "02 訂閱與重置"),
    ("local-api-costs", "03 API 與費用"), ("codex-local-efficiency", "04 模型效率"),
    ("local-delegation", "05 跨工具協作"), ("local-coverage", "06 資料品質"),
]
DIMS = {"tool": "執行工具", "interface": "介面", "vendor": "模型供應商", "configured": "設定模型",
        "actual": "回報模型", "effort": "推理", "speed": "速度", "role": "角色", "funding": "額度來源",
        "pool": "額度池", "evidence": "證據", "conversation_kind": "對話分類",
        "conversation_evidence": "附屬證據"}
WINDOW = "observed >= $__timeFrom()::timestamptz AND observed < $__timeTo()::timestamptz"
DAY = "date_trunc('day', observed, 'Asia/Taipei')"
SUM = """sum(tokens_in+tokens_out) AS "總 tokens",
  CASE WHEN count(cached)=count(*) THEN sum(tokens_in-cached-coalesce(written,0)) END AS "未快取輸入",
  sum(tokens_out) AS "輸出", CASE WHEN count(cached)=count(*) THEN
  round(100*sum(cached)/nullif(sum(tokens_in),0),2) END AS "快取率 %",
  count(*) AS "回應", max(observed) AS "最後觀測" """
# A group with only a single point or a negative net change has no usable delta.
SEGMENTS = """SELECT pool,basis,segment,minutes,min(observed) lo,max(observed) hi,
  (array_agg(used ORDER BY observed DESC))[1] - (array_agg(used ORDER BY observed))[1] AS pp
  FROM q WHERE segment IS NOT NULL GROUP BY pool,basis,segment,minutes"""
FRESH = """SELECT max(prior) FILTER (WHERE kind='scan') AS "保留起點",
  min(observed) FILTER (WHERE kind<>'scan') AS "首筆觀測",
  max(observed) FILTER (WHERE kind<>'scan') AS "最後觀測",
  max(imported) FILTER (WHERE kind='scan') AS "最後匯入掃描",
  CASE WHEN max(imported) FILTER (WHERE kind='scan') < now()-interval '1 hour' THEN '掃描過期'
       WHEN $__timeFrom()::timestamptz < max(prior) FILTER (WHERE kind='scan') THEN '部分超出保留期'
       WHEN count(*) FILTER (WHERE kind<>'scan' AND """ + WINDOW + """)=0 THEN '無觀測，不能推定為零'
       ELSE '僅涵蓋已匯入樣本' END AS "本機歷史 v1" FROM facts"""


def variable(name, label, values=None):
    current = values[0] if values else "auto"
    return dict(name=name, label=label, type="custom" if values else "textbox",
                query=",".join(values) if values else current, current=dict(text=current, value=current),
                options=[dict(text=v, value=v, selected=v == current) for v in (values or [current])])


def ref(key):
    return "$" + "{" + key + ":sqlstring}"


class Page:
    def __init__(self, number, rows):
        uid, title = PAGES[number]
        self.rows, self.panels, self.variables, self.y = rows, [], [], 0
        self.data = dict(uid=uid, title=title, timezone="Asia/Taipei", schemaVersion=40, editable=False,
                         time={"from": "now-7d", "to": "now"}, refresh="15m", panels=self.panels,
                         templating=dict(list=self.variables), tags=["local-history"],
                         links=[dict(title=t, type="link", url="/d/" + u, keepTime=True) for u, t in PAGES] +
                         [dict(title="Collector 健康", type="link", url="/d/ai-collector-health", keepTime=True)])

    def controls(self, prefix="h", subset=None):
        clauses = []
        for field in subset or DIMS:
            name = prefix + "_" + field
            values = sorted({r[field] for r in self.rows if r["kind"] in ("response", "activity") and r.get(field)})
            self.variables.append(variable(name, ("" if prefix == "h" else prefix + " ") + DIMS[field],
                                           ["all", *values]))
            clauses.append(f"({ref(name)}='all' OR {field}={ref(name)})")
        return " AND ".join(clauses)

    def panel(self, title, sql, h=8, chart=False, half=False):
        x = 12 if half else 0
        if half:
            self.panels[-1]["gridPos"]["w"] = 12
            self.y -= h
        target = dict(refId="A", rawSql=sql, format="time_series" if chart else "table",
                      rawQuery=True, editorMode="code", datasource=DS)
        defaults = dict(noValue="—", custom=dict(minWidth=74))
        overrides = [dict(matcher=dict(id="byType", options="time"),
                          properties=[dict(id="custom.width", value=170)]),
                     dict(matcher=dict(id="byRegexp", options="/^(pool|configured|problem|source|category|actual)$/"),
                          properties=[dict(id="custom.width", value=145)])]
        if chart:
            defaults = dict(noValue="—", custom=dict(drawStyle="points", showPoints="always", pointSize=6))
            overrides = []
        self.panels.append(dict(id=1000+len(self.panels), title=title, type="timeseries" if chart else "table",
                                datasource=DS, targets=[target], gridPos=dict(x=x, y=self.y, w=24-x, h=h),
                                description="本機歷史 v1 · 台北時間 [起點, 終點) · 依觀測時間。空白代表未知。",
                                fieldConfig=dict(defaults=defaults, overrides=overrides),
                                options=dict(tooltip=dict(mode="multi")) if chart else dict(showHeader=True)))
        self.y += h


def overview(page):
    page.variables.append(variable("audit", "自動審核", ["include", "exclude"]))
    filt = page.controls() + " AND (" + ref("audit") + "='include' OR role<>'approval_reviewer')"
    data = " FROM facts WHERE kind='response' AND " + filt
    page.panel("台北日曆 · 以選取終點為截止，當日及本月未滿期", """
      WITH t AS (SELECT $__timeTo()::timestamptz e), d AS (
      SELECT e, date_trunc('day',e,'Asia/Taipei') s FROM t), spans AS (
      SELECT 1 n,'當日迄今' label,s lo,e hi FROM d UNION ALL SELECT 2,'昨日同時段',s-interval '1 day',e-interval '1 day' FROM d
      UNION ALL SELECT 3,'近 7 天',e-interval '7 days',e FROM d UNION ALL
      SELECT 4,'本月迄今',date_trunc('month',e,'Asia/Taipei'),e FROM d)
      SELECT label AS "期間",lo AS "起點",hi AS "截止",x.* FROM spans LEFT JOIN LATERAL
      (SELECT """ + SUM + data + " AND observed>=lo AND observed<hi) x ON true ORDER BY n", 7)
    data += " AND " + WINDOW
    page.panel("選取期間 · 工具 × 模型 · 回應層", 'SELECT provider,tool,vendor,configured,actual,evidence,' +
               SUM + data + " GROUP BY 1,2,3,4,5,6 ORDER BY 7 DESC")
    for bucket, label in (("hour", "小時"), ("day", "日")):
        page.panel("每" + label + " tokens · 輸入含快取，輸出含推理",
                   f"""SELECT date_trunc('{bucket}',observed,'Asia/Taipei') AS time,
                   sum(tokens_in) AS "輸入",sum(tokens_out) AS "輸出" """ + data + " GROUP BY 1 ORDER BY 1",
                   9, True, bucket == "day")
    page.panel("角色占比 · tokens", """SELECT role,sum(tokens_in+tokens_out) AS tokens,
      round(100*sum(tokens_in+tokens_out)/nullif(sum(sum(tokens_in+tokens_out)) OVER(),0),2) AS "%" """ +
               data + " GROUP BY 1 ORDER BY 2 DESC", 7)
    page.panel("尖峰時段 · tokens", """SELECT date_trunc('hour',observed) AS "小時",
               sum(tokens_in+tokens_out) AS tokens """ + data + " GROUP BY 1 ORDER BY 2 DESC LIMIT 5", 7, half=True)
    page.panel("帳戶快照 · 僅計樣本，獨立於工具篩選", """SELECT source,pool,unit,count(*) AS "樣本",
      max(observed) AS "最後觀測" FROM facts WHERE kind IN ('quota','balance') AND """ +
               WINDOW + " GROUP BY 1,2,3", 6)
    page.panel("Codex 側聊候選 · attached 直接附屬 / attached_descendant 衍生子代理",
               """SELECT conversation_kind AS "分類", conversation_evidence AS "證據",
               role AS "角色", configured AS "設定模型", effort AS "推理強度",
               sum(tokens_in) AS "輸入",sum(cached) AS "快取讀取",sum(reasoning) AS "推理 tokens",""" +
               SUM + data + " AND tool='codex' GROUP BY 1,2,3,4,5 ORDER BY 9 DESC", 10)
    page.panel("Codex 側聊候選 · 每日用量，空白代表未知",
               "SELECT " + DAY + """ AS time,sum(tokens_in+tokens_out) AS tokens,conversation_kind AS metric""" +
               data + " AND tool='codex' GROUP BY 1,3 ORDER BY 1", 8, True)


def quota(page):
    data = " FROM facts WHERE kind IN ('quota','balance') AND " + WINDOW
    page.panel("帳戶觀測 · 到期或過期請勿視為可用 · 不套用模型篩選", """
      WITH q AS (SELECT * """ + data + """), latest AS (
      SELECT DISTINCT ON (pool,minutes,unit) * FROM q ORDER BY pool,minutes,unit,observed DESC)
      SELECT pool,minutes AS "窗口分鐘",unit,used AS "已用 %",remaining AS "觀測剩餘",
      CASE WHEN source='signed' AND observed<(SELECT max(observed) FROM q WHERE source='signed') THEN '後續缺樣'
           WHEN deadline<=now() OR expires<=now() THEN '已到期'
           WHEN observed<now()-interval '1 hour' THEN '過期' ELSE coalesce(problem,'近期') END AS "狀態",
      grants AS "贈送餘次",deadline AS "預定重置",expires AS "到期",observed AS "觀測",imported AS "匯入",
      CASE WHEN observed>now()-interval '1 hour' AND deadline>now()
      THEN round(extract(epoch FROM deadline-now())/60) END AS "距重置分鐘" FROM latest""")
    page.panel("各池剩餘 % · 重置標記在後次觀測，確切區間見事件表", """SELECT observed AS time,remaining,
      pool||' / '||coalesce(minutes::text,'?')||' min' AS metric """ + data +
               """ AND unit='percent' UNION ALL SELECT observed,100-used,
               CASE problem WHEN 'early' THEN '提前重置' WHEN 'scheduled' THEN '排定到期'
               WHEN 'plan_change' THEN '方案變更' ELSE '缺口' END FROM facts
               WHERE kind='boundary' AND used IS NOT NULL AND """ + WINDOW + " ORDER BY 1", 9, True)
    page.panels[-1]["fieldConfig"]["overrides"] = [
        dict(matcher=dict(id="byRegexp", options="/^(提前重置|排定到期|方案變更|缺口)$/"),
             properties=[dict(id="custom.pointSize", value=13)])]
    page.panel("Codex · 已觀測百分點 · 同基準分列，含缺口不代表完整消耗",
               "WITH q AS (SELECT * " + data + "), s AS (" + SEGMENTS + """)
      SELECT pool,minutes,basis,min(lo) AS "起",max(hi) AS "迄",
      sum(pp) FILTER (WHERE lo<hi AND pp>=0) AS "觀測百分點",
      count(*) AS "區段",count(*) FILTER (WHERE lo=hi OR pp<0) AS "不可比段"
      FROM s GROUP BY 1,2,3 ORDER BY 4""", 6)
    page.panel("每日 · 窗口內淨變動，跨日缺口不分攤 · Credits 獨立",
               "WITH q AS (SELECT *, " + DAY + " AS d " + data + """), s AS (
      SELECT d,pool,minutes,basis,segment,unit,count(*) n,
      (array_agg(remaining ORDER BY observed DESC))[1] last_value,
      (array_agg(remaining ORDER BY observed DESC))[1]-(array_agg(remaining ORDER BY observed))[1] delta
      FROM q GROUP BY 1,2,3,4,5,6)
      SELECT d,pool,minutes,basis,segment,unit,n,last_value AS "末筆餘量",
      CASE WHEN n>=2 AND segment IS NOT NULL AND delta<=0 THEN -delta END AS "百分點",
      CASE WHEN n>=2 AND unit='credits' THEN delta END AS "Credits 淨變化" FROM s ORDER BY d,segment""")
    page.panel("重置與缺口 · 依後次觀測選取，原因未知，贈送次數不計為重置", """
      SELECT prior AS "前次",observed AS "後次",problem AS "事件",evidence AS "判定",reason AS "證據",
      origin AS "來源",old_used AS "前 %",used AS "後 %",old_minutes,minutes,old_deadline,deadline,imported
      FROM facts WHERE kind='boundary' AND """ + WINDOW + " ORDER BY observed DESC", 11)
    page.panel("重置摘要 · scheduled / early 才計重置", """SELECT problem,count(*) AS "事件",
      max(observed) AS "最後觀測" FROM facts WHERE kind='boundary' AND """ + WINDOW + " GROUP BY problem", 6)
    page.panel("近期耗盡推估 · 至少三個遞增讀值、跨度一小時、早於重置才顯示",
               "SELECT pool,minutes,observed,forecast AS \"推估耗盡\" " + data +
               " AND forecast IS NOT NULL AND observed>now()-interval '1 hour' AND forecast>now()", 5)


def finance(page):
    page.variables.append(variable("calendar", "日期基準", ["billing", "taipei"]))
    data = " FROM facts WHERE " + WINDOW
    page.panel("USD · 依帳期桶起點或台北日 · 不拆分跨日桶，餘額不加總", """
      SELECT CASE WHEN """ + ref("calendar") + "='billing' THEN observed ELSE " + DAY + """ END AS "期間",
      tool,source,category,configured, CASE WHEN category NOT IN ('grant_balance','paid_balance')
      THEN sum(value) END AS "流量 USD",
      CASE WHEN category IN ('grant_balance','paid_balance') THEN
      (array_agg(value ORDER BY observed DESC))[1] END AS "期內末筆餘額 USD",
      (array_agg(expires ORDER BY observed DESC))[1] AS "到期",max(observed) AS "最後觀測",
      max(until) AS "原桶終點" """ + data + " AND kind='finance' GROUP BY 1,2,3,4,5 ORDER BY 1 DESC", 10)
    page.panel("訂閱、抵扣與現金分帳 · USD · 無來源留白",
               "SELECT tool," + ",".join(f"""sum(value) FILTER(WHERE category='{key}') AS "{label}" """
               for key, label in zip(("subscription", "grant", "applied", "cash", "token", "non_token",
                                      "unclassified", "list_estimate", "reported"),
                                     ("訂閱固定費", "贈額核發", "實際抵扣", "現金", "API token", "非 token",
                                      "未分類", "牌價估算", "申報"))) + data + " AND kind='finance' GROUP BY tool", 7)
    page.panel("組織 Usage · 不與工具回應合計", "SELECT observed,until,configured,requests,tokens_in,cached,tokens_out"
               + data + " AND kind='api' ORDER BY observed DESC")
    page.panel("Codex 牌價估算 · 單位 Credits，排除於 USD 帳務",
               'SELECT sum(estimated) AS "已估 Credits",count(estimated) AS "有估值",count(*) AS "樣本"' +
               data + " AND source='signed' AND kind='response'", 5)


def efficiency(page):
    lo, hi = "$__timeFrom()::timestamptz", "$__timeTo()::timestamptz"
    middle = f"({lo}+({hi}-{lo})/2)"
    tables = []
    for key, start, end in (("A", lo, middle), ("B", middle, hi)):
        limits = []
        for field, label, default in (("from", "起", start), ("to", "迄", end)):
            name = key + "_" + field
            page.variables.append(variable(name, key + " " + label + " · 台北 ISO"))
            limits.append(f"coalesce(nullif({ref(name)},'auto')::timestamptz,{default})")
        filt = page.controls(key, ["tool", "configured", "effort", "speed", "role", "conversation_kind"])
        tables.append(f"""SELECT '{key}' AS side, {limits[0]} AS l, {limits[1]} AS h, *,
          ({filt}) AS chosen FROM raw WHERE observed>={limits[0]} AND observed<{limits[1]}""")
    query = """WITH raw AS MATERIALIZED (SELECT * FROM facts WHERE kind IN ('response','quota','boundary')),
      both_periods AS (""" + " UNION ALL ".join(tables) + """),
      r AS (SELECT * FROM both_periods WHERE kind='response'), q AS (
      SELECT * FROM both_periods WHERE pool='codex_shared' AND minutes=10080 AND kind='quota'),
      seg AS (""" + SEGMENTS.replace("SELECT pool", "SELECT side,pool").replace(
          "GROUP BY pool", "GROUP BY side,pool") + """),
      aligned AS (SELECT s.side,s.segment,s.pp,count(*) n,sum(tokens_in+tokens_out) t
        FROM seg s JOIN r ON r.side=s.side AND r.observed>s.lo AND r.observed<=s.hi
        WHERE s.lo<s.hi AND s.pp>=0 AND r.tool='codex'
        GROUP BY s.side,s.segment,s.pp HAVING bool_and(chosen) AND sum(tokens_in+tokens_out)>0),
      eligible AS (SELECT r.side FROM r WHERE chosen GROUP BY r.side
        HAVING bool_and(tool='codex' AND evidence='configured') AND count(DISTINCT configured)=1
        AND (SELECT count(DISTINCT q.basis) FROM q WHERE q.side=r.side)=1
        AND NOT EXISTS (SELECT 1 FROM r x WHERE x.side=r.side AND x.tool='codex' AND NOT x.chosen)),
      aligned_total AS (SELECT side,sum(pp) pp,sum(n) n,sum(t) t FROM aligned JOIN eligible USING(side) GROUP BY side),
      totals AS (SELECT side,min(l) l,max(h) h,count(*) samples,count(DISTINCT configured) models,
        count(*) FILTER(WHERE evidence IN ('unknown','ambiguous') OR configured='orchestrator') uncertain,
        sum(tokens_in) tin,sum(tokens_out) tout,CASE WHEN count(cached)=count(*) THEN sum(cached) END cache,
        CASE WHEN count(reasoning)=count(*) THEN sum(reasoning) END reason,
        avg(tokens_in) avgin,avg(tokens_out) avgout,avg(cached) avgcache,avg(reasoning) avgreason,
        avg(tokens_in+tokens_out) mean,avg(latency) ms,count(latency) timed FROM r WHERE chosen GROUP BY side)
      """
    page.panel("A / B · auto 平分所選期間，可各填台北日期時間 · B−A 每筆差異", query + """
      SELECT side,samples AS "回應",models AS "設定數",uncertain AS "路由未明",round(mean,2) AS "tokens／筆",
      round(mean-lag(mean) OVER(ORDER BY side),2) AS "每筆差異",l AS "起",h AS "迄",
      tin AS "輸入",cache AS "快取",tout AS "輸出",reason AS "推理" FROM (VALUES ('A'),('B')) s(side)
      LEFT JOIN totals USING(side) ORDER BY side""", 6)
    page.panel("回應平均 · 缺欄只取已知樣本 · 延遲毫秒", query + """
      SELECT side,round(avgin,2) AS "輸入",round(avgcache,2) AS "快取",round(avgout,2) AS "輸出",
      round(avgreason,2) AS "推理",round(ms,1) AS "延遲 ms",timed AS "延遲樣本" FROM totals ORDER BY side""", 5)
    page.panel("週窗口觀測 · 非模型實扣 · 混用、路由不明、篩掉部分 Codex 或跨基準時不估", query + """
      SELECT side,samples AS "回應",n AS "對齊",samples-coalesce(n,0) AS "排除",t AS "對齊 tokens",
      (SELECT count(*) FROM q WHERE q.side=v.side) AS "快照",
      (SELECT count(*) FROM both_periods b WHERE b.side=v.side AND kind='boundary'
        AND (minutes=10080 OR old_minutes=10080)) AS "缺口",
      pp AS "對齊百分點",round(pp*1000000/t,3) AS "點／百萬 tokens",round(pp*100/n,3) AS "點／百筆",
      round(t/nullif(pp,0),1) AS "tokens／點" FROM totals v LEFT JOIN aligned_total USING(side) ORDER BY side""", 6)
    page.panel("樣本組成 · 調整設定比較相同角色", query + """
      SELECT side,tool,configured,actual,effort,speed,role,evidence,conversation_kind,count(*) AS "樣本",
      min(observed) AS "首筆",max(observed) AS "末筆" FROM r WHERE chosen GROUP BY 1,2,3,4,5,6,7,8,9 ORDER BY 1,10 DESC""")


def delegation(page):
    data = " FROM facts WHERE kind IN ('response','activity') AND tool<>'codex' AND " + WINDOW + " AND " + page.controls(
        subset=[k for k in DIMS if not k.startswith("conversation_")])
    page.panel("明示關聯 · 只計執行端終態，無法評估品質", """
      SELECT caller AS "呼叫端",tool,configured,actual,pool,count(*) AS "委派結果",
      round(100*avg((outcome='success')::int) FILTER(WHERE outcome<>'unknown'),2) AS "成功率 %",
      round(avg(latency),1) AS "平均 ms",max(observed) AS "最後觀測" """ + data +
               " AND caller='codex' GROUP BY 1,2,3,4,5")
    page.panel("未關聯占比 · 不以時間接近建立關係", """SELECT tool,source,count(*) AS "活動",
      round(100*avg((caller='unknown')::int),2) AS "未知 %",count(problem) AS "缺口" """ +
               data + " GROUP BY 1,2")


def quality(page):
    source_values = ",".join("('" + s + "')" for s in SOURCES)
    page.panel("來源健康 · 歷史 v1 · 無資料不等於零，手動來源按最後觀測", """
      WITH source_list(source) AS (VALUES """ + source_values + """), status AS (
      SELECT source,max(observed) last_seen,max(imported) received,
      (array_agg(problem ORDER BY observed DESC))[1] last_issue,
      count(*) FILTER(WHERE """ + WINDOW + """) n,
      count(*) FILTER(WHERE kind='response' AND """ + WINDOW + """) responses,
      count(*) FILTER(WHERE kind='response' AND configured='unknown' AND """ + WINDOW + """) unmapped
      FROM facts GROUP BY source)
      SELECT source,last_seen,received,CASE WHEN last_seen IS NULL THEN '未接入'
      WHEN last_issue IS NOT NULL THEN last_issue WHEN last_seen<now()-interval '1 hour' THEN '過期'
      WHEN n=0 THEN '區間無觀測' ELSE '有觀測' END AS "狀態", n AS "區間樣本", responses AS "回應",
      round(100.0*unmapped/nullif(responses,0),2) AS "未辨識模型 %" FROM source_list
      LEFT JOIN status USING(source) ORDER BY source""", 12)
    page.panel("最近掃描 · 重播、晚到、保留期與缺口", """SELECT imported,prior AS "保留起點",duplicates,late,
      invalid,outside,pruned,unstable AS "異動或消失待重試" FROM facts WHERE kind='scan'""", 5)
    page.panel("Prometheus v3 獨立對帳 · 同範圍差額與 counter resets，不能全歸因於重置", """
      SELECT observed,until,imported,local_tokens,increase,gap,resets,series,usable,scrapes,success,expected
      FROM facts WHERE kind='check' AND """ + WINDOW + " ORDER BY observed DESC", 6)
    page.panel("訂閱事件與資料缺口 · 與 counter resets 分列", """SELECT source,problem,count(*) AS "筆數",
      max(observed) AS "最後觀測" FROM facts WHERE problem IS NOT NULL AND """ + WINDOW + " GROUP BY 1,2")
    page.panel("Codex 附屬證據覆蓋 · 僅計保留期內首筆落在選區的執行緒，未收集的短命對話未知", """
      SELECT conversation_kind AS "分類",conversation_evidence AS "證據",
      sum(first_retained::int) AS "首見執行緒",count(*) AS "回應",sum(tokens_in+tokens_out) AS tokens,
      min(observed) AS "首筆觀測",max(observed) AS "末筆觀測",max(imported) AS "末筆匯入"
      FROM facts WHERE kind='response' AND tool='codex' AND """ + WINDOW + " GROUP BY 1,2 ORDER BY 1,2", 7)
    # Count scrapes of one gauge channel, never the value of the gauge.
    def samples(selector):
        return ('sum(count_over_time(antigravity_session_tokens{ai_agent_provider="google",'
                'ai_agent_product="antigravity",token_type="input"' + selector + '}[$__range] offset 1ms))')

    all_models = samples("")
    unknown = samples(',model_family=~"unknown|unmapped|"')
    datasource = dict(type="prometheus", uid="prometheus")
    page.panels.append(dict(
        id=1190, title="agy Status Line · 未辨識模型的抓取樣本比例 · Prometheus",
        description="只取輸入 gauge 的抓取樣本，含空白模型。沒有樣本時未知。不能當作回應或用量占比。",
        gridPos=dict(x=0, y=page.y, w=24, h=5), type="stat", datasource=datasource,
        fieldConfig=dict(defaults=dict(unit="percent", min=0, max=100, noValue="未知"), overrides=[]),
        targets=[dict(refId="A", datasource=datasource, instant=True, range=False,
                      expr=f"100 * ({unknown} or (0 * {all_models})) / {all_models}")]))
    page.y += 5


def dashboards(rows):
    originals = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in (BASE / "dashboards").glob("*.json")}
    for index, fill in enumerate((overview, quota, finance, efficiency, delegation, quality)):
        page = Page(index, rows)
        fill(page)
        page.panel("觀測與匯入 · 帳戶與來源健康獨立於模型篩選", FRESH, 5)
        if not index:
            base = originals["ai-agent-usage"]
            page.data["title"] = base["title"]
            page.variables.extend(base["templating"]["list"])
            for panel in base["panels"]:
                panel["gridPos"]["y"] += page.y
                page.panels.append(panel)
        originals[page.data["uid"]] = page.data
    return originals


def install(directory, rows):
    directory.mkdir(mode=0o700, exist_ok=True)
    for name, dashboard in dashboards(rows).items():
        path = directory / (name + ".json")
        text = json.dumps(dashboard, ensure_ascii=False, indent=2) + "\n"
        if not path.exists() or path.read_text(encoding="utf-8") != text:
            usage.write_text(text, path)
