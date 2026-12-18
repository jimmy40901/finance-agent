# 隨手記帳 AI Agent

一個基於 **LangGraph** 與 **Gemini API** 開發的個人隨身記帳助理，透過 **LINE Bot** 以自然語言完成日常記帳、消費統計、分類預算管理與電子發票同步對獎。

本專案採用「外層 Router 分流 ＋ 雙專責子圖（記帳子圖 / 查詢子圖）」的階層式架構，結合 **Structured Output**、**ReAct 工具迴圈**與遠端**發票存摺 MCP**，並以 SQLite（搭配 `AsyncSqliteSaver`）分開保存各使用者的帳目、防止發票重複寫入與保存對話紀錄，全非同步部署於 Railway 雲端。

---

## 系統架構圖

```mermaid
flowchart TD
    User(["使用者 (LINE Bot)"]) -->|"HTTPS POST /callback<br/>HMAC-SHA256 簽章驗證"| Webhook["FastAPI Webhook<br/>(line_webhook.py)"]
    Webhook -->|"讀寫 thread_id 狀態"| Checkpointer[("AsyncSqliteSaver<br/>對話記憶 Checkpointer<br/>(同 finance.db)")]
    Webhook -->|"await graph.ainvoke()"| Router

    subgraph HiveGraph ["LangGraph Hive 主圖 (graph.py)"]
        Router{"router_node<br/>檢視近 4 則對話<br/>結構化輸出意圖"}

        Router -->|"record_expense<br/>手動記帳"| RecordNode["記帳子圖 (expense_app)<br/>record_expense_node<br/>• Structured Output 提取欄位<br/>• 相對日期對照轉換"]
        Router -->|"query_or_manage<br/>查帳 / 預算 / 發票"| QueryAgent["查詢子圖 (query_app)<br/>query_agent_node (ReAct)<br/>• 取最近 12 則對話訊息"]

        RecordNode -->|"品項或金額缺漏"| MissingEnd(["提示重新輸入完整資訊"])
        RecordNode -->|"資訊齊全：直接寫入"| InsertDB["insert_expense<br/>寫入 SQLite"]

        QueryAgent <-->|"Tool Calling<br/>(ToolNode 非同步執行)"| Tools["本地 @tool + 遠端 MCP<br/>• query_spending (區間查帳)<br/>• check_budget (月份預算查詢)<br/>• update_budget (調整預算)<br/>• delete_expense (刪除帳目)<br/>• batch_record_invoices (發票同步記帳)<br/>• 發票存摺遠端 MCP (對獎 / 抓明細)"]
    end

    InsertDB <--> FinanceDB[("SQLite 帳務資料庫 (finance.db)<br/>• expenses (依 invoice_no 防重複寫入)<br/>• budgets (user_id 分類月預算)")]
    Tools <--> FinanceDB
    Tools <-->|"Streamable HTTP<br/>(Bearer INVOS_API_KEY)"| InvosMCP(["發票存摺雲端 MCP Server"])

    InsertDB --> Reply(["純文字回覆"])
    QueryAgent --> Reply
    MissingEnd --> Reply
    Reply --> Webhook
    Webhook --> User
```

---

## 核心功能與工程設計

### 1. 主圖分流 ＋ 雙專責子圖架構（`graph.py`）

- **外層 Router 意圖判斷**：檢視近 4 則對話紀錄，利用 Gemini `with_structured_output` 強制輸出結構化意圖（`record_expense` 或 `query_or_manage`），將「單筆資料寫入」與「查詢／管理」分流處理。
- **記帳子圖（單一節點）**：從使用者訊息結構化提取消費細項、金額、類別與日期，並驗證欄位完整性；資訊齊全即直接寫入資料庫，並即時附上本月剩餘預算。若單筆金額較大或超過預算，會在記帳結束時同步輸出提醒；缺漏時則不寫入並提示重傳完整訊息。
- **查詢子圖（ReAct ＋ 本地／遠端工具）**：初始化建圖時以非同步方式透過 `MultiServerMCPClient` 載入外部「發票存摺」遠端 MCP 工具，與本地 5 支 `@tool`（`query_spending`、`check_budget`、`update_budget`、`delete_expense`、`batch_record_invoices`）整合進同一個 `ToolNode`。模型可依需求自主連續呼叫工具，支援查詢近一年（6 個期別）載具發票與中獎狀況、發票批次同步記帳、可自訂區間統計花費開銷、編輯預算與刪帳；所有數字皆由 SQLite 查詢產生，避免模型自行編造。

### 2. 標準化日期格式與結構化資訊提取

