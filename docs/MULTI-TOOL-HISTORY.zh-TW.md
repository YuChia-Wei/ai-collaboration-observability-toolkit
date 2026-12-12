# 多工具用量、額度與 Grafana 歷史查詢

這是單一使用者、單一帳戶組合的本機選用功能。沒有預設來源、帳戶連線、背景服務或訂閱假設。換帳戶、API 組織或 HMAC 金鑰時，使用不同的私有目錄和獨立堆疊。這些資料即使移除識別碼，仍可反映工作節奏及財務狀態。禁止在共用 Grafana、Corporate 或對外開放的實例啟用。

## 先選查詢方式

- 若只需偶爾查詢或磁碟空間有限，使用 [session-insights --source-root](CODEX-INSIGHTS.zh-TW.md) 在記憶體內產生比較和事件明細。可省略本頁所有匯入、Docker 與輪詢步驟。輕量的 `compose.insights.yaml` 顯示最新一批 Prometheus gauges，仍有 24 小時與 8 筆預覽限制。
- 要切換歷史區間，使用 `local-history` 與 `compose.history.yaml`，兩個 overlay 擇一。後者沿用全部七個主要入口和兩個 Codex UID，在私有目錄產生儀表板，保留總覽既有 Prometheus 面板。歷史查詢不讀最新批次指標。
- 主機遙測只進既有 Collector。歷史功能從核准的檔案離線建立 SQLite，再以原子替換產生白名單欄位的 CSV 投影。Grafana 內建 PostgreSQL 資料源透過 `file_fdw` 唯讀查詢。額外的 PostgreSQL 僅加入有 Grafana 的隔離 internal network，無 host port，資料庫結構在 tmpfs 重建。沒有額外 OTLP、外掛、排程或代收憑證。

## 快速驗收

先設定 `$private` 為專案外、只有本人可讀寫、可持久保存的目錄。僅合成驗收可用短期儲存。請在乾淨的隔離環境操作，下列命令不會自行挑選連接埠或現用專案。安裝 [開發相依](../requirements-dev.txt) 後，使用 PowerShell 從專案根目錄執行。

~~~powershell
$key = Join-Path $private 'usage.key'
$old = Join-Path $private 'synthetic-older'
$env:HISTORY_STORE = Join-Path $private 'synthetic-history'
$summary = Join-Path $private 'comparison.md'
python3 scripts/toolkit.py session-key --output $key
python3 tests/history_grafana_smoke.py --generate $old
python3 scripts/toolkit.py local-history --mode core --store $env:HISTORY_STORE --key-file $key --source-root fixtures/session-resets --source-root $old --include-account-usage --feed fixtures/history/mixed.jsonl --retain-days 400 --a-from 2026-10-09 --a-to 2026-10-10 --b-from 2026-10-10 --b-to 2026-10-11 --summary $summary
~~~

金鑰與合成舊資料目錄只建立一次。案例固定在 2026 年 4 月至 10 月。重跑時應依測試日調整合成資料的保留天數，避免篩掉舊資料。未來時間會被拒絕。不要用合成目錄保存正式資料。

下列指令僅供**已隔離的測試專案**。先指定未用的 `COMPOSE_PROJECT_NAME`、`GRAFANA_PORT`、`OTLP_HTTP_PORT`、`OTLP_GRPC_PORT`、`OTEL_HEALTH_PORT` 及非預設的 Grafana 登入環境變數，並確認映像、掛載和資料卷均屬測試。請勿套用到現用服務。測試程式拒絕 Grafana 預設埠。

~~~powershell
$files = @('-f','compose.yaml','-f','compose.history.yaml')
docker compose @files config --quiet
docker compose @files up -d
python3 tests/history_grafana_smoke.py --check
docker compose @files restart history grafana
# 等資料源恢復後再查同一區間
python3 tests/history_grafana_smoke.py --check
~~~

Evaluation 使用其原有模式覆寫檔及獨立的 Phoenix 設定，再加 history overlay。所有服務仍綁定既有 loopback 設定。Grafana 載入後，在 AI Collaboration 資料夾開啟「AI Agent 用量」，選取台北時間 2026-10-09 08:00 至 2026-10-10 14:00。新選項會隨檔案重新佈建，已開啟的分頁可能需重新載入。Linux 主機需確保容器使用者可讀掛載的兩個子目錄，優先用限定的檔案 ACL，保護其父目錄及私有檔案。

