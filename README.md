# AI Collaboration Observability Toolkit

一套隱私優先、以 OpenTelemetry Collector 為唯一 host telemetry
入口的本機 AI 協作可觀測性工具。Grafana、Loki、Tempo 與 Prometheus
提供執行與用量證據；Phoenix 在 Evaluation 模式只接收已去識別且具
OpenInference span kind 的 traces，並支援 header 明確退出。

[English](README.en.md)

## 三層證據

v0.2.0 只保留隱私過濾後的 LGTM 分析資料，不另存 source archive。

- Provider native：經隱私過濾後保留 codex.* 與 antigravity_*，供原生診斷。
- AI-agent canonical：Collector 建立 ai_agent.* 副本，供跨 AI coding agent 的 bounded usage 分析。
- AI Context：ai_context.* 保留給 framework、skill、rule、validation、wait、retry 與 outcome 的顯式 emitter；目前只有 schema／fixture，沒有 production emitter 或 dashboard。

三者不互相代替。Dashboard 不用 fallback 把 provider 訊號冒充 framework
證據。只有 provider-reported token、exact model 與版本化 rate card 都存在
時才顯示公開 API 基礎牌價估算；extension-observed gauges 不會被冒充成
counter 或帳務。

## 架構與模式

    AI tools / applications / AI Context hooks
                       | OTLP gRPC or HTTP
                       v
              OpenTelemetry Collector
              |-- metrics --> Prometheus --+
              |-- logs ----> Loki ---------+--> Grafana
              +-- traces --> Tempo --------+
                           +--> redacted OpenInference spans (default-on) --> Phoenix

| 模式 | 用途 | Phoenix | 資料政策 |
| --- | --- | --- | --- |
| core | 個人本機 LGTM 基線 | 無 | LGTM 分析資料；privacy／cardinality filter |
| evaluation | trace 評註、資料集與實驗 | 有 | 已去識別且含 `openinference.span.kind` 的 span 預設轉送 Phoenix，`x-ai-observability-phoenix: false` 可退出 |
| corporate | 公司電腦 metadata-only 基線 | 無 | exact keep_keys allowlist，未知欄位一律丟棄 |

Evaluation 與 Corporate 不可同時啟用。一般運作只發布 Collector（既有
OTLP gRPC、OTLP HTTP、health 端口）、Grafana，以及 Evaluation 模式的
Phoenix。所有 host ports 綁定 127.0.0.1；Prometheus、Loki、Tempo 與
Postgres 留在 Compose 內部網路。Tempo 與 Phoenix 的 OTLP receivers 不發布到 host。

## Compose-first 快速開始

先建立 .env 並修改範例密碼：

    Copy-Item .env.example .env
    docker compose -f compose.yaml up -d
    docker compose -f compose.yaml ps

Evaluation 模式（Core 的 LGTM，再加 Phoenix）：

    docker compose -f compose.yaml -f compose.evaluation.yaml up -d

Corporate 模式：

    docker compose -f compose.yaml -f compose.corporate.yaml up -d

停止不刪除 named volumes：

    docker compose -f compose.yaml down

不要使用 down -v。資料清除只應在精確確認 Compose project 與 Owner
明示授權後執行。

Python 不是啟動 containers 的必要條件；它是選用的 policy validator、
smoke orchestrator 與報告工具：

    uv run --offline --no-python-downloads --with-requirements requirements.txt python -B scripts/toolkit.py validate --mode all

這個驗證命令使用已快取的套件，uv 可能在快取目錄建立執行環境。若已有包含專案相依套件的 Python 環境，可直接執行下列命令。只需要比較用量時，可略過安裝與服務啟動，使用下方的記憶體內查詢。

    python scripts/toolkit.py validate --mode all
    python scripts/toolkit.py smoke --mode evaluation --persistence-check

跨平台 thin wrappers 位於 scripts/。

## 本機介面

- Grafana: http://127.0.0.1:3000
- Phoenix（Evaluation）: http://127.0.0.1:6006
- OTLP gRPC / HTTP: 127.0.0.1:4317 / 127.0.0.1:4318
- Collector health: http://127.0.0.1:13133

Grafana 透過內部網路讀取 Prometheus、Loki、Tempo；一般的驗證與 smoke
不需發布這些後端的 host ports。只有直接除錯資料來源 API 時，才在所選模式的
Compose 檔案後加入 `compose.debug.yaml`，例如 Evaluation：

    docker compose -f compose.yaml -f compose.evaluation.yaml -f compose.debug.yaml up -d

這會額外將 Prometheus 9090、Loki 3100、Tempo 3200 綁到 127.0.0.1；
可用 `.env` 的 `PROMETHEUS_PORT`、`LOKI_PORT`、`TEMPO_PORT` 調整。
Core 可用 `-f compose.yaml -f compose.debug.yaml`。詳見
[Operations](docs/OPERATIONS.md)。

