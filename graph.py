import os
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Literal

from dotenv import load_dotenv
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from langchain_google_genai import ChatGoogleGenerativeAI
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode, tools_condition
from langgraph.types import interrupt
from pydantic import BaseModel, Field

from init_db import DB_PATH, DEFAULT_BUDGETS, ensure_user_budgets, init_db

load_dotenv()
init_db()

llm = ChatGoogleGenerativeAI(
    model="gemini-3.5-flash-lite",
    google_api_key=os.getenv("GEMINI_API_KEY"),
)

# ====================================================
# 區塊 1：共用的資料庫操作與回溯日曆業務邏輯
# ====================================================

TAIPEI = timezone(timedelta(hours=8))
WEEKDAYS = ["禮拜一", "禮拜二", "禮拜三", "禮拜四", "禮拜五", "禮拜六", "禮拜天"]
VALID_CATEGORIES = list(DEFAULT_BUDGETS.keys())
HIGH_SPEND_THRESHOLD = 1500  # 單筆超過此金額觸發衝動消費煞車確認
CANCEL_WORDS = ("取消", "不要", "算了", "不用", "放棄", "否")


def _is_cancel(text: str) -> bool:
    clean = (text or "").strip()
    return any(word in clean for word in CANCEL_WORDS)


def _get_user_id(config: RunnableConfig | None) -> str:
    if config and "configurable" in config:
        return config["configurable"].get("thread_id") or "default_user"
    return "default_user"


def build_calendar_hint(past_days: int = 14) -> str:
    """專為記帳設計的回溯日曆錨點：只提供今天、過去兩週與本月/上月邊界"""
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


def normalize_iso_date(date_str: str) -> str:
    """驗證日期合法性，並確保記帳日期不會超過今天"""
    raw = (date_str or "").strip()
    if not raw:
        return ""
    try:
        today = datetime.now(TAIPEI).date()
        target = datetime.strptime(raw, "%Y-%m-%d").date()
        return target.isoformat() if target <= today else ""
    except ValueError:
        return ""


def get_category_budget_status(
    user_id: str, category: str, date_str: str
) -> tuple[int, int]:
    """回傳指定用戶該分類的 (本月已花費金額, 本月預算上限)"""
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
# 區塊 2：原生 @tool 工具定義 + 查帳與預算管理 ReAct 子圖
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
        total_amount, count = conn.execute(
            f"SELECT COALESCE(SUM(amount), 0), COUNT(*) FROM expenses WHERE {where_sql}",
            tuple(params),
        ).fetchone()

        if count == 0:
            cat_label = f"「{category}」" if category else "所有分類"
            return f"{start_date} 至 {end_date} 期間，{cat_label}沒有任何消費紀錄。"

        rows = conn.execute(
            f"""SELECT id, spend_date, category, item, amount
                FROM expenses WHERE {where_sql}
                ORDER BY spend_date DESC, id DESC LIMIT 10""",
            tuple(params),
        ).fetchall()
    finally:
        conn.close()

    details = "\n".join(
        f"- #{eid} | {d} [{cat}] {item}：{amt} 元"
        for eid, d, cat, item, amt in rows
    )
    cat_label = f"「{category}」" if category else "全部分類"
    return (
        f"{start_date} 至 {end_date} {cat_label}共 {count} 筆消費，總金額 {total_amount} 元。\n"
        f"最近明細：\n{details}"
    )


@tool
def check_budget(category: str = "", config: RunnableConfig = None) -> str:
    """查詢本月各分類（或指定單一分類）的預算上限、已花費金額與剩餘額度。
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
                return f"找不到「{cat}」的預算設定（可用分類：{'、'.join(VALID_CATEGORIES)}）。"
            spent = conn.execute(
                """SELECT COALESCE(SUM(amount), 0) FROM expenses
                   WHERE user_id = ? AND category = ? AND spend_date LIKE ?""",
                (user_id, cat, f"{month_prefix}%"),
            ).fetchone()[0]
            limit_amt = b_row[0]
            return f"本月「{cat}」預算 {limit_amt} 元，已花費 {spent} 元，剩餘 {limit_amt - spent} 元。"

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
            lines.append(
                f"- {cat}：已花 {spent} / 預算 {limit_amt} 元（剩 {limit_amt - spent} 元）"
            )
    finally:
        conn.close()

    return (
        f"【{month_prefix} 月度預算總覽】\n"
        + "\n".join(lines)
        + f"\n總計：已花 {total_spent} / 總預算 {total_limit} 元（剩餘 {total_limit - total_spent} 元）"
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
    參數 expense_id：要刪除的帳目編號（例如 12）；若使用者說「刪掉剛剛那筆」且未指定編號，請填 0（自動刪除最新一筆）。
    """
    user_id = _get_user_id(config)
    conn = sqlite3.connect(DB_PATH)
    try:
        if expense_id > 0:
            row = conn.execute(
                """SELECT id, spend_date, category, item, amount FROM expenses
                   WHERE user_id = ? AND id = ?""",
                (user_id, expense_id),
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
            "DELETE FROM expenses WHERE user_id = ? AND id = ?", (user_id, eid)
        )
        conn.commit()
        return f"已刪除帳目 #{eid}：{spend_date} [{category}] {item} {amount} 元。"
    finally:
        conn.close()


