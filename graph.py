import os
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Literal

from dotenv import load_dotenv
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_mcp_adapters.client import MultiServerMCPClient
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode, tools_condition
from pydantic import BaseModel, Field

from init_db import DB_PATH, ensure_user_budgets, init_db

load_dotenv()
init_db()

llm = ChatGoogleGenerativeAI(
    model="gemini-3.5-flash-lite",
    google_api_key=os.getenv("GEMINI_API_KEY"),
)

# ====================================================
# 區塊 1：共用的資料庫寫入、預算檢查與回溯日曆邏輯
# ====================================================

TAIPEI = timezone(timedelta(hours=8))
WEEKDAYS = ["禮拜一", "禮拜二", "禮拜三", "禮拜四", "禮拜五", "禮拜六", "禮拜天"]
VALID_CATEGORIES = ["餐飲", "交通", "購物", "娛樂", "生活", "其他"]
HIGH_SPEND_THRESHOLD = 1500
INVOS_MCP_URL = "https://mdata-mcp.invos.com.tw/invoice/mcp"


def _get_user_id(config: RunnableConfig | None) -> str:
    if config and isinstance(config, dict):
        return str(config.get("configurable", {}).get("thread_id") or "default_user")
    return "default_user"

#列出今天，過去14天的日期、星期以及本月和上月的時間範圍
def build_calendar_hint(past_days: int = 14) -> str:
    today = datetime.now(TAIPEI).date()
    first_of_this_month = today.replace(day=1)
    last_of_prev_month = first_of_this_month - timedelta(days=1)
    first_of_prev_month = last_of_prev_month.replace(day=1)

    past_cal = [
        f"{(today - timedelta(days=i)).isoformat()}({WEEKDAYS[(today - timedelta(days=i)).weekday()]})"
        for i in range(past_days)
    ]

    return (
        f"今天：{past_cal[0]}｜本月範圍：{first_of_this_month} ~ {today}｜"
        f"上月範圍：{first_of_prev_month} ~ {last_of_prev_month}\n"
        f"過去兩週對照：{'、'.join(past_cal)}\n"
        f"換算規則：記帳與查帳一律「往過去推算」，若只說星期幾或幾號，請對應今天或最近一個已過去的日期，嚴禁輸出未來日期。"
    )

#檢查並統一修正LLM漏掉的日期格式，或使用者輸入錯誤的日期格式)
#應用在提取發票日期以及記帳日期(沒補0，2026-1-1會被放在2026-01-31後面)
def normalize_iso_date(date_str: str) -> str:
    raw = (date_str or "").strip()
    if not raw:
        return ""
    try:
        today = datetime.now(TAIPEI).date()
        target = datetime.strptime(raw[:10], "%Y-%m-%d").date()
        #補0
        return target.isoformat() if target <= today else ""
    except ValueError:
        return ""


def get_category_budget_status(
    user_id: str, category: str, date_str: str
) -> tuple[int, int]:
    month_prefix = date_str[:7]
    conn = sqlite3.connect(DB_PATH)
    try:
        ensure_user_budgets(conn, user_id)
        b_row = conn.execute(
            "SELECT monthly_limit FROM budgets WHERE user_id = ? AND category = ?",
            (user_id, category),
        ).fetchone()
        limit_amt = b_row[0] if b_row else 0

        s_row = conn.execute(
            """SELECT COALESCE(SUM(amount), 0) FROM expenses
               WHERE user_id = ? AND category = ? AND spend_date LIKE ?""",
            (user_id, category, f"{month_prefix}%"),
        ).fetchone()
        spent_amt = s_row[0] if s_row else 0
        return spent_amt, limit_amt
    finally:
        conn.close()