## 持續更新與補讀

選定新的專用 `$env:HISTORY_STORE`、配對金鑰及已授權來源。可選一份或多份與目前費率卡相符的完整簽章 JSON（`--report`），也可指定一般和封存 rollout 目錄。只有加上 `--include-account-usage` 才會匯入 Codex 額度。報表必須為所有執行緒、包含子代理、通過既有簽章及結構驗證。直接掃描會沿用同一收集器和簽章流程。不同費率版本請依 [既有流程](SESSION-USAGE.md) 分開重建。

~~~powershell
python3 scripts/toolkit.py local-history --mode core --store $env:HISTORY_STORE --key-file $key --source-root $active --source-root $archived --include-account-usage --feed $approvedFeed --watch-seconds 900
~~~

省略不存在或未授權的參數。預設單次，指定 `--watch-seconds` 才在前景啟動後立即掃描、定期再試，最小 1 秒。Ctrl+C 停止，重新執行補讀仍存在的檔案。沒有主機自動啟動設定。直接讀檔限核准的 rollout 根目錄，不可指向整個使用者目錄。停用來源不會刪除已留存的觀測。

- 每次枚舉來源，以檔案識別、大小與修改時間辨識變化。變更的檔案從頭讀取，跨來源使用 HMAC 去重。目錄搬移、輪替或封存重播不會再加一次。請以原子換檔或附加方式產生資料，勿原地改內容又保留全部檔案屬性。不要混用獨立用途的目錄。
- 匯入器檢查讀取前後的檔案版本。單次匯入遇移動中的輸入會中止交易。前景輪詢會略過讀取時變動或消失的 rollout，保留其他穩定檔案，下輪再試。損壞的 feed、相同鍵但數值衝突或無效簽章仍會中止交易，保留前次可用投影。watch 模式僅寫入固定錯誤代碼。rollout 沿用原解析器，壞行計入診斷，下次檔案變更會重讀。發現衝突先比對核准來源，必要時用新的專用目錄重建。
- 針對首次到達和遲到觀測分別保存來源時間與匯入時間，按觀測重排重算，不覆寫首度匯入時間。歷史來源已刪除、從未收集、超出保留窗口或缺少基準都不能補成零。資料品質頁列出掃描與來源時間，失敗後須核對終端代碼及掃描是否過期。
- 新目錄初始保留 400 天，`--retain-days` 可設 1 至 3650，省略即沿用目錄政策。每次成功匯入按 UTC 觀測時間清理過期明細，縮短期限會移除舊觀測。日彙總由保留的明細查詢，未作跨期限封存。這不會修改 Prometheus、Loki、Tempo 的保留設定。資料卷和衍生的 CSV 不能代替備份，另行保護私有資料庫、原始來源與金鑰。
- `read/history.csv` 保存查詢明細，`read/scan.csv` 只保存最近一次公布的掃描狀態。短間隔輪詢且資料不變時，約每分鐘只更新一次小型狀態檔，不重讀或重寫整份明細。輪詢仍會檢查檔案屬性及清理過期列。遇到異動中的來源會提前更新狀態。另選 Prometheus 對帳時每輪仍會查詢。
- 有變動時會重建投影，重播後位元組完全相同的明細與摘要會略過替換。內容改變時仍需完整寫入並原子換檔，須預留暫存副本空間。SQLite 的查詢暫存使用記憶體，私有庫和交易日誌仍需磁碟。此模式無法保證固定容量上限。

舊版歷史庫升級時，請在核准維護時段先以原金鑰和原保留設定執行一次新版 `local-history`，確認 read 目錄內有兩份 CSV，再讓 history 服務載入新版 `views.sql`。兩者搭配使用，舊版查詢檢視表無法顯示分離後的掃描狀態。沒有啟用歷史模式的主機無須遷移。

### 短命側聊與衍生用量

~~~powershell
python3 scripts/toolkit.py local-history --mode core --store $env:HISTORY_STORE --key-file $key --source-root $active --source-root $archived --watch-seconds 2
~~~

