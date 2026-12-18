# 隨手記帳 AI Agent

一個基於 **LangGraph** 與 **Gemini API** 開發的個人隨身記帳助理，透過 **LINE Bot** 以自然語言完成日常記帳、消費統計、分類預算管理與電子發票同步對獎。

本專案採用「外層 Router 分流 ＋ 雙專責子圖（記帳子圖 / 查詢子圖）」的階層式架構，結合 **Structured Output**、**ReAct 工具迴圈**與遠端**發票存摺 MCP**，並以 SQLite（搭配 `AsyncSqliteSaver`）完成多用戶帳務隔離、發票防重複寫入與對話記憶持久化，全非同步部署於 Railway 雲端。

---

## 系統架構圖

```mermaid
flowchart TD
    User(["使用者 (LINE Bot)"]) -->|"HTTPS POST /callback<br/>HMAC-SHA256 簽章驗證"| Webhook["FastAPI Webhook<br/>(line_webhook.py)"]
    Webhook -->|"讀寫 thread_id 狀態"| Checkpointer[("AsyncSqliteSaver<br/>對話記憶 Checkpointer<br/>(同 finance.db)")]
    Webhook -->|"await graph.ainvoke()"| Router

    subgraph HiveGraph ["LangGraph Hive 主圖 (graph.py)"]
        Router{"router_node<br/>檢視近 4 則對話<br/>Structured Output 分流"}

        Router -->|"record_expense<br/>手動記帳"| RecordNode["記帳子圖 (expense_app)<br/>record_expense_node<br/>• Structured Output 提取欄位<br/>• 回溯日曆錨點 + 日期防呆"]
        Router -->|"query_or_manage<br/>查帳 / 預算 / 發票"| QueryAgent["查詢子圖 (query_app)<br/>query_agent_node (ReAct)<br/>• 近 12 則滑動視窗<br/>• 保留完整 tool_calls 配對"]

        RecordNode -->|"品項或金額缺漏"| MissingEnd(["提示重新輸入完整資訊"])
        RecordNode -->|"資訊齊全：直接寫入<br/>附預算與超支 / 大額提醒"| InsertDB["insert_expense<br/>寫入 SQLite"]

        QueryAgent <-->|"Tool Calling<br/>(ToolNode 非同步執行)"| Tools["本地 @tool + 遠端 MCP<br/>• query_spending (區間查帳)<br/>• check_budget (精簡預算查詢)<br/>• update_budget (調整預算)<br/>• delete_expense (刪除帳目)<br/>• batch_record_invoices (批次防重複)<br/>• 發票存摺遠端 MCP (對獎 / 抓明細)"]
    end

    InsertDB <--> FinanceDB[("SQLite 帳務資料庫 (finance.db)<br/>• expenses (含 invoice_no 部分唯一索引)<br/>• budgets (user_id 分類月預算)")]
    Tools <--> FinanceDB
    Tools <-->|"Streamable HTTP<br/>(Bearer INVOS_API_KEY)"| InvosMCP(["發票存摺雲端 MCP Server"])

    InsertDB --> Reply(["純文字回覆 (濾除 **)"])
    QueryAgent --> Reply
    MissingEnd --> Reply
    Reply --> Webhook
    Webhook --> User
```

---

## 核心功能與工程設計

### 1. 主圖分流 ＋ 雙專責子圖架構（`graph.py`）

- **外層 Router 意圖判斷**：檢視近 4 則對話紀錄，利用 Gemini `with_structured_output` 強制輸出結構化意圖（`record_expense` 或 `query_or_manage`），將「單筆資料寫入」與「複合查詢／管理」職責分離。
- **記帳子圖（單節點固定流程）**：從使用者訊息結構化提取消費細項、金額、類別與日期，並驗證欄位完整性；資訊齊全即直接寫入資料庫，並即時附上本月剩餘預算與單筆大額／超支提醒，缺漏時則不寫入並提示重傳完整訊息。
- **查詢子圖（ReAct ＋ 本地／遠端混合工具）**：初始化建圖時以非同步方式透過 `MultiServerMCPClient` 載入外部「發票存摺」遠端 MCP 工具，與本地 5 支 `@tool`（`query_spending`、`check_budget`、`update_budget`、`delete_expense`、`batch_record_invoices`）整合進同一個 `ToolNode`。模型可依需求自主連續呼叫工具，支援查詢近一年（6 個期別）載具發票與中獎狀況、批次同步發票自動歸類入帳、區間統計、預算管理與刪帳；所有數字皆由 SQLite 聚合查詢產生，避免模型自行編造。