Evaluation 可把常用選項保留在本機 `.env`，日後使用一般的 Evaluation 指令即可。
`EVALUATION_BACKENDS=debug` 選用上述本機查詢埠，`EVALUATION_GRAFANA=insights`
選用兩張輕量儀表板。兩者預設關閉。`EVALUATION_TEMPO_CONFIG` 可指向現有的
Tempo 設定檔。移機時請另行保存 `.env` 與外部檔案，重建前先核對保留期。

## 已驗證的 provider surfaces

- Codex CLI 0.146.1 / app-server 0.147.0-alpha.6.5：versioned fixture、
  native dashboard、role-aware ai_agent.* normalization，以及 exact mapped
  model 的版本化公開 API USD 與 Codex credits 分離估算。
- Codex lifecycle Hooks：[`examples/codex-hooks`](examples/codex-hooks/README.md)
  提供 opt-in、metadata-only 的 `AGENT`／`TOOL` Phoenix trace，以及另外明確
  開啟的 user-prompt／exact-allowlisted MCP-response byte proxy；不產生
  LLM/token/cost 或 prompt effectiveness 資料。
- Google Antigravity：direct Hooks 與 CLI status-line extension；usage 為
  observed metadata，非帳務。先執行 `python scripts/install_antigravity.py`
  預覽，再加 `--apply` 安裝使用者層級整合；啟動 stack 本身不會啟用 callbacks。
- Claude Code：原生 OpenTelemetry token metric、privacy-reviewed canonical
  mapping、synthetic fixture 與 context attribution dashboard。GitHub Copilot
  目前仍只有上游組織／企業 usage 文件，不宣稱 normalized support。

詳見 [Provider support matrix](docs/PROVIDER-SUPPORT.md)、
[Codex integration](docs/CODEX-INTEGRATION.md) 與
[Antigravity integration](docs/ANTIGRAVITY-INTEGRATION.md)。Claude 的 metrics-only
設定見 [`examples/claude-code`](examples/claude-code/README.md)。

Codex 設定只合併 examples/codex/config.toml.example 的 [otel] 區段，
保留既有 model、sandbox、MCP、skills 與 project 設定；三個 endpoint
必須指向 loopback Collector，且 log_user_prompt=false。變更後由 Owner
重新啟動 Codex。

## Session 用量報表與公司彙總

Opt-in 的 `session-usage` 可從明確指定的本機 Codex rollout 目錄，產生
metadata-only JSON／CSV，依 pseudonymous session、設定的 model／reasoning
effort 檢視原生 response token 與公開 credits equivalent。設定值與實際
reroute／扣款分開呈現；不支援的舊格式保留 partial／null。
公司可用同一私密 HMAC key 的 JSON 報表透過 `session-usage-merge` 驗證與去重。
預設報表與合併離線執行。`--include-account-usage` 可另行保留本機帳戶額度
快照；`--official-usage` 透過已安裝 Codex 的短暫 app-server 查詢官方帳戶
餘額與可取得的 thread 估算。新預設為 v3 報表，包含 operation、
不計價分類與簽章政策來源；舊 v1/v2 可用相符 archived rate card 合併。
餘額不加總或差額歸因到
session；官方估算與本機 credits equivalent 分開，缺失保留明確狀態，
都不宣稱實際扣款。此流程不需重啟服務，也不把 session ID 或 HMAC 識別碼放入
Prometheus／Loki index labels。操作與隱私界線見
[Session usage](docs/SESSION-USAGE.md)。

### Codex 訂閱額度與模型用量效率

`session-insights` 可從指定目錄直接讀取用量，或使用一份已驗簽的全執行緒 JSON。下例使用合成資料與已安裝的 Python 3.11+，預設只輸出 Markdown，不建立金鑰檔、逐筆報表或歷史庫。

    uv run --offline --no-python-downloads --no-project --quiet python -B scripts/toolkit.py session-insights --source-root fixtures/session-resets --include-account-usage --start 2026-10-09 --end 2026-10-11

報表在本機產生台北時間的
每日與模型切換前後比較。支援訂閱額度重置的觀測區間、分段消耗及資料缺口，
另可選用 Prometheus v3 同期對帳。提供兩份
Core／Evaluation 選用儀表板「Codex 訂閱額度與 Credits 監控」及「模型用量效率」。
預設不傳送資料，詳見[操作步驟與解讀限制](docs/CODEX-INSIGHTS.zh-TW.md)。

### 多工具歷史查詢

私人 Core／Evaluation 可選用 `local-history` 和 `compose.history.yaml`，
在 Grafana 依觀測時間查詢總覽、訂閱與重置、API 分帳、模型 A/B、
跨工具委派與資料品質。支援封存補讀與匿名 Markdown，不會自動啟動。
詳見[操作、來源契約與合成驗收](docs/MULTI-TOOL-HISTORY.zh-TW.md)。

## Dashboard

- Collector 健康狀態（Collector Health）
- Codex 原生 Telemetry（Codex Native Telemetry）
- Codex Auto-review 用量（Approval Reviewer）
- AI Agent 用量（AI Agent Usage）
- AI Agent 活動（Metadata 與 Trace）
- Antigravity 用量（觀測值，非帳務）
- Claude / Codex Context 歸因