兩秒指一輪結束到下一輪開始的等待時間。掃描、重建投影與 Grafana 更新另計，頻率越高，檔案枚舉成本越高。
要核對另一份明確授權的離線快照才加 `--threads-db $snapshot`，條件及訊號見[側聊分類](CODEX-INSIGHTS.zh-TW.md)。
這個選項只對直接掃描的 rollout 生效。簽章匯入採用原有證據。已入庫的回應即使來源消失仍按保留期查閱，
父執行緒晚到時可重新判讀已留存的子代理。若從未落盤、在輪詢間消失、整段持續寫入或只留下無回應的標頭，無法還原未收到的用量。
舊庫首次執行會重新掃描指定來源以補齊關聯，找不到來源的舊列保持未知。資料庫檢視表於歷史服務初始化建立，
升級既有歷史環境時，請於核准維護時段重新載入 history 服務的新結構。輕量模式不顯示側聊分類。

| 查詢 | 驗收方式 |
|---|---|
| 01 使用總覽 | 以「對話分類」選直接附屬或衍生用量，另依附屬證據、角色、模型、推理強度分組，檢視每日 tokens 與快取讀取率 |
| 04 模型效率 | A、B 可獨立選對話分類。篩去部分 Codex 用量時不計週額度效率，避免將帳戶扣額歸給側聊 |
| 06 資料品質 | 查未知與衝突樣本、觀測與匯入時間、最近一次輪詢遇到的異動檔案數。首見數只計保留期第一筆回應落在選區的執行緒。區間活躍執行緒去重數見離線報表 |
| 匿名摘要 | 例如 `--a-filter conversation_kind=attached --b-filter conversation_kind=attached_descendant`，也可篩選 `conversation_evidence`。無觀測時用量為未知 |

隔離驗收可在上方快速驗收匯入命令另加 `--source-root fixtures/session-conversations`，
並在重啟測試前後執行 `python3 tests/history_grafana_smoke.py --check-conversations`。
會額外核對 2026-11-01 的分類、快取率、A/B、首見執行緒和無樣本區間。

## 六個入口與公式

所有區間含起點、不含終點。顯示台北時間。表格空白或破折號代表未知。日曆卡以時間選擇器終點為基準，與「選取期間」表分列。資料新鮮度以觀測或成功掃描時間判斷，超過一小時標記過期。帳戶、健康與對帳欄不套用回應模型篩選。頁面上方連結可保留選取時間。

| 入口及 UID | 操作與限制 |
|---|---|
| 01 使用總覽 `ai-agent-usage` | 查當日、昨日同時段、近七天、本月、每小時及每日、峰值、角色和工具矩陣。可排除自動審核。歷史篩選使用工具、介面、模型供應商、設定、回報、推理、速度、角色、對話分類、附屬證據、資金來源、池及證據。下方既有資料使用獨立的 Prometheus 變數。 |
| 02 訂閱與重置 `codex-local-quota` | 每池、窗口分鐘和單位分列。點表示觀測，重置標在後次觀測，事件表保留前後讀值、時間、原新排程、判定及證據。贈送餘次與實際重置分開。過期或後續缺樣只能當成歷史。 |
| 03 API 與費用 `local-api-costs` | 切換供應商原桶及台北日。依桶起點歸日，保留終點，無法按日拆分跨日桶。訂閱、核發、抵扣、購買餘額、現金、申報及牌價各自顯示。餘額只取期內末筆，未匯入就未知。 |
| 04 模型效率 `codex-local-efficiency` | 四個時間欄預設 auto 平分所選期間，可分別輸入台北 ISO 時間或含時差時間，輸入後按 Enter。兩側各可選工具、設定、推理、速度、角色與對話分類。先查同設定，再擴大樣本。路由不明、混用、篩掉部分 Codex 回應、分母不同或資料不足時不給模型比較比率。 |
| 05 跨工具協作 `local-delegation` | 只依明示關聯列出 Codex 到執行端的終態。成功率以有終態結果為分母，延遲只用已知樣本。未知呼叫端分列。時間相近、共用模型、相同工作區均不能建立關聯。 |
| 06 資料品質 `local-coverage` | 查最後觀測、最後匯入、樣本、模型未辨識率、缺口、重播與晚到。無來源、未支援、未啟用、拒絕、錯誤、過期、明示無活動與實際零值分開。附 Collector 連結。 |