query_tools = [query_spending, check_budget, update_budget, delete_expense]
llm_with_tools = llm.bind_tools(query_tools)


class QueryState(MessagesState):
    user_id: str


def query_agent_node(state: QueryState) -> dict:
    sys_prompt = (
        "你是使用者的個人隨身記帳助理，語氣簡潔務實。\n"
        f"{build_calendar_hint()}\n"
        "請善用工具查詢消費明細、檢查或修改月度預算，或在記錯帳時協助刪除。\n"
        "- 若使用者問「這週」、「上個月」或「昨天」的花費，請根據上方日期邊界與對照表換算為 YYYY-MM-DD 傳入 query_spending。\n"
        "- 若使用者說「剛剛那筆打錯了，幫我刪掉」，請呼叫 delete_expense(expense_id=0) 刪除最新一筆；若指定特定品項，可先查明細取得編號後再刪除。\n"
        "- 回答時只根據工具查詢到的真實數字，不要自行編造。"
    )
    sys_msg = SystemMessage(content=sys_prompt)

    # 截取最近 10 則訊息，並確保開頭一定是 HumanMessage，避免切斷 tool_call 配對
    recent_messages = state["messages"][-10:]
    while recent_messages and not isinstance(recent_messages[0], HumanMessage):
        recent_messages = recent_messages[1:]
    if not recent_messages:
        for i in range(len(state["messages"]) - 1, -1, -1):
            if isinstance(state["messages"][i], HumanMessage):
                recent_messages = state["messages"][i:]
                break

    response = llm_with_tools.invoke([sys_msg] + recent_messages)
    return {"messages": [response]}


query_builder = StateGraph(QueryState)
query_builder.add_node("agent", query_agent_node)
query_builder.add_node("tools", ToolNode(query_tools))
query_builder.add_edge(START, "agent")
query_builder.add_conditional_edges("agent", tools_condition)
query_builder.add_edge("tools", "agent")
query_app = query_builder.compile()


# ====================================================
# 區塊 3：隨手記帳與超支煞車子圖（Structured Output + interrupt()）
# ====================================================

class ExpenseState(MessagesState):
    user_id: str
    item: str
    amount: int
    category: str
    spend_date: str
    cancelled: bool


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


def extract_expense_llm(text: str) -> dict:
    prompt = f"{build_calendar_hint()}\n\n請從使用者的話中提取記帳資訊：{text}"
    info = structured_expense_llm.invoke(prompt)
    return {
        "item": (info.item or "").strip(),
        "amount": max(0, int(info.amount or 0)),
        "category": info.category,
        "date": normalize_iso_date(info.date),
    }


def collect_expense_info(state: ExpenseState) -> dict:
    """節點 1：提取品項、金額、分類與日期；缺品項或金額時以 interrupt() 原地追問（支援隨時取消）"""
    info = extract_expense_llm(state["messages"][-1].content)
    today_iso = datetime.now(TAIPEI).date().isoformat()

    item = info["item"] or state.get("item", "")
    amount = info["amount"] or state.get("amount", 0)
    category = info["category"] or state.get("category", "") or "其他"
    spend_date = info["date"] or state.get("spend_date", "") or today_iso

    while not item:
        prompt_msg = (
            f"這筆 {amount} 元是買了什麼品項呢？（若不想記帳可回覆「取消」）"
            if amount > 0
            else "請問這筆消費買了什麼、金額多少呢？（若不想記帳可回覆「取消」）"
        )
        reply = str(interrupt(prompt_msg))
        if _is_cancel(reply):
            return {
                "messages": [AIMessage(content="已取消這筆記帳。")],
                "item": "",
                "amount": 0,
                "category": "",
                "spend_date": "",
                "cancelled": True,
            }
        retry = extract_expense_llm(reply)
        item = retry["item"]
        if retry["amount"] > 0:
            amount = retry["amount"]
        if retry["category"]:
            category = retry["category"]
        if retry["date"]:
            spend_date = retry["date"]

    while amount <= 0:
        reply = str(
            interrupt(f"好的，「{item}」花了多少錢呢？（請輸入金額，或回覆「取消」）")
        )
        if _is_cancel(reply):
            return {
                "messages": [AIMessage(content="已取消這筆記帳。")],
                "item": "",
                "amount": 0,
                "category": "",
                "spend_date": "",
                "cancelled": True,
            }
        retry = extract_expense_llm(reply)
        amount = retry["amount"]
        if retry["category"] and category == "其他":
            category = retry["category"]

    return {
        "item": item,
        "amount": amount,
        "category": category,
        "spend_date": spend_date,
        "cancelled": False,
    }


