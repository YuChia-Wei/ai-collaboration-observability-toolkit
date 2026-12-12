# Codex 訂閱額度與模型用量效率

如需在 Grafana 查完整歷史、跨工具或獨立選取 A/B 區間，請依
[多工具歷史查詢](MULTI-TOOL-HISTORY.zh-TW.md)使用同一組 UID 的歷史模式。

適用於單一帳戶、私人工作站。讀取器不會替你切換帳戶，也無法分辨同方案的不同帳戶。不同帳戶應分開資料來源與監控堆疊。

## 按需查詢，不建立歷史庫

磁碟空間有限時，可從明確選取的 rollout 目錄直接製作報表。這個用法只需要 Python 3.11+ 標準函式庫。以下以 uv 使用已安裝的 Python，關閉下載與 Python 位元碼寫入，使用合成資料，不需 Docker、專案虛擬環境或常駐程序。

~~~powershell
uv run --offline --no-python-downloads --no-project --quiet python -B scripts/toolkit.py session-insights --source-root fixtures/session-conversations --start 2026-11-01 --end 2026-11-02 --conversation-kind attached
uv run --offline --no-python-downloads --no-project --quiet python -B scripts/toolkit.py session-insights --source-root fixtures/session-resets --include-account-usage --start 2026-10-09 --end 2026-10-11
~~~

- 也可以直接使用已安裝的 `python3 -B`。只有需要封存來源才重複指定 `--source-root`。請僅選擇核准的 rollout 目錄，勿選整個使用者目錄。
- 每次都會掃描所選目錄，去重後才按台北時間篩選。省略 `--key-file` 時，在記憶體產生單次金鑰，核對本次收集結果的簽章。預設只寫標準輸出，沒有可再次驗簽的 JSON。另指定 `--output` 才會儲存 Markdown，請存於來源目錄之外。
- 額度與重置需要 `--include-account-usage`。模型切換、側聊及選用的離線 `--threads-db` 均可沿用。預設不查 Prometheus、不送資料至 Collector，也不啟用任何排程。
- 這個選項用記憶體換取較少的檔案寫入，讀取量仍取決於所選來源。大型目錄須留意記憶體需求，來源消失後無法回查。需要保存可重現輸入時用下方簽章檔流程。

## 產生可重現的比較

可先閱讀[合成報表示例](../examples/session-insights.zh-TW.md)。要重現該例，將下方來源改成單一
`--source-root fixtures/session-insights`，並在兩道命令加上
`--rate-card config/session-usage/archives/openai-codex-credits-2026-12-12.json`。
使用 `--start 2026-10-09 --split-at 2026-10-10 --end 2026-10-11`，不需傳送任何資料。

下列 PowerShell 範例假設 `$reportDir` 已設為專案外、僅本人可存取的報表目錄。首次使用可依 [Session usage](SESSION-USAGE.md) 建立金鑰。保留原始簽章 JSON、相符的費率卡與時間參數即可離線重跑。金鑰應另行保護。

```powershell
$key = Join-Path $reportDir 'session-usage.key'
$json = Join-Path $reportDir 'usage.json'
$md = Join-Path $reportDir 'comparison.md'
$live = Join-Path $HOME '.codex\sessions'
$archive = Join-Path $HOME '.codex\archived_sessions'

# 只指定已授權的目錄。沒有封存資料時省略第二個 --source-root。
python3 scripts/toolkit.py session-usage --source-root $live --source-root $archive --include-account-usage --key-file $key --output $json

$comparison = @('session-insights', '--report', $json, '--key-file', $key,
    '--start', '2026-10-01', '--split-at', '2026-10-02T14:30:00',
    '--end', '2026-10-04', '--output', $md)
python3 scripts/toolkit.py @comparison
```