總 tokens = 輸入 + 輸出。快取讀取、寫入與推理屬子項。快取率 = 讀取 ÷ 輸入，未快取輸入扣除已知讀寫。缺欄不補值，延遲和各子項平均僅用已知數值。狀態列快照、重置、帳務和組織桶不進回應總計。

資料品質的 agy Status Line 指標使用 Prometheus 實際保留範圍。只計輸入 gauge 的抓取樣本，空白、unknown 和 unmapped 列為未辨識。這項比例可以檢查回呼及 Collector 映射，不能用於推斷回應次數。

Codex 依[訂閱窗口規則](CODEX-INSIGHTS.zh-TW.md)分段。每段取首末淨差，下降修正不逐筆累加。週額度 39→86，提前重置，再 0→1，兩段觀察為 47＋1＝48 個百分點，跨段缺口保留。只對齊段內首筆之後、末筆以內的回應。設對齊消耗 P、tokens T、回應 N，三個效率欄為 P×10⁶/T、P×100/N、T/P，分母為零留白。帳戶仍可能有其他活動，無法推定特定模型或工作階段實際扣額。耗盡推估需近期同窗口至少三個不同的單調讀值、跨度至少一小時，相鄰不超過六小時，線性推估落在重置前才顯示。其他供應商僅顯示明示快照，缺少分母證據時不推導重置或效率。

### 匿名摘要及同範圍對帳

~~~powershell
python3 scripts/toolkit.py local-history --mode core --store $env:HISTORY_STORE --key-file $key --a-from $aStart --a-to $aEnd --b-from $bStart --b-to $bEnd --a-filter tool=codex --b-filter tool=codex --summary $summary
~~~

摘要可各自重複 `--a-filter`、`--b-filter`，欄位為 tool、configured、effort、speed、role、conversation_kind、conversation_evidence。可分享 Markdown 包含結論、樣本、圖表、公式、限制與建議，移除餘額、金額、路徑與關聯鍵。仍有時段、設定和聚合用量，對外分享前請自行審閱。若只需對帳，使用 `--a-from`、`--a-to` 與 `--prometheus-port` 指定已核准的本機 Prometheus v3 查詢埠。每區間保存最近一次核對結果，與摘要篩選無關。差額為 increase 減該次本機 Codex 逐筆總量。scrapes、usable、series、resets 是覆蓋診斷，計數器重置與訂閱重置不同。遲到後需重跑該區間，勿跨來源相加。

## 來源接法與查證邊界

[合成 feed](../fixtures/history/mixed.jsonl) 是本機輸入契約範例。每行一個去識別物件，時間包含 UTC 時差或 epoch 秒，金額用明確單位。這是人工整理或可信上游轉換的格式，無法證明供應商已授權、實際回傳或某筆個人餘額。只匯入已去除對話、識別、憑證、路徑與原始結果的檔案。不要把原生輸出重導成 feed。可多次指定 `--feed`。

