# 隨手記帳AI Agent

一個基於 **LangGraph** 與 **Gemini API** 開發的個人隨身記帳小幫手，支援透過 **LINE Bot** 記帳、查詢消費明細與控管每月分類預算。

本專案採用「外層 Router 分流 ＋ 雙專責子圖（記帳子圖 / 查帳子圖）」的階層式架構，並透過 SQLite 保存帳目、預算與對話檢查點（Checkpointer），確保多輪追問與重啟後狀態完整保存。

---

## 系統架構圖

```mermaid
flowchart TD
    User(["使用者 (LINE Bot)"]) -->|HTTPS POST /callback<br/>HMAC-SHA256 簽章驗證| Webhook["FastAPI Webhook<br/>(line_webhook.py)"]
    Webhook -->|讀取 / 恢復 thread_id 狀態| Checkpointer[("SQLite Checkpointer<br/>對話與 interrupt 狀態")]
    Webhook --> Router

    subgraph HiveGraph ["LangGraph Hive 主圖 (graph.py)"]
        Router{"Router Node<br/>(Structured Output 意圖分流)"}
        
        Router -->|record_expense<br/>紀錄消費| Collect["記帳子圖：節點 1<br/>collect_expense_info<br/>(Structured Output + 過去兩週日曆錨點)"]
        Router -->|query_or_manage<br/>查帳 /  刪帳| QueryAgent["查帳子圖：ReAct Agent<br/>query_agent_node<br/>(保留最近 10 則對話滑動視窗)"]

        %% 記帳子圖流程
        Collect -->|缺品項或金額| Interrupt1[["interrupt() 原地追問<br/>(支援隨時輸入「取消」中斷)"]]
        Interrupt1 -.->|使用者回覆補充| Collect
        Collect -->|欄位齊全| CheckRecord["記帳子圖：節點 2<br/>check_and_record_expense"]
        
        CheckRecord -->|單筆 >= 1500 元<br/>或超出該分類月預算| Interrupt2[["interrupt() 超支 / 大額煞車確認"]]
        Interrupt2 -.->|回覆「確認」| InsertDB["寫入消費紀錄"]
        Interrupt2 -.->|回覆「取消」| CancelEnd(["取消記帳並結束"])
        CheckRecord -->|金額與預算正常| InsertDB

        %% 查帳子圖流程
        QueryAgent <-->|Tool Calling| Tools["原生 @tool 工具集<br/>• query_spending (區間與分類查帳)<br/>• check_budget (月度預算總覽)<br/>• update_budget (修改分類上限)<br/>• delete_expense (刪除錯誤帳目)"]
    end

    InsertDB <--> FinanceDB[("SQLite 帳務資料庫<br/>(finance.db)<br/>• expenses 消費明細表<br/>• budgets 分類預算表")]
    Tools <--> FinanceDB

    InsertDB --> Reply(["回傳記帳結果與剩餘預算"])
    QueryAgent --> Reply
    CancelEnd --> Reply
    Reply --> Webhook
    Webhook --> User
```

---

## 核心功能與工程設計

### 1. 主圖分流 ＋ 雙專責子圖架構（`graph.py`）
* **外層 Router 意圖判斷**：利用 Gemini `with_structured_output` 強制輸出結構化意圖（`record_expense` 或 `query_or_manage`），將「資料寫入」與「資料查詢」分離。
* **記帳子圖**：紀錄消費細項、缺漏追問與超支提醒。
* **查帳子圖（ReAct ＋ Tool Calling）**：掛載 `query_spending`、`check_budget`、`update_budget`、`delete_expense` 四支工具，所有統計數字皆由 SQLite 聚合查詢產生，避免模型自行計算或編造金額。