- 日期與未指定偏移量的時刻使用台北時間 UTC+8。帶偏移量的 ISO 時刻轉為台北時間。界線精確到秒，含起點、不含終點。切換時刻本身屬於後段。若只需單一期間，移除 `--split-at` 和對應時刻。
- `--report` 與 `--source-root` 互斥。讀檔時必須提供 `--key-file`，只接受一份未依 session 篩選、含所有角色的已驗簽 JSON。會重新驗證 schema、HMAC、費率卡、重複回應與觀測關聯。舊費率卡請兩步都指定同一 `--rate-card`。不要餵入合併後的公司資料或 CSV。
- 封存複本會去重。檔名與目錄日期不決定歸屬。舊匯出若漏掉子代理，請從 rollout 重新匯出，合併器無從還原未記錄的回應。
- 預設不查網路。省略 `--output` 會輸出 UTF-8 Markdown。省略 `--include-account-usage` 仍可比較 tokens，但無額度資料。另有 `--official-usage` 會連線至供應商，本流程不需要。
- 報表含使用量、時段、模型與 Credits 淨變化。分享前先審閱敏感程度，只分享核准的摘要。不要分享金鑰或簽章 JSON。

## 側邊對話候選

桌面觀察到的 `session_meta.payload.attached_thread=true` 是附屬候選訊號，未證實所有側聊都會留下此欄位。
只使用所屬執行緒的標頭。已選用來源可另提供一份獨立且完整的離線 SQLite 快照給
`session-usage --threads-db $snapshot`。此選項只核對選中執行緒在 `threads` 表是否有有效的
`attached_thread_parent_id`，不追查或輸出附屬對話所屬的母對話。不要提供執行中的資料庫或未合併 WAL 的副本。

| 分類 | 判讀 |
|---|---|
| `attached` | 直接附屬候選，證據為所屬標頭 `header`、快照 `threads` 或兩者 `both` |
| `attached_descendant` | 沿明示的子代理父鏈找到附屬候選，證據為 `parent`。同一母對話下的兄弟執行緒分開計 |
| `regular` | 明示 false 的非子代理，或可追溯至該類的子代理 |
| `unknown` | 未提供訊號、欄位格式錯誤、父鏈不足、循環或矛盾。空的資料庫父欄不證明一般對話 |

原有角色維持獨立。自動審核回應仍是審核角色。子代理本身的 false 不能排除它是側聊的衍生用量。
同一執行緒跨模型、推理強度或時段時只在全期分類計一次，明細的執行緒數不能直接相加。
快取率以快取讀取總數除以輸入總數，分母為零時留白。四類回應合計等於原始去重總量。

~~~powershell
python3 scripts/toolkit.py session-usage --source-root fixtures/session-conversations --key-file $key --output (Join-Path $reportDir 'synthetic.json')
python3 scripts/toolkit.py session-insights --report (Join-Path $reportDir 'synthetic.json') --key-file $key --start 2026-11-01 --end 2026-11-02 --conversation-kind attached_descendant
~~~

`--conversation-kind` 只篩選「側邊對話候選與衍生用量」明細，省略即列出全部。
全期分類、額度、模型比較、Prometheus 對帳與選用發布的範圍不變。合成案例全期 600 tokens，
直接附屬 2 個執行緒共 300，衍生 100，一般與未知各 100。沒有被收集到的短命對話無法估量。
若只有舊簽章而沒有原始資料，仍能驗簽及比較總量，缺少證據的分類保留未知。

## 選用 Grafana

Evaluation 可在本機 `.env` 設定 `EVALUATION_GRAFANA=insights`，讓一般啟動指令自動帶入輕量儀表板。若改用歷史模式，請先改回 `standard`，避免重複佈建相同 UID。

只在私人 Core 或 Evaluation 使用。可在 Grafana 匯入
[訂閱額度](../config/grafana/insights/codex-quota.json) 和
[模型用量效率](../config/grafana/insights/codex-efficiency.json)，使用既有 UID 為 `prometheus` 的資料來源。
也可在下次建立環境時把 `-f compose.insights.yaml` 加到原有 Compose 檔案清單最後。此選項只調整 Grafana 掛載，不新增埠或常駐讀取器。後續管理該環境應沿用相同檔案清單。

```powershell
# 先檢查組態，不啟動或重建服務。Evaluation 需在 insights 前加入 -f compose.evaluation.yaml。
docker compose -f compose.yaml -f compose.insights.yaml config --quiet

# 確認目標為個人堆疊後，一次送出已彙總的 gauges。Evaluation 將 core 改為 evaluation。
python3 scripts/toolkit.py @comparison --publish-local core --collector-port 4318
```