def insert_expense(
    user_id: str, item: str, amount: int, category: str, spend_date: str
) -> int:
    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.execute(
            """INSERT INTO expenses (user_id, item, amount, category, spend_date)
               VALUES (?, ?, ?, ?, ?)""",
            (user_id, item, amount, category, spend_date),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


# ====================================================
# 區塊 2：工具函式 Query Tools
# ====================================================

@tool
def query_spending(
    category: str = "",
    start_date: str = "",
    end_date: str = "",
    config: RunnableConfig = None,
) -> str:
    """查詢指定日期區間與消費分類的花費總額與明細。
    參數 category 可填：餐飲、交通、購物、娛樂、生活、其他（留空代表查詢全部分類）。
    參數 start_date 與 end_date 格式為 YYYY-MM-DD（留空預設查詢本月至今）。
    """
    user_id = _get_user_id(config)
    today = datetime.now(TAIPEI).date()
    if not start_date:
        start_date = today.replace(day=1).isoformat()
    if not end_date:
        end_date = today.isoformat()

    conditions = ["user_id = ?", "spend_date >= ?", "spend_date <= ?"]
    params: list = [user_id, start_date, end_date]

    if category.strip():
        conditions.append("category = ?")
        params.append(category.strip())

    where_sql = " AND ".join(conditions)
    conn = sqlite3.connect(DB_PATH)
    try:
        total_row = conn.execute(
            f"SELECT COALESCE(SUM(amount), 0), COUNT(*) FROM expenses WHERE {where_sql}",
            tuple(params),
        ).fetchone()
        total_amount, count = total_row[0], total_row[1]

        if count == 0:
            cat_label = f"「{category}」" if category else "所有分類"
            return f"{start_date} 至 {end_date} 期間，{cat_label}沒有任何消費紀錄。"

        rows = conn.execute(
            f"""SELECT id, spend_date, category, item, amount, invoice_no
                FROM expenses WHERE {where_sql}
                ORDER BY spend_date DESC, id DESC LIMIT 15""",
            tuple(params),
        ).fetchall()
    finally:
        conn.close()

    details = "\n".join(
        f"- #{eid} | {d} [{cat}] {item}：{amt} 元" + (f" (發票 {inv})" if inv else "")
        for eid, d, cat, item, amt, inv in rows
    )
    cat_label = f"「{category}」" if category else "全部分類"
    return (
        f"{start_date} 至 {end_date} {cat_label}共 {count} 筆消費，總金額 {total_amount} 元。\n"
        f"最近明細：\n{details}"
    )


@tool
def check_budget(category: str = "", config: RunnableConfig = None) -> str:
    """查詢本月各分類（或指定單一分類）的已花費金額與剩餘預算額度。
    參數 category 可填：餐飲、交通、購物、娛樂、生活、其他（留空代表查詢所有分類總覽）。
    """
    user_id = _get_user_id(config)
    month_prefix = datetime.now(TAIPEI).strftime("%Y-%m")
    conn = sqlite3.connect(DB_PATH)
    try:
        ensure_user_budgets(conn, user_id)

        if category.strip():
            cat = category.strip()
            b_row = conn.execute(
                "SELECT monthly_limit FROM budgets WHERE user_id = ? AND category = ?",
                (user_id, cat),
            ).fetchone()
            if not b_row:
                return f"找不到「{cat}」的預算設定。"
            spent = conn.execute(
                """SELECT COALESCE(SUM(amount), 0) FROM expenses
                   WHERE user_id = ? AND category = ? AND spend_date LIKE ?""",
                (user_id, cat, f"{month_prefix}%"),
            ).fetchone()[0]
            limit_amt = b_row[0]
            return f"- {cat}：已花 {spent} ，剩餘 {limit_amt - spent} 元"

        budgets = conn.execute(
            "SELECT category, monthly_limit FROM budgets WHERE user_id = ?",
            (user_id,),
        ).fetchall()
        lines = []
        total_limit = 0
        total_spent = 0
        for cat, limit_amt in budgets:
            spent = conn.execute(
                """SELECT COALESCE(SUM(amount), 0) FROM expenses
                   WHERE user_id = ? AND category = ? AND spend_date LIKE ?""",
                (user_id, cat, f"{month_prefix}%"),
            ).fetchone()[0]
            total_limit += limit_amt
            total_spent += spent
            lines.append(f"- {cat}：已花 {spent} ，剩餘 {limit_amt - spent} 元")
    finally:
        conn.close()

    return (
        f"【{month_prefix} 月度預算總覽】\n"
        + "\n".join(lines)
        + f"\n總計：已花 {total_spent} ，剩餘 {total_limit - total_spent} 元"
    )


@tool
def update_budget(
    category: str, monthly_limit: int, config: RunnableConfig = None
) -> str:
    """修改指定消費分類的每月預算上限金額。
    參數 category 必須是：餐飲、交通、購物、娛樂、生活、其他 之一。
    參數 monthly_limit 為新的每月預算金額（正整數，單位元）。
    """
    user_id = _get_user_id(config)
    cat = (category or "").strip()
    if cat not in VALID_CATEGORIES:
        return f"無法設定「{cat}」，分類只能是：{'、'.join(VALID_CATEGORIES)}。"
    if monthly_limit < 0:
        return "預算金額不能小於 0 元。"

    month_prefix = datetime.now(TAIPEI).strftime("%Y-%m")
    new_limit = int(monthly_limit)
    conn = sqlite3.connect(DB_PATH)
    try:
        ensure_user_budgets(conn, user_id)
        conn.execute(
            "UPDATE budgets SET monthly_limit = ? WHERE user_id = ? AND category = ?",
            (new_limit, user_id, cat),
        )
        spent = conn.execute(
            """SELECT COALESCE(SUM(amount), 0) FROM expenses
               WHERE user_id = ? AND category = ? AND spend_date LIKE ?""",
            (user_id, cat, f"{month_prefix}%"),
        ).fetchone()[0]
        conn.commit()
    finally:
        conn.close()

    return (
        f"已將「{cat}」的每月預算上限更新為 {new_limit} 元。"
        f"本月目前已花費 {spent} 元，剩餘預算 {new_limit - spent} 元。"
    )


@tool
def delete_expense(expense_id: int = 0, config: RunnableConfig = None) -> str:
    """刪除一筆錯誤或重複的消費紀錄。
    參數 expense_id：要刪除的帳目編號；若使用者說「刪掉剛剛那筆」且未指定編號，請填 0（自動刪除最新一筆）。
    """
    user_id = _get_user_id(config)
    conn = sqlite3.connect(DB_PATH)
    try:
        if expense_id > 0:
            row = conn.execute(
                """SELECT id, spend_date, category, item, amount FROM expenses
                   WHERE id = ? AND user_id = ?""",
                (expense_id, user_id),
            ).fetchone()
            if not row:
                return f"找不到編號 #{expense_id} 的帳目紀錄。"
        else:
            row = conn.execute(
                """SELECT id, spend_date, category, item, amount FROM expenses
                   WHERE user_id = ? ORDER BY id DESC LIMIT 1""",
                (user_id,),
            ).fetchone()
            if not row:
                return "目前沒有任何帳目紀錄可以刪除。"

        eid, spend_date, category, item, amount = row
        conn.execute(
            "DELETE FROM expenses WHERE id = ? AND user_id = ?", (eid, user_id)
        )
        conn.commit()
        return f"已刪除帳目 #{eid}：{spend_date} [{category}] {item} {amount} 元。"
    finally:
        conn.close()


class InvoiceRecordItem(BaseModel):
    invoice_no: str = Field(description="電子發票號碼，例如 AB12345678")
    item: str = Field(description="店家名稱與購買品項摘要")
    amount: int = Field(description="發票總金額（正整數，單位元）")
    category: Literal["餐飲", "交通", "購物", "娛樂", "生活", "其他"] = Field(
        description="根據店家或品項判斷的消費分類"
    )
    spend_date: str = Field(description="發票開立日期，格式為 YYYY-MM-DD")


@tool
def batch_record_invoices(
    invoices: list[InvoiceRecordItem], config: RunnableConfig = None) -> str:
    """將從發票存摺 MCP 查詢到的電子發票批次匯入記帳資料庫（會自動依發票號碼排除已匯入過的重複發票）。
    參數 invoices：發票清單，每筆必須包含 invoice_no、item、amount、category、spend_date。
    """
    user_id = _get_user_id(config)
    if not invoices:
        return "沒有可匯入的發票資料。"

    inserted_lines = []
    skipped_count = 0
    total_added_amount = 0

    conn = sqlite3.connect(DB_PATH)
    try:
        ensure_user_budgets(conn, user_id)
        for raw in invoices:
            inv = raw.model_dump() if hasattr(raw, "model_dump") else dict(raw)
            inv_no = str(inv.get("invoice_no") or "").strip().upper()
            item = str(inv.get("item") or "載具消費").strip()
            amount = max(0, int(inv.get("amount") or 0))
            cat = str(inv.get("category") or "其他").strip()
            if cat not in VALID_CATEGORIES:
                cat = "其他"
            spend_date = normalize_iso_date(str(inv.get("spend_date") or ""))
            if not inv_no or amount <= 0 or not spend_date:
                continue

            cur = conn.execute(
                """INSERT OR IGNORE INTO expenses
                   (user_id, item, amount, category, spend_date, invoice_no)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (user_id, item, amount, cat, spend_date, inv_no),
            )
            if cur.rowcount == 1:
                total_added_amount += amount
                inserted_lines.append(
                    f"- {spend_date} [{cat}] {item} {amount} 元（{inv_no}）"
                )
            else:
                skipped_count += 1
        conn.commit()
    finally:
        conn.close()

    if not inserted_lines:
        return f"本次查詢到的發票均已匯入過（略過 {skipped_count} 筆重複發票），沒有新增紀錄。"

    return (
        f"已完成載具發票同步：成功新增 {len(inserted_lines)} 筆（共 {total_added_amount} 元）"
        + (f"，略過 {skipped_count} 筆已存在發票" if skipped_count else "")
        + "。\n新增明細：\n"
        + "\n".join(inserted_lines)
    )


LOCAL_QUERY_TOOLS = [
    query_spending,
    check_budget,
    update_budget,
    delete_expense,
    batch_record_invoices,
]


async def _load_invos_mcp_tools() -> list:
    """連線發票存摺遠端 MCP Server（Streamable HTTP）取得唯讀發票工具"""
    invos_key = os.getenv("INVOS_API_KEY", "").strip()
    if not invos_key:
        return []
    try:
        client = MultiServerMCPClient(
            {
                "invos": {
                    "transport": "http",
                    "url": INVOS_MCP_URL,
                    "headers": {"Authorization": f"Bearer {invos_key}"},
                }
            }
        )
        tools = await client.get_tools()
        print(f"已載入發票存摺MCP工具（{len(tools)} 個）：{[t.name for t in tools]}")
        return tools
    except Exception as e:
        print("發票存摺MCP連線失敗：", type(e).__name__, e)
        return []


# ====================================================
# 區塊 3：查詢子圖 Query Agent
# ====================================================

class QueryState(MessagesState):
    user_id: str


def _build_query_app(extra_mcp_tools: list):
    all_tools = LOCAL_QUERY_TOOLS + extra_mcp_tools
    llm_with_tools = llm.bind_tools(all_tools)

    async def query_agent_node(state: QueryState) -> dict:
        sys_prompt = (
            "你是使用者的個人隨身記帳與載具發票助理，語氣簡潔務實。\n"
            f"{build_calendar_hint()}\n"
            "請善用工具查詢消費明細、月度預算、刪除錯帳，或透過發票存摺 MCP 查詢載具發票與中獎狀況：\n"
            "- 若使用者問「這週」、「上個月」或「昨天」的花費，請根據上方日期邊界換算為 YYYY-MM-DD 傳入 query_spending。\n"
            "- 若使用者要查詢載具發票、對獎，或「同步／匯入載具發票記帳」，請先呼叫發票 MCP 工具確認目前期別並列出該期發票（若有多頁請務必翻完所有分頁），再依使用者需求回答中獎結果，或整理分類後呼叫 batch_record_invoices 批次寫入。\n"
            "- 若使用者說「剛剛那筆打錯了，幫我刪掉」，請呼叫 delete_expense(expense_id=0)。\n"
            "- 查詢預算時，請嚴格依照「- 分類：已花 X ，剩餘 Y 元」的精簡格式列出，不要額外顯示「/ 預算 XXX 元」。\n"
            "- 回覆請一律使用純文字，不要使用 ** 等任何 Markdown 粗體符號；只根據工具查詢到的真實數字作答，不要自行編造。"
        )
        sys_msg = SystemMessage(content=sys_prompt)

        #初始先預設抓12則，一直往後砍直到第一則是HumanMessage為止。若都沒有HumanMessage則抓最後一則HumanMessage
        recent_messages = state["messages"][-12:]
        while recent_messages and not isinstance(recent_messages[0], HumanMessage):
            recent_messages = recent_messages[1:]
        #避免使用發票mcp工具一直循環超過12則訊息，若都沒有HumanMessage則抓最後一則HumanMessage
        if not recent_messages:
            for i in range(len(state["messages"]) - 1, -1, -1):
                if isinstance(state["messages"][i], HumanMessage):
                    recent_messages = state["messages"][i:]
                    break

        response = await llm_with_tools.ainvoke([sys_msg] + recent_messages)
        return {"messages": [response]}

    query_builder = StateGraph(QueryState)
    query_builder.add_node("agent", query_agent_node)
    query_builder.add_node("tools", ToolNode(all_tools))
    query_builder.add_edge(START, "agent")
    query_builder.add_conditional_edges("agent", tools_condition)
    query_builder.add_edge("tools", "agent")
    return query_builder.compile()


# ====================================================
# 區塊 4：記帳子圖 Expense Agent
# ====================================================

class ExpenseState(MessagesState):
    user_id: str


class ExpenseExtraction(BaseModel):
    item: str = Field(
        default="",
        description="消費品項名稱，例如：牛肉麵、高鐵票、拿鐵、球鞋；未提到則留空",
    )
    amount: int = Field(
        default=0,
        description="消費金額（正整數，單位元）；未提到金額則填 0",
    )
    category: Literal["餐飲", "交通", "購物", "娛樂", "生活", "其他", ""] = Field(
        default="",
        description="根據品項自動判斷消費分類（吃喝歸餐飲、車票加油歸交通、網購服飾歸購物、電影遊戲歸娛樂、日用品水電歸生活）；無法判斷則留空",
    )
    date: str = Field(
        default="",
        description="根據過去日期對照表換算消費日期為 YYYY-MM-DD（一律取今天或最近一個已過去的日期，不可填未來日期）；未提日期則留空",
    )


structured_expense_llm = llm.with_structured_output(ExpenseExtraction)


def record_expense_node(state: ExpenseState, config: RunnableConfig = None) -> dict:
    #提取消費資訊後直接寫入資料庫
    user_id = state.get("user_id") or _get_user_id(config)
    user_text = state["messages"][-1].content

    prompt = f"{build_calendar_hint()}\n\n請從使用者的話中提取記帳資訊：{user_text}"
    info = structured_expense_llm.invoke(prompt)

    item = (info.item or "").strip()
    amount = max(0, int(info.amount or 0))
    category = info.category or "其他"
    spend_date = normalize_iso_date(info.date) or datetime.now(TAIPEI).date().isoformat()

    if not item or amount <= 0:
        return {
            "messages": [
                AIMessage(content="請輸入完整的消費品項與金額喔！例如：午餐牛肉麵 180")
            ]
        }

    spent_so_far, monthly_limit = get_category_budget_status(user_id, category, spend_date)
    new_total = spent_so_far + amount
    expense_id = insert_expense(user_id, item, amount, category, spend_date)

    lines = [f"已記帳（#{expense_id}）：{spend_date}｜[{category}] {item} {amount} 元"]
    if monthly_limit > 0:
        remain = monthly_limit - new_total
        if remain >= 0:
            lines.append(f"本月「{category}」剩餘預算：{remain} 元")
        else:
            lines.append(f"提醒：本月「{category}」已超支 {abs(remain)} 元")
    if amount >= HIGH_SPEND_THRESHOLD:
        lines.append(f"提醒：單筆金額達 {amount} 元（超過單筆額度 {HIGH_SPEND_THRESHOLD} 元）")

    return {"messages": [AIMessage(content="\n".join(lines))]}


expense_builder = StateGraph(ExpenseState)
expense_builder.add_node("record_expense", record_expense_node)
expense_builder.add_edge(START, "record_expense")
expense_builder.add_edge("record_expense", END)
expense_app = expense_builder.compile()


# ====================================================
# 區塊 5： Hive主圖 (Router + Expense Agent + Query Agent)
# ====================================================

class HiveState(MessagesState):
    user_id: str
    intent: str


class RouteDecision(BaseModel):
    intent: Literal["record_expense", "query_or_manage"] = Field(
        description=(
            "使用者正在手動紀錄單筆新消費（例如：午餐牛肉麵180、昨天買書450、記一筆計程車200）選 record_expense；"
            "查詢花費統計、檢查或修改預算、刪除錯帳、查詢發票中獎、同步匯入載具發票、或一般打招呼選 query_or_manage"
        )
    )


structured_router_llm = llm.with_structured_output(RouteDecision)


def router_node(state: HiveState) -> dict:
    history = "\n".join(
        f"{'用戶' if isinstance(m, HumanMessage) else '助理'}：{m.content}"
        for m in state["messages"][-4:]
    )
    decision = structured_router_llm.invoke(
        f"根據以下近期對話，判斷使用者最新一句話的意圖：\n{history}"
    )
    return {"intent": decision.intent}


def route_decision(state: HiveState) -> Literal["expense_agent", "query_agent"]:
    return "expense_agent" if state["intent"] == "record_expense" else "query_agent"


async def create_hive_graph(checkpointer=None):
    """非同步編譯主圖，自動載入發票存摺遠端 MCP 工具並掛載進 query_agent"""
    mcp_tools = await _load_invos_mcp_tools()
    query_app = _build_query_app(mcp_tools)

    hive_builder = StateGraph(HiveState)
    hive_builder.add_node("router", router_node)
    hive_builder.add_node("query_agent", query_app)
    hive_builder.add_node("expense_agent", expense_app)

    hive_builder.add_edge(START, "router")
    hive_builder.add_conditional_edges("router", route_decision)
    hive_builder.add_edge("query_agent", END)
    hive_builder.add_edge("expense_agent", END)

    return hive_builder.compile(checkpointer=checkpointer)