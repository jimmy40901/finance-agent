import os
import sqlite3

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.getenv("DB_PATH") or os.path.join(BASE_DIR, "finance.db")

DEFAULT_BUDGETS = {
    "餐飲": 8000,
    "交通": 2000,
    "購物": 3000,
    "娛樂": 2000,
    "生活": 3500,
    "其他": 2000,
}


def init_db() -> None:
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    try:
        # 1. 消費明細表（依 user_id 隔離帳目，invoice_no 記錄載具發票號碼）
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS expenses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                item TEXT NOT NULL,
                amount INTEGER NOT NULL,
                category TEXT NOT NULL,
                spend_date TEXT NOT NULL,
                invoice_no TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

        # 相容舊版資料庫：若原本沒有 invoice_no 欄位則自動補上
        cols = [row[1] for row in conn.execute("PRAGMA table_info(expenses)").fetchall()]
        if "invoice_no" not in cols:
            conn.execute("ALTER TABLE expenses ADD COLUMN invoice_no TEXT")

        # 部分唯一索引：同一用戶的相同發票號碼不可重複寫入；手動記帳(NULL)不受限制
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_expenses_user_invoice
            ON expenses (user_id, invoice_no)
            WHERE invoice_no IS NOT NULL AND invoice_no != ''
            """
        )

        # 2. 各用戶的分類每月預算上限表
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS budgets (
                user_id TEXT NOT NULL,
                category TEXT NOT NULL,
                monthly_limit INTEGER NOT NULL,
                PRIMARY KEY (user_id, category)
            )
            """
        )
        conn.commit()
    finally:
        conn.close()


def ensure_user_budgets(conn: sqlite3.Connection, user_id: str) -> None:
    """確保指定用戶已建立預設的六大分類預算"""
    conn.executemany(
        "INSERT OR IGNORE INTO budgets (user_id, category, monthly_limit) VALUES (?, ?, ?)",
        [(user_id, cat, limit) for cat, limit in DEFAULT_BUDGETS.items()],
    )
    conn.commit()


if __name__ == "__main__":
    init_db()
    print("帳務資料庫初始化與升級完成：", DB_PATH)