- **相對日期對照（`build_calendar_hint`）**：根據當天日期動態生成「今天、過去 14 天星期對照、本月與上月確切的日期範圍」注入 Prompt，方便 Agent 對照。
- **日期格式統一（`normalize_iso_date`）**：確保日期格式統一且未超出合理範圍（避免將開銷紀錄在未來的日期）；同時支援**餐飲、交通、購物、娛樂、生活、其他**六大分類。

### 3. 設計取捨與實作細節

- **讓記帳更直接**：早期版本曾實作 `interrupt()`，若有超出預算或較大額的花費，會觸發追問（例如：這筆花費已超過預算 XXXX，您確定要記帳嗎？），讓使用者重新輸入的同時評估這個花費是否值得；但評估日常記帳場景後，覺得這樣的設計將記帳過度複雜化，因此改為單一節點直接入帳並附上相對應的警示文字。
- **預防發票重複匯入**：每筆帳目在 `expenses` 表都會有 `(user_id, invoice_no)` 兩個欄位的資料，`invoice_no` 存取電子發票號碼。系統會透過資料庫唯一規則同時比對 `user_id` 和 `invoice_no`（搭配 `INSERT OR IGNORE`），確保同一使用者的同一張發票不會重複匯入。手動輸入帳目的 `invoice_no` 為 `NULL`，不受此機制限制。
- **非同步處理（Async）**：配合遠端發票 MCP 採非同步呼叫，將查詢節點、主圖執行（`ainvoke`）與對話紀錄（`AsyncSqliteSaver`）一起改為非同步，避免等待外部回覆時卡住其他訊息。
- **對話長度裁切**：查詢子圖只留近 12 則對話來省 Token，裁切後會確認從使用者訊息開始，避免剛好切斷工具呼叫紀錄而報錯。

### 4. 資料保存與 LINE Bot 整合（`init_db.py`、`line_webhook.py`）

- **多用戶資料存取與安全性**：`expenses`、`budgets` 資料表都依 `user_id` 分開存取；工具會直接從系統設定（`RunnableConfig`）讀取 `thread_id`，使用時不會存取到別人的資料和帳目紀錄。
- **雲端資料保存**：部署在 Railway 並接上獨立的儲存空間（Volume，將 `DB_PATH` 指向 `/data/finance.db`），確保每次更新程式重新部署時，帳目和對話紀錄都還完整保存。

---

## 功能實測

- **大額／超支提醒**：`買外套 2200` → 直接入帳，並於同一則訊息附上單筆超過 1,500 元的提醒。
- **相對日期記帳**：`上禮拜五吃拉麵240` → 依相對日期換算為最近一個已過去的星期五並歸類為「餐飲」。
- **缺漏提示**：`剛買了一杯拿鐵` → 判定資料缺漏，提示重新輸入完整消費品項與金額。
- **發票存摺 MCP 同步與對獎**：`我上一期發票中獎了嗎？`、`幫我把這個月的載具發票同步記帳`（重複同步會自動略過已存在發票）。

![記帳與預算提醒](docs/demo-record.jpg)
![載具發票同步與對獎](docs/demo-invoice.jpg)

---

## 專案檔案結構

```text
├── graph.py           # LangGraph 主圖與雙子圖、Structured Output、本地工具與遠端 MCP 整合
├── init_db.py         # SQLite 資料表、invoice_no 部分唯一索引與預設六大分類預算初始化
├── line_webhook.py    # FastAPI Webhook、HMAC-SHA256 驗章、AsyncSqliteSaver 與純文字過濾
├── requirements.txt   # 專案相依套件清單
└── finance.db         # SQLite 資料庫檔案（執行後自動建立，雲端部署指向 Volume 路徑）
```

---

## 快速啟動與環境設定

### 1. 安裝相依套件

```bash
pip install -r requirements.txt
```

### 2. 設定環境變數

在專案根目錄建立 `.env` 檔案（雲端部署則於 Railway Variables 設定）：

```env
GEMINI_API_KEY=你的_Gemini_API_Key
LINE_CHANNEL_ACCESS_TOKEN=你的_LINE_Channel_Access_Token
LINE_CHANNEL_SECRET=你的_LINE_Channel_Secret
INVOS_API_KEY=你的_發票存摺唯讀金鑰_inv_開頭
DB_PATH=./finance.db
```

### 3. 初始化資料庫並啟動服務

```bash
python init_db.py
uvicorn line_webhook:app --host 0.0.0.0 --port 8000
```

啟動後，透過 Railway 公開網址（或本機 ngrok）將 `/callback` 路徑填入 LINE Developers Console 的 Webhook URL 即可開始使用。