- **Codex** 只匯入簽章來源的回應及明確選用的窗口與額外 Credits。設定值不能證明實際模型或扣哪個池。方案費可另以 statement 登錄。原生與 API 使用量互不抵扣。
- **OpenAI 組織** 依 [Usage](https://developers.openai.com/api/reference/resources/admin/subresources/organization/subresources/usage/methods/completions) 與 [Costs](https://developers.openai.com/api/reference/resources/admin/subresources/organization/subresources/usage/methods/costs) 分開整理。每個不重疊桶提供 start_time、end_time、complete=true，可選 model。先合併全部分頁與私有維度。org_usage 每模型一列，輸入已含快取；org_cost 每模型與 token、non_token 或 unclassified 一列，amount 的 currency 限 usd。同一桶不要混用總計與明細。沒有可靠分類時只用 unclassified。
- **API 贈額** 依[官方贈額規則](https://help.openai.com/en/articles/20001626-api-credits-benefit-for-eligible-chatgpt-subscriptions)及實際核發、到期和抵扣紀錄輸入 statement。只看已連結組織。category 支援 grant、grant_balance、paid_balance、applied、cash、subscription、list_estimate、reported，各工具同類同時刻先彙成一筆。value 以 usd 表示，expires 僅用於核發或餘額。未提供的餘額、到期與現金支出保持未知。不依方案定價、API key 或估算 Credits 推算。
- **Antigravity** [模型選擇](https://antigravity.google/docs/models/)只提供設定證據。Hook 與 Status Line 維持活動和快照；[Headless](https://antigravity.google/docs/cli/headless/) 可在已授權的執行環境將單行 JSON 或 stream-json 管線直接交給 `local-history --agy-stdin`，搭配 mode、store、key-file。採接到 result 的時間，忽略 step_update，不落地文字。沒有可靠事件時間的歷史檔應先整理成 agy_result，提供 observed、call、configured 及最小 result。只看連續 num_turns 的累計差，包含 duration_seconds。缺前項、倒退或快取超過輸入時標示缺口或子項未知。Orchestrator 保留未知路由，經 agy 使用 Claude 仍屬 agy。
- **Google 額度** [usage 命令](https://antigravity.google/docs/cli/commands/usage/) 支援 JSON，未驗證各版本內部鍵名，請依實際分組轉成 agy_usage。分列 gemini、third_party，提供 unit（percent 或 count）、remaining、minutes、resets_at。若無法證實池，勿從設定模型猜測。API key 路徑沒有此方案窗口。
- **JetBrains** 依[方案與用量](https://www.jetbrains.com/help/ai-assistant/licensing-and-subscriptions.html)將 included、top_up 分開成 jetbrains 快照，unit 可為 ai_credits，必要時提供 expires。BYOK 只作執行來源。依 [Junie CLI](https://junie.jetbrains.com/docs/parameters.html) 的 JSON 或 json-stream 經可信轉換取安全終態、時間與設定。未證實安全 token 欄位，junie 只計活動。[Headless 文件](https://junie.jetbrains.com/docs/junie-headless.html)指出 log-prompt-usage 會保留提示，禁止啟用該選項或對應環境變數。
- **Claude Code** [原生 OTLP](https://code.claude.com/docs/en/monitoring-usage) 仍只走 Collector，沒有明示來源就不認列訂閱費或餘額。若另有可靠的逐回應增量，才可明確選用 claude_delta。usage.input 不含 cacheRead 或 cacheCreation，須各加一次，output 另計。禁止把累計 OTLP counter 當逐回應。reported_model 限有模型回報證據時填入。不要開啟提示、回應、原始 API body 或工具內容。
- **委派** 執行記錄必須有來源內穩定的本機不透明 call，agy 的同一累計序列使用相同值。只有可信啟動器已確認終態與原委派匹配，才可同時提供 caller=codex、linked=true。只輸入一次執行端，勿再提交呼叫端副本。沒有跨工具推測配對。其他可選欄位包括 status（success 或 error）、elapsed_ms、role、speed、effort、interface、pool。沒有來源的狀態可用 source、observed、state（disabled、unsupported、denied、error、no_activity）單獨表示。

## 驗收矩陣

| 範圍 | 可重現檢查 | 通過條件 |
|---|---|---|
| P0 映射 | 合成 Hook、Status Line 和三模式 Collector | Gemini 4 各家族、推理尾碼、Orchestrator、Claude Opus／Sonnet 正規化，任意字串降級 unknown，工具與模型供應商分列 |
| P1 歷史 | 重播、封存、寫入中、跨日、補讀與重啟前後執行 history_grafana_smoke | 合成總量 4200 tokens，不重複，較早區間仍有 12 筆到期事件，選定窗口 48 個百分點，缺口不灌入效率 |
| P2 來源 | 多輪、兩個額度池、組織使用／費用、贈額與現金、Junie | 無基準不加總；未知與零可辨識；API 及訂閱不相加；不收集提示 |
| P3 協作 | 明示關聯與未知來源、未啟用 Claude、A/B 與 Markdown | 一筆合成委派、其他保持未知；模型混用不估；兩段獨立對齊 47 與 1；摘要無餘額或鍵 |
| 營運 | 全模式 validate、unittest、隔離 smoke、Grafana 查詢與目視 | 核對時間、單位、過期、缺口及錯誤；另驗正式版本、真實來源、權限、容量、備份與保留需求 |

合成驗收只覆蓋本機格式、官方文件能支持的語意與測試環境。缺少可信的上游轉換時，維持未接入或未支援。未取得驗收成果，不能用延遲或 token 差異推論工作品質與生產力。