每次要更新資料，重新執行匯出與送出。Grafana 自動更新只重查 Prometheus。
`--collector-port` 預設 4318，固定使用 127.0.0.1 的 OTLP HTTP。模式名稱是操作員指定的目標，不會偵測或切換堆疊。Corporate 的 Collector 直接丟棄整個指標族。若環境覆寫了 Collector 設定或版本，先確認實際掛載的政策與專案一致。成功送出只表示 Collector 接收，請待抓取後再看 Grafana。

### 如何解讀

- **訂閱窗口**以匯出檔中最新的有效觀測為準，與比較期間分開。primary、secondary 是來源欄位，任一欄都可能是週窗口。依實際分鐘數與 Unix 重置時刻顯示。剩餘為 100 減已用。觀測超過一小時、窗口到期或缺值時隱藏相應現值，不猜測已重置為零。
- **快照品質**以觀測時刻排序。同一時刻相同內容只採用一次，衝突則留缺口。無時間戳或格式有誤的快照計入診斷。新批次若比最近 24 小時看過的觀測更舊，顯示延遲匯入並隱藏目前數值。只保留一個匯入來源，避免不同帳戶交替寫入。
- **耗盡時間**用最近 24 小時內同方案、同長度、同重置時刻且用量不下降的連續樣本。至少三個不同讀數，跨度至少一小時，樣本間隔至多六小時。估計時刻為末次觀測加上剩餘百分點除以期間平均每秒增幅。只顯示仍在未來且早於重置的結果。速率改變、四捨五入與並行工作都會影響推估。
- **額外 Credits**只取最新有限餘額。每日淨變化是台北同日、同一已知方案的末筆餘額減首筆，至少兩筆且不能缺值。跨日間隔不算入，正值可能是加值。每日圖以匯入日為 d0，最多回顧七日。訂閱百分點、餘額、公開費率估算 Credits 與 API USD 是不同量。
- **模型效率**的起迄與切換點取自命令列。Grafana 查詢時間終點決定查看哪批結果，最新批次最多回看 24 小時。選單可篩選設定模型、強度、速度及角色。計算以輸入加輸出為準，快取和推理已包含其中。自動審核也保留觀測用量。混用、路由不明與缺少檢查點都需保留在結論中。
- **週額度**只用 10,080 分鐘窗口。先按下節規則切段。效率分子 Δpp 只累計有可對齊 tokens 的有效段，分母是每段首快照後到末快照為止的 T 個 tokens 和 N 筆回應。三個指標為 Δpp × 1,000,000 ÷ T、Δpp × 100 ÷ N、T ÷ Δpp。分母為零則不顯示。額度僅供整段觀察，不跟著模型選單篩選。即使只有一種設定，也可能存在其他裝置或並行使用。

## 訂閱窗口與重置事件

沿用上述選用流程，不需額外旗標。從同一份已驗簽檔案重建歷史，不寫入另一份逐筆事件資料庫。請保留涵蓋比較範圍的 rollout。若舊檔沒有可用次數，只能顯示未知。每次報表依指定期間內的觀測計算，未推測第一筆之前或最後一筆之後的使用量。

| 判定 | 所需證據 |
|---|---|
| 排定週期到期 | 已知方案與窗口長度一致，兩筆觀測跨過舊預定時刻，新預定時刻已推進且仍有效 |
| 提前重置 | 後一筆仍早於原到期時刻，用量下降，預定時刻明顯推進，且新預定時刻減窗口長度落在兩次觀測之間（容許秒級誤差） |
| 方案變更 | 已知方案不同。保留兩邊各自的區段，停止計算跨方案總額 |
| 證據不足 | 缺值、同時衝突、窗口長度變動、排程回退、過期、未確認的排程改變或觀測間隔達整個窗口等情形。保留中斷，不增加重置數 |