### 2. 日期推算與結構化資訊提取
* **相對日期對照（`build_calendar_hint`）**：動態生成「今天、過去 14 天星期對照表、本月與上月起訖邊界」注入 Prompt，並透過 `normalize_iso_date()` 驗證日期正確性，將各種日期格式（如「上禮拜五」、「昨天」）標準化(YYYY-MM-DD)。
* **自動分類**：支援**餐飲、交通、購物、娛樂、生活、其他**六大分類，依品項語意自動歸類，可依個人需求增減。

### 3. `interrupt()` 中斷機制
* **缺漏資訊追問**：當使用者只輸入「買午餐」或「花 150 元」時，系統透過 LangGraph `interrupt()` 暫停執行並追問缺少的品項或金額，中途輸入「取消」即可隨時終止流程。
* **大額與超支確認**：寫入資料庫前即時比對該分類當月累積花費；若單筆金額達 **1,500 元**以上，或記下後將超出該分類每月預算上限，會觸發二次確認提醒，確認後才正式入帳，且花費之金額上限也可自行調整。

### 4. 多用戶資料隔離與 LINE Bot 整合（`init_db.py`、`line_webhook.py`）
* **多用戶帳務隔離**：所有資料表（`expenses`、`budgets`）與 LangGraph `SqliteSaver` 皆以 LINE `user_id` 作為隔離鍵（`thread_id`），確保不同使用者的帳目、預算設定與中斷恢復狀態互不干擾。
* **安全性與相容性處理**：FastAPI `/callback` 端點實作 `HMAC-SHA256` 簽章驗證，並針對 Gemini 回傳的多區塊內容格式進行安全純文字轉換，避免 LINE Messaging API 發生格式錯誤。

---

## 專案檔案結構

```text
├── graph.py           # LangGraph 主圖與雙子圖定義、Structured Output 解析、@tool 工具集
├── init_db.py         # SQLite 資料庫與預設六大分類預算初始化
├── line_webhook.py    # FastAPI Webhook 伺服器、LINE 簽章驗證與 interrupt() 狀態恢復
├── line_users.py      # LINE 使用者名稱對應資料表操作
└── finance.db         # SQLite 資料庫檔案（執行後自動建立）
```

---

## 快速啟動與環境設定

### 1. 安裝相依套件
```bash
pip install fastapi uvicorn httpx python-dotenv pydantic langchain-core langchain-google-genai langgraph langgraph-checkpoint-sqlite
```

### 2. 設定環境變數
在專案根目錄建立 `.env` 檔案並填入以下金鑰：
```env
GEMINI_API_KEY=你的_Gemini_API_Key
LINE_CHANNEL_ACCESS_TOKEN=你的_LINE_Channel_Access_Token
LINE_CHANNEL_SECRET=你的_LINE_Channel_Secret
DB_PATH=./finance.db
```

### 3. 初始化資料庫並啟動服務
```bash
python init_db.py
uvicorn line_webhook:app --host 0.0.0.0 --port 8000
```
啟動後，透過 ngrok 或雲端平台將公開網址的 `/callback` 路徑填入 LINE Developers Console 的 Webhook URL 即可開始使用。

---

## 對話功能展示（測試範例）

* **一般記帳**：`午餐吃牛肉麵 180` $\rightarrow$ 自動歸類為「餐飲」並寫入今日日期，回報本月餐飲剩餘預算。
* **相對日期記帳**：`上禮拜五搭高鐵 1490` $\rightarrow$ 自動換算為最近一個已過去的星期五日期並歸類為「交通」。
* **缺漏資訊追問**：`剛買了一杯拿鐵` $\rightarrow$ 系統暫停追問金額 $\rightarrow$ 回覆 `120` $\rightarrow$ 自動補齊並完成記帳。
* **超支提醒**：`買新球鞋 3200` $\rightarrow$ 觸發單筆超過 1,500 元與購物預算超支警告，回覆「確認」才寫入資料庫。
* **查帳與刪帳**：`查一下這週餐飲花了多少`、`把剛剛那筆刪掉`、`把餐飲預算改成 6000`。