def after_collect(state: ExpenseState) -> Literal["check_and_record", "__end__"]:
    return END if state.get("cancelled") else "check_and_record"


def check_and_record_expense(state: ExpenseState) -> dict:
    """節點 2：檢查單筆大額或月預算超標（觸發煞車確認），通過後寫入資料庫"""
    user_id = (state.get("user_id") or "default_user").strip()
    item = state["item"]
    amount = state["amount"]
    category = state["category"]
    spend_date = state["spend_date"]

    spent_so_far, monthly_limit = get_category_budget_status(
        user_id, category, spend_date
    )
    new_total = spent_so_far + amount

    warnings = []
    if amount >= HIGH_SPEND_THRESHOLD:
        warnings.append(
            f"單筆金額達 {amount} 元（超過 {HIGH_SPEND_THRESHOLD} 元）"
        )
    if monthly_limit > 0 and new_total > monthly_limit:
        warnings.append(
            f"記下後本月「{category}」累積將達 {new_total} 元，超出預算上限 {monthly_limit} 元"
        )

    # 若觸發大額或超支警示 -> 原地暫停要求二次確認
    if warnings:
        alert_text = "、".join(warnings)
        decision = str(
            interrupt(
                f"消費提醒：{alert_text}。\n"
                f"確定要記下「{spend_date} [{category}] {item} {amount} 元」嗎？（回覆「確認」記帳，或回覆「取消」）"
            )
        ).strip()

        if _is_cancel(decision):
            return {
                "messages": [
                    AIMessage(
                        content=f"已取消這筆「{item} {amount} 元」的記帳，幫你守住荷包囉！"
                    )
                ],
                "item": "",
                "amount": 0,
                "category": "",
                "spend_date": "",
                "cancelled": False,
            }

    expense_id = insert_expense(user_id, item, amount, category, spend_date)
    remain_info = ""
    if monthly_limit > 0:
        remain = monthly_limit - new_total
        remain_info = (
            f"\n本月「{category}」剩餘預算：{remain} 元"
            if remain >= 0
            else f"\n本月「{category}」已超支 {abs(remain)} 元"
        )

    msg = f"已記帳（#{expense_id}）：{spend_date}｜[{category}] {item} {amount} 元{remain_info}"
    return {
        "messages": [AIMessage(content=msg)],
        "item": "",
        "amount": 0,
        "category": "",
        "spend_date": "",
        "cancelled": False,
    }


expense_builder = StateGraph(ExpenseState)
expense_builder.add_node("collect_info", collect_expense_info)
expense_builder.add_node("check_and_record", check_and_record_expense)
expense_builder.add_edge(START, "collect_info")
expense_builder.add_conditional_edges("collect_info", after_collect)
expense_builder.add_edge("check_and_record", END)
expense_app = expense_builder.compile()


# ====================================================
# 區塊 4：最外層 Hive 主圖（Structured Output Router + 子圖掛載）
# ====================================================

class HiveState(MessagesState):
    user_id: str
    intent: str
    item: str
    amount: int
    category: str
    spend_date: str
    cancelled: bool


class RouteDecision(BaseModel):
    intent: Literal["record_expense", "query_or_manage"] = Field(
        description=(
            "使用者正在紀錄一筆消費或花費（例如：午餐牛肉麵180、昨天買書450、記一筆計程車200）選 record_expense；"
            "查詢花費統計、檢查或修改月預算、刪除記錯的帳目、或一般打招呼選 query_or_manage"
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


hive_builder = StateGraph(HiveState)
hive_builder.add_node("router", router_node)
hive_builder.add_node("query_agent", query_app)
hive_builder.add_node("expense_agent", expense_app)

hive_builder.add_edge(START, "router")
hive_builder.add_conditional_edges("router", route_decision)
hive_builder.add_edge("query_agent", END)
hive_builder.add_edge("expense_agent", END)

graph = hive_builder.compile()