以實際分鐘數對應窗口，容許欄位位置改變。排程漂移容忍值取 60 秒與窗口十分之一的較小值，這是本工具的保守判讀規則。相同窗口只看首末淨變化。例如 39 → 44 → 41 → 45 為 6 pp。負淨值及單筆區段不估算。晚到的舊週期資料無法把新週期倒回去。若資料提供者省略中間快照且兩端無異常，仍可能無法辨識中途事件。

### 跨日範例（合成）

可直接閱讀[重置事件範例報表](../examples/session-resets.zh-TW.md)。重現時使用上方相同的金鑰流程及封存費率卡，
來源改成 `--source-root fixtures/session-resets`，並指定 `--start 2026-10-09 --end 2026-10-11`，省略切換點。

| 台北時間 | 週額度已用 | 觀測結果 |
|---|---:|---|
| 第一天 22 時 | 39% | 舊窗口起始樣本 |
| 第一天 23 時 | 86% | 舊窗口觀測消耗 47 pp |
| 第二天 0 時 | 0% | 原週期尚未到期，預定時刻已推進，新週期起點與觀測區間相符 |
| 第二天 1 時 | 1% | 新窗口觀測消耗 1 pp |

整段推定一次提前重置，可觀測消耗為 **47 + 1 = 48 pp**。23 時至午夜是缺口，不能把午夜當成精確發生時刻，也不能把缺口中回應加入效率分母。若某一段沒有可對齊的回應，該段只保留在觀測消耗。每日列只計同日觀測，橫跨午夜或模型切換點的事件在完整期間列一次，無法指定落在哪一邊。日內欄位與期間欄位不可再次加總。

**贈送可用次數**只讀取快照明示的 `availableCount` 或 `available_count`，不計算明細筆數。次數減少、餘額下降及已用百分比歸零，都不能證明兌換、官方自動重置或付費。目前的讀取來源沒有可驗證的重置原因，因此一律顯示「未知」。此流程不會兌換或購買任何項目。

Grafana「訂閱重置」顯示選取期間的全窗口分類筆數、週窗口重置數、觀測 pp、目前可用次數與批次匯入時間。不同長度的窗口分列。**時間軸以真實前後快照時刻畫出可能發生的區間**，下方另列精確觀測時刻。色帶解析度受 Grafana 步長影響。儀表板僅顯示最新批次最近八筆異動，e0 最新。查看較早異動時，請讓圖表範圍同時包括觀測時間與匯入時間，並將查詢終點設在匯入後 24 小時內。完整紀錄與證據在本機 Markdown。重複送出同一批只更新當次觀測，不累加歷史匯入數。

## 同期對帳

本節的 Prometheus `resets` 計算計數器下降次數，與前節的訂閱重置分開。

若已啟用 `compose.debug.yaml` 的本機 Prometheus 查詢埠，可加上以下選項。這是唯讀查詢，無需為離線報表開啟後端連接埠。

```powershell
python3 scripts/toolkit.py @comparison --prometheus-port 9090
```

對每段分別在終點前 1 ms 查詢 v3 Codex 非重疊計量類別，排除工具包標準 fixture 命名空間。這讓 Prometheus 左開右閉的區間與逐筆左閉右開的整秒界線對齊。報表記錄選擇器、各序列先算 `increase` 再合計的結果、`resets`、可算與觀測序列數、每序列最少／最多樣本、按 30 秒規則估算的樣本數，以及 Collector 抓取成功數／觀測數。沒有可用樣本時保留缺值。若需重現線上數字，請在資料留存期內保存當次報表。

**合成對帳例**。168 秒內的四筆增量為 100、100、10、70，共 280。隔離測試中 17 次抓取成功，五個規則樣本依序為 100、200、200、10、80。可見一次下降，校正後樣本間增量為 180，樣本首尾相隔 120 秒。這次外推到 168 秒得到 252，與逐筆相差 −28。第一個樣本前已經有用量，外推也影響結果。這個差額不能當成重置損失或其他時段的修正係數。

兩個來源不可相加。實際環境還要比較保留期、時鐘、缺抓、短命序列、遲到資料、舊版規則、其他機器及未選取的封存目錄。完整抓取不保證完整逐筆資料，反之亦然。見[資料契約](DATA-CONTRACT.md)及[隱私邊界](PRIVACY.md)。