Codex Native 保留既有 UID ai-codex-usage；Auto-review 以獨立 UID
ai-codex-auto-review 呈現 `approval_reviewer` 的次數、token 類型、cached
比例與不計價／未估價邊界。AI Agent Usage 依 provider／product／role／model 查詢
ai_agent_*，並把公開 API USD 與 Codex credits estimate 分開。Cached token
依適用 rate card 折價。官方確認 ChatGPT 帳號登入的 approval safety
Auto-review 免費且不算方案用量；v3 在核准的個人／企業 credits 等值範圍
分開呈現 non-billable，actual model 仍為 unmapped，API USD 仍未估價。
本機 `/review`、GitHub PR code review、一般 subagent 與未知模型不套用此政策。
v3 以固定 30 秒保存當時的費用／credit rate，再積分選定範圍；價格更新
不重新套用全部歷史 token。舊 v2 view 保留原卡；兩分鐘估算邊界、缺漏
與 retention 仍限制歷史精度，所有等值估算都不是實際扣款。
官方生效日期未確認，不回填舊資料。完整來源與限制見
[計價與歷史資料評估](docs/PRICING-REVIEW-2026-10-07.md)。
Activity 從 Loki 查 metadata-only events，並以 trace_id
關聯 Tempo；Antigravity dashboard 維持 provider-native observed gauges。因
目前沒有真實 AI Context emitter，原先兩張 ai_context_* dashboards 已移除，
避免把設計中的 contract 呈現成已可觀測能力。

## 閱讀 Phoenix

Phoenix 的 waterfall、span status 與 attributes 可以協助找出慢操作、重複處理、
工具錯誤與長等待，但前提是 sender 產生 OpenInference-compatible spans。一般
Codex internal spans 缺少 LLM kind/model/token/input/output 語意，只保留在 Tempo；
這也是 Phoenix 預設 cost/token/LLM panels 無資料的預期原因。privacy-safe traces
不含 prompt/response 內容，也不能單獨證明答案正確。請依 [Phoenix Trace 閱讀指南](docs/PHOENIX-READING-GUIDE.zh-TW.md)
逐步判讀，並以 [Telemetry 詞彙表](docs/TELEMETRY-GLOSSARY.zh-TW.md) 對照 canonical
英文 identifier。

可先唯讀檢查，再把中文 annotation rubric 套用到一個既有 Phoenix Project：

    python scripts/toolkit.py phoenix-annotations --project "<project-name>"
    python scripts/toolkit.py phoenix-annotations --project "<project-name>" --apply

Synthetic smoke traces 固定使用 `ai-collaboration-observability-fixture` Project
與可辨識的 trace IDs；不需要刪除歷史資料來區分真實 traces。

## 驗證

三個層級都必須明確報告：

1. Static：repository policy、JSON/YAML/TOML、unit tests。
2. Native config：Compose merge 與各 backend/Collector 原生 validator。
3. Runtime：Evaluation 全服務、Corporate 隔離測試、privacy 新時間窗、
   native/canonical reconciliation 與 named-volume persistence。

    python scripts/toolkit.py validate --mode all --static-only
    python -m unittest discover -s tests -v

若某個 validator 或 runtime 不可用，狀態必須是 not-executed，不可寫成 passed。

## 文件

- [v0.2.0 發布說明](docs/RELEASE-NOTES-v0.2.0.md)
- [v0.2.0 驗證狀態與 Issue 盤點](docs/RELEASE-READINESS-v0.2.0.md)
- [CHANGELOG](CHANGELOG.md)
- [Architecture](docs/ARCHITECTURE.md)
- [Data contract](docs/DATA-CONTRACT.md)
- [Privacy](docs/PRIVACY.md)
- [Operations](docs/OPERATIONS.md)
- [Phoenix Trace 閱讀指南（zh-TW）](docs/PHOENIX-READING-GUIDE.zh-TW.md)
- [Telemetry 詞彙表（zh-TW）](docs/TELEMETRY-GLOSSARY.zh-TW.md)
- [Provider support matrix](docs/PROVIDER-SUPPORT.md)
- [Context attribution design](docs/CONTEXT-ATTRIBUTION.md)
- [Dependencies](docs/DEPENDENCIES.md)
- [Validation report](docs/VALIDATION-REPORT.md)
- [Roadmap](docs/ROADMAP.md)

## 安全邊界

這是本機研究與團隊試行基線，不是可直接暴露到網路的多租戶平台。
0.1.3 policy 僅保證新 ingestion window；升級前已存在於 named volumes
的歷史資料不會被靜默刪除。任何不可逆清除都需要 Owner 明示決策。

## Company / 32 GB workstation

Use Corporate mode: five services, no Phoenix/PostgreSQL or source archive,
1664 MiB total container memory limits, shorter retention, bounded query work.
See [company setup and limits](docs/COMPANY-LOW-RESOURCE.md).