### 2. 日期防呆與結構化資訊提取

- **回溯日曆錨點（`build_calendar_hint`）**：動態生成「今天、過去 14 天星期對照、本月與上月邊界」注入 Prompt，將日期推算轉為查表任務。
- **二次程式驗證（`normalize_iso_date`）**：強制檢查日期格式並限制不可大於今天（嚴禁將記帳誤寫為未來日期）；同時支援**餐飲、交通、購物、娛樂、生活、其他**六大分類自動歸類。

### 3. 關鍵工程取捨與防重複設計

- **零摩擦記帳取捨（移除 `interrupt()`）**：早期版本曾實作 `interrupt()` 做多輪追問與大額／超支二次確認；但評估日常記帳場景後，一句話秒記的操作流暢度更重要，因此改為單節點直接入帳並附上超支警示文字，大幅精簡狀態管理。
- **發票號碼部分唯一索引（Partial Unique Index）**：在 `expenses` 表的 `(user_id, invoice_no)` 建立條件唯一索引（僅針對非空 `invoice_no` 生效），搭配 `INSERT OR IGNORE`，確保載具發票重複同步不會重複扣款，同時不影響手動記帳（`invoice_no` 為 `NULL`）。
- **全非同步管線（Async）**：配合遠端 HTTP MCP 工具的非同步呼叫介面，將 `query_agent_node`、主圖執行（`ainvoke`）與 `AsyncSqliteSaver` 全數打通為非同步，發揮 FastAPI 的網路 I/O 併發優勢。
- **對話滑動視窗防呆**：查詢子圖僅取近 12 則對話以節省 Token，並加上開頭訊息型別檢查，避免切片剛好切斷 `AIMessage(tool_calls)` 與 `ToolMessage` 配對而導致 API 報錯。

### 4. 多用戶資料隔離與 LINE Bot 整合（`init_db.py`、`line_webhook.py`）

- **多用戶隔離與安全性**：`expenses`、`budgets` 資料表皆以 `user_id` 隔離，工具函式統一由 `RunnableConfig` 讀取 `thread_id`（不讓 LLM 自行傳遞 `user_id`），避免跨用戶資料外洩；FastAPI `/callback` 實作 `HMAC-SHA256` 簽章驗證，並在送出前轉為純文字且移除 `**` 符號。
- **雲端持久化**：部署於 Railway 並掛載 Persistent Volume（透過 `DB_PATH` 指向 `/data/finance.db`），確保重新部署時帳務與對話檢查點不會遺失。

---

## 對話功能展示（實測範例）

- **一般記帳與即時提醒**：`午餐吃牛肉麵 180` → 自動歸類為「餐飲」並寫入今日日期，回覆本月剩餘預算。
- **大額／超支提醒**：`買新球鞋 3200` → 直接入帳，並於同一則訊息附上單筆超過 1,500 元警戒線或分類超支提醒。
- **缺漏防呆提示**：`剛買了一杯拿鐵` → 不寫入髒資料，提示重新輸入完整消費品項與金額。
- **相對日期記帳**：`上禮拜五搭高鐵 1490` → 依回溯日曆錨點換算為最近一個已過去的星期五並歸類為「交通」。
- **發票存摺 MCP 同步與對獎**：`我上一期發票中獎了嗎？`、`幫我把這個月的載具發票同步記帳`（重複同步會自動略過已存在發票）。
- **查帳、改預算與刪帳**：`查一下這週餐飲花了多少`、`查一下預算`、`把餐飲預算改成 6000`、`把剛剛那筆刪掉`。

---

## 實機截圖（可放 LINE 對話畫面，注意遮蔽個人發票與隱私資訊）

<!-- 將截圖放到 docs/ 資料夾後解除註解 -->
<!-- ![記帳與預算提醒](docs/demo-record.png) -->
<!-- ![載具發票同步與對獎](docs/demo-invoice.png) -->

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
