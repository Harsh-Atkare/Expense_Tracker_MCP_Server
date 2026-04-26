"""
EXPENSE TRACKER MCP SERVER v2
FastMCP v3 | SQLite backend

New in v2:
  1. Lendings table — track money given to friends, deduct/add on return
  2. UPI (generic) instead of PhonePe
  3. No hardcoded banks — user sets up their own accounts with setup_first_account()
  4. Multi-account same bank support + nickname + alias resolution
  5. Auto-create unknown categories/sub-categories on the fly
  6. payment_method field on transactions (upi/debit_card/net_banking/cash/credit_card)
  7. UPI deep link generator
"""

import sqlite3
import csv
import datetime as dt
from pathlib import Path
from typing import Optional
from contextlib import contextmanager
from fastmcp import FastMCP

# ─────────────────────────────────────────────
# Server
# ─────────────────────────────────────────────
mcp = FastMCP(
    name="Expense Tracker",
    instructions="""
    You are a personal finance assistant with full access to the user's expense database.

    IMPORTANT RULES:
    - Always use ₹ (INR) for amounts.
    - When a user mentions an account, resolve it by nickname OR bank name (fuzzy match).
    - If no account exists yet, call setup_first_account() and guide the user through setup.
    - If a category/sub-category is not found, auto-create it using get_or_create_category().
    - For payment_method: infer from context — "paid via UPI" → upi, "swiped card" → debit_card,
      "net banking" → net_banking, "cash" → cash, "credit card" → credit_card.
    - Always confirm before deleting or making irreversible changes.
    - When user says "gave money to [friend]", use lend_money(). When friend returns, use record_repayment().
    """,
)

DB_PATH = str(Path(__file__).parent / "expenses.db")


# ─────────────────────────────────────────────
# DB helpers
# ─────────────────────────────────────────────
@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with get_db() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS accounts (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                bank_name       TEXT NOT NULL,
                nickname        TEXT,
                display_name    TEXT NOT NULL,
                account_type    TEXT NOT NULL CHECK(account_type IN
                                ('savings','current','cash','credit_card','wallet','upi')),
                balance         REAL    DEFAULT 0,
                currency        TEXT    DEFAULT 'INR',
                is_default      INTEGER DEFAULT 0,
                upi_id          TEXT,
                created_at      TEXT    DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS categories (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                name      TEXT NOT NULL UNIQUE,
                parent_id INTEGER REFERENCES categories(id),
                icon      TEXT DEFAULT '📦'
            );

            CREATE TABLE IF NOT EXISTS transactions (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                type            TEXT NOT NULL CHECK(type IN ('expense','income','transfer')),
                amount          REAL NOT NULL CHECK(amount > 0),
                category_id     INTEGER REFERENCES categories(id),
                account_id      INTEGER NOT NULL REFERENCES accounts(id),
                to_account_id   INTEGER REFERENCES accounts(id),
                payment_method  TEXT DEFAULT 'cash'
                                CHECK(payment_method IN
                                ('cash','upi','debit_card','credit_card','net_banking','other')),
                description     TEXT,
                note            TEXT,
                date            TEXT NOT NULL DEFAULT (date('now')),
                is_recurring    INTEGER DEFAULT 0,
                recurring_freq  TEXT CHECK(recurring_freq IN ('daily','weekly','monthly','yearly',NULL)),
                tags            TEXT,
                created_at      TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS budgets (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                category_id INTEGER REFERENCES categories(id),
                amount      REAL NOT NULL,
                period      TEXT NOT NULL CHECK(period IN ('monthly','weekly','yearly')),
                start_date  TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS savings_goals (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                name          TEXT NOT NULL,
                target_amount REAL NOT NULL,
                saved_amount  REAL DEFAULT 0,
                deadline      TEXT,
                note          TEXT,
                created_at    TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS loans (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                name          TEXT NOT NULL,
                principal     REAL NOT NULL,
                remaining     REAL NOT NULL,
                emi_amount    REAL,
                interest_rate REAL,
                due_day       INTEGER,
                lender        TEXT,
                note          TEXT,
                created_at    TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS subscriptions (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                name          TEXT NOT NULL,
                amount        REAL NOT NULL,
                billing_cycle TEXT NOT NULL CHECK(billing_cycle IN ('monthly','yearly','weekly')),
                next_due      TEXT NOT NULL,
                category_id   INTEGER REFERENCES categories(id),
                note          TEXT
            );

            CREATE TABLE IF NOT EXISTS lendings (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                person_name    TEXT NOT NULL,
                total_lent     REAL NOT NULL DEFAULT 0,
                total_returned REAL NOT NULL DEFAULT 0,
                note           TEXT,
                created_at     TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS lending_transactions (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                lending_id  INTEGER NOT NULL REFERENCES lendings(id),
                type        TEXT NOT NULL CHECK(type IN ('lent','returned')),
                amount      REAL NOT NULL CHECK(amount > 0),
                account_id  INTEGER REFERENCES accounts(id),
                note        TEXT,
                date        TEXT DEFAULT (date('now')),
                created_at  TEXT DEFAULT (datetime('now'))
            );

            INSERT OR IGNORE INTO categories (id, name, icon) VALUES
                (1,  'Food & Dining',     '🍽️'),
                (2,  'Transport',         '🚗'),
                (3,  'Shopping',          '🛍️'),
                (4,  'Bills & Utilities', '💡'),
                (5,  'Health',            '🏥'),
                (6,  'Entertainment',     '🎬'),
                (7,  'Education',         '📚'),
                (8,  'Travel',            '✈️'),
                (9,  'Salary',            '💼'),
                (10, 'Freelance',         '💻'),
                (11, 'Investment',        '📈'),
                (12, 'Other',             '📦'),
                (13, 'Lending',           '🤝');

            INSERT OR IGNORE INTO categories (name, parent_id, icon) VALUES
                ('Groceries',       1, '🛒'),
                ('Restaurant',      1, '🍜'),
                ('Swiggy/Zomato',   1, '📱'),
                ('Petrol',          2, '⛽'),
                ('Auto/Taxi',       2, '🛺'),
                ('Metro/Bus',       2, '🚌'),
                ('Electricity',     4, '⚡'),
                ('Internet',        4, '🌐'),
                ('Mobile Recharge', 4, '📶');

            INSERT OR IGNORE INTO accounts
                (bank_name, nickname, display_name, account_type, balance, is_default)
            VALUES ('Cash', 'Wallet', 'Cash Wallet', 'cash', 0, 0);
        """)
    print(f"✅ DB ready → {DB_PATH}")


# ─────────────────────────────────────────────
# Internal helpers
# ─────────────────────────────────────────────
def _resolve_account(conn, hint: str) -> Optional[sqlite3.Row]:
    p = f"%{hint}%"
    return conn.execute(
        """SELECT * FROM accounts WHERE
           lower(nickname) LIKE lower(?) OR
           lower(display_name) LIKE lower(?) OR
           lower(bank_name) LIKE lower(?)
           ORDER BY is_default DESC LIMIT 1""",
        (p, p, p)
    ).fetchone()


def _get_or_create_category(conn, name: str, parent_hint: str = "") -> int:
    row = conn.execute(
        "SELECT id FROM categories WHERE lower(name) LIKE lower(?)", (f"%{name}%",)
    ).fetchone()
    if row:
        return row["id"]
    parent_id = None
    if parent_hint:
        p = conn.execute(
            "SELECT id FROM categories WHERE lower(name) LIKE lower(?)", (f"%{parent_hint}%",)
        ).fetchone()
        parent_id = p["id"] if p else None
    cursor = conn.execute(
        "INSERT INTO categories (name, parent_id) VALUES (?, ?)", (name, parent_id)
    )
    return cursor.lastrowid


def _default_account(conn) -> Optional[sqlite3.Row]:
    row = conn.execute("SELECT * FROM accounts WHERE is_default = 1 LIMIT 1").fetchone()
    return row or conn.execute("SELECT * FROM accounts LIMIT 1").fetchone()


# ─────────────────────────────────────────────
# TOOLS — Setup
# ─────────────────────────────────────────────

@mcp.tool
def setup_first_account(
    bank_name: str,
    account_type: str = "savings",
    nickname: str = "",
    initial_balance: float = 0,
    upi_id: str = "",
    make_default: bool = True,
) -> dict:
    """Set up a bank account. Call this first before adding expenses.

    Args:
        bank_name: e.g. 'Bank of Baroda', 'SBI', 'HDFC'
        account_type: savings / current / cash / credit_card / wallet / upi
        nickname: Friendly name e.g. "Mom's BOB", "My BOB", "Office Account"
        initial_balance: Current balance
        upi_id: Linked UPI ID e.g. harsh@okaxis
        make_default: Set as default account
    """
    display = f"{nickname} ({bank_name})" if nickname else bank_name
    with get_db() as conn:
        if make_default:
            conn.execute("UPDATE accounts SET is_default = 0")
        cursor = conn.execute(
            """INSERT INTO accounts
               (bank_name, nickname, display_name, account_type, balance, is_default, upi_id)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (bank_name, nickname or None, display, account_type,
             initial_balance, 1 if make_default else 0, upi_id or None),
        )
        return {
            "success": True,
            "account_id": cursor.lastrowid,
            "display_name": display,
            "message": f"Account '{display}' created!{' Set as default.' if make_default else ''}",
            "tip": "Add more accounts anytime. Use nicknames like 'Mom BOB' or 'My BOB' to distinguish.",
        }


@mcp.tool
def check_setup() -> dict:
    """Check if initial account setup is complete."""
    with get_db() as conn:
        accounts = conn.execute(
            "SELECT * FROM accounts WHERE account_type != 'cash'"
        ).fetchall()
        total = conn.execute("SELECT COUNT(*) as c FROM accounts").fetchone()["c"]
        if not accounts:
            return {
                "setup_complete": False,
                "message": "No bank accounts set up yet!",
                "action": "Call setup_first_account() with your bank name.",
                "example": "setup_first_account(bank_name='Bank of Baroda', nickname='My BOB', initial_balance=15000)",
            }
        return {
            "setup_complete": True,
            "total_accounts": total,
            "accounts": [{"display": a["display_name"], "type": a["account_type"],
                          "default": bool(a["is_default"])} for a in accounts],
        }


@mcp.tool
def set_default_account(account_hint: str) -> dict:
    """Set an account as the default for transactions."""
    with get_db() as conn:
        acc = _resolve_account(conn, account_hint)
        if not acc:
            return {"error": f"Account '{account_hint}' not found."}
        conn.execute("UPDATE accounts SET is_default = 0")
        conn.execute("UPDATE accounts SET is_default = 1 WHERE id = ?", (acc["id"],))
        return {"success": True, "message": f"'{acc['display_name']}' is now the default account."}


# ─────────────────────────────────────────────
# TOOLS — Accounts
# ─────────────────────────────────────────────

@mcp.tool
def list_accounts() -> list[dict]:
    """List all accounts with balances, nicknames, and bank names."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, bank_name, nickname, display_name, account_type, balance, currency, is_default, upi_id FROM accounts ORDER BY is_default DESC, bank_name"
        ).fetchall()
        return [dict(r) for r in rows]


@mcp.tool
def add_account(
    bank_name: str,
    account_type: str = "savings",
    nickname: str = "",
    initial_balance: float = 0,
    upi_id: str = "",
    make_default: bool = False,
) -> dict:
    """Add a new bank account, UPI wallet, or cash account."""
    return setup_first_account(bank_name, account_type, nickname, initial_balance, upi_id, make_default)


@mcp.tool
def update_account_balance(account_hint: str, new_balance: float) -> dict:
    """Manually correct an account balance (e.g. after bank reconciliation)."""
    with get_db() as conn:
        acc = _resolve_account(conn, account_hint)
        if not acc:
            return {"error": f"Account '{account_hint}' not found."}
        conn.execute("UPDATE accounts SET balance = ? WHERE id = ?", (new_balance, acc["id"]))
        return {"success": True, "account": acc["display_name"], "new_balance": new_balance}


@mcp.tool
def net_worth() -> dict:
    """Calculate total net worth across all accounts."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT account_type, SUM(balance) as total FROM accounts GROUP BY account_type"
        ).fetchall()
        breakdown = {r["account_type"]: round(r["total"], 2) for r in rows}
        total = round(sum(breakdown.values()), 2)
        pending = conn.execute(
            "SELECT COALESCE(SUM(total_lent - total_returned), 0) as p FROM lendings"
        ).fetchone()["p"]
        return {
            "net_worth": total,
            "by_account_type": breakdown,
            "pending_recoveries": round(pending, 2),
            "actual_net_worth": round(total + pending, 2),
            "currency": "INR",
        }


# ─────────────────────────────────────────────
# TOOLS — Categories
# ─────────────────────────────────────────────

@mcp.tool
def get_or_create_category(name: str, parent_category: str = "", icon: str = "📦") -> dict:
    """Get a category by name, or auto-create it if not found.

    Args:
        name: Category name e.g. 'Maggi', 'Uber Eats'
        parent_category: Makes it a sub-category e.g. 'Food & Dining'
        icon: Emoji for new category
    """
    with get_db() as conn:
        existing = conn.execute(
            "SELECT id, name FROM categories WHERE lower(name) LIKE lower(?)", (f"%{name}%",)
        ).fetchone()
        if existing:
            return {"found": True, "id": existing["id"], "name": existing["name"]}

        parent_id = None
        if parent_category:
            p = conn.execute(
                "SELECT id FROM categories WHERE lower(name) LIKE lower(?)", (f"%{parent_category}%",)
            ).fetchone()
            parent_id = p["id"] if p else None

        cursor = conn.execute(
            "INSERT INTO categories (name, parent_id, icon) VALUES (?, ?, ?)", (name, parent_id, icon)
        )
        return {
            "found": False, "created": True,
            "id": cursor.lastrowid, "name": name,
            "parent": parent_category or None,
            "message": f"New {'sub-' if parent_id else ''}category '{name}' created.",
        }


@mcp.tool
def list_categories() -> list[dict]:
    """List all categories and sub-categories."""
    with get_db() as conn:
        rows = conn.execute("""
            SELECT c.id, c.name, c.icon, p.name as parent
            FROM categories c LEFT JOIN categories p ON c.parent_id = p.id
            ORDER BY p.name NULLS FIRST, c.name
        """).fetchall()
        return [dict(r) for r in rows]


@mcp.tool
def add_category(name: str, icon: str = "📦", parent_category: str = "") -> dict:
    """Explicitly add a custom category or sub-category."""
    return get_or_create_category(name, parent_category, icon)


# ─────────────────────────────────────────────
# TOOLS — Transactions
# ─────────────────────────────────────────────

@mcp.tool
def add_expense(
    amount: float,
    description: str,
    category: str = "Other",
    account: str = "",
    payment_method: str = "cash",
    date: str = "",
    note: str = "",
    tags: str = "",
    is_recurring: bool = False,
    recurring_freq: str = "",
) -> dict:
    """Add a new expense transaction.

    Args:
        amount: Amount spent
        description: What the expense was for
        category: Category name — auto-created if not found
        account: Account nickname or bank name — uses default if empty
        payment_method: cash / upi / debit_card / credit_card / net_banking
        date: YYYY-MM-DD (defaults to today)
        note: Extra note
        tags: Comma-separated tags
        is_recurring: Does this repeat?
        recurring_freq: daily / weekly / monthly / yearly
    """
    with get_db() as conn:
        acc = _resolve_account(conn, account) if account else _default_account(conn)
        if not acc:
            return {"error": "No account found. Call setup_first_account() first.", "action": "Call check_setup()"}

        cat_id = _get_or_create_category(conn, category)
        tx_date = date or dt.datetime.now().strftime("%Y-%m-%d")

        cursor = conn.execute(
            """INSERT INTO transactions
               (type, amount, category_id, account_id, payment_method,
                description, note, date, is_recurring, recurring_freq, tags)
               VALUES ('expense', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (amount, cat_id, acc["id"], payment_method, description,
             note, tx_date, 1 if is_recurring else 0, recurring_freq or None, tags or None),
        )
        conn.execute("UPDATE accounts SET balance = balance - ? WHERE id = ?", (amount, acc["id"]))
        new_bal = conn.execute("SELECT balance FROM accounts WHERE id = ?", (acc["id"],)).fetchone()["balance"]

        return {
            "success": True,
            "transaction_id": cursor.lastrowid,
            "message": f"₹{amount} expense added — {description}",
            "account": acc["display_name"],
            "payment_method": payment_method,
            "new_balance": round(new_bal, 2),
        }


@mcp.tool
def add_income(
    amount: float,
    description: str,
    category: str = "Salary",
    account: str = "",
    payment_method: str = "net_banking",
    date: str = "",
    note: str = "",
) -> dict:
    """Add an income transaction (salary, freelance, etc.)."""
    with get_db() as conn:
        acc = _resolve_account(conn, account) if account else _default_account(conn)
        if not acc:
            return {"error": "No account found. Call setup_first_account() first."}

        cat_id = _get_or_create_category(conn, category)
        tx_date = date or dt.datetime.now().strftime("%Y-%m-%d")

        cursor = conn.execute(
            """INSERT INTO transactions
               (type, amount, category_id, account_id, payment_method, description, note, date)
               VALUES ('income', ?, ?, ?, ?, ?, ?, ?)""",
            (amount, cat_id, acc["id"], payment_method, description, note, tx_date),
        )
        conn.execute("UPDATE accounts SET balance = balance + ? WHERE id = ?", (amount, acc["id"]))
        new_bal = conn.execute("SELECT balance FROM accounts WHERE id = ?", (acc["id"],)).fetchone()["balance"]

        return {
            "success": True,
            "transaction_id": cursor.lastrowid,
            "message": f"₹{amount} income recorded — {description}",
            "account": acc["display_name"],
            "new_balance": round(new_bal, 2),
        }


@mcp.tool
def transfer_funds(amount: float, from_account: str, to_account: str, note: str = "") -> dict:
    """Transfer money between two accounts."""
    with get_db() as conn:
        src = _resolve_account(conn, from_account)
        dst = _resolve_account(conn, to_account)
        if not src: return {"error": f"Source account '{from_account}' not found."}
        if not dst: return {"error": f"Destination account '{to_account}' not found."}
        if src["balance"] < amount:
            return {"error": f"Insufficient balance in {src['display_name']} (₹{src['balance']:.2f})."}

        conn.execute(
            """INSERT INTO transactions
               (type, amount, account_id, to_account_id, description, note, date, payment_method)
               VALUES ('transfer', ?, ?, ?, ?, ?, ?, 'other')""",
            (amount, src["id"], dst["id"], f"Transfer → {dst['display_name']}",
             note, dt.datetime.now().strftime("%Y-%m-%d")),
        )
        conn.execute("UPDATE accounts SET balance = balance - ? WHERE id = ?", (amount, src["id"]))
        conn.execute("UPDATE accounts SET balance = balance + ? WHERE id = ?", (amount, dst["id"]))
        return {"success": True, "message": f"₹{amount} transferred: {src['display_name']} → {dst['display_name']}"}


@mcp.tool
def edit_transaction(
    transaction_id: int,
    amount: Optional[float] = None,
    description: Optional[str] = None,
    category: Optional[str] = None,
    payment_method: Optional[str] = None,
    note: Optional[str] = None,
    date: Optional[str] = None,
) -> dict:
    """Edit an existing transaction by ID."""
    with get_db() as conn:
        tx = conn.execute("SELECT * FROM transactions WHERE id = ?", (transaction_id,)).fetchone()
        if not tx:
            return {"error": f"Transaction #{transaction_id} not found."}

        updates = {}
        if amount is not None:
            diff = amount - tx["amount"]
            if tx["type"] == "expense":
                conn.execute("UPDATE accounts SET balance = balance - ? WHERE id = ?", (diff, tx["account_id"]))
            elif tx["type"] == "income":
                conn.execute("UPDATE accounts SET balance = balance + ? WHERE id = ?", (diff, tx["account_id"]))
            updates["amount"] = amount
        if description is not None:    updates["description"] = description
        if note is not None:           updates["note"] = note
        if date is not None:           updates["date"] = date
        if payment_method is not None: updates["payment_method"] = payment_method
        if category is not None:       updates["category_id"] = _get_or_create_category(conn, category)

        if not updates:
            return {"message": "Nothing to update."}
        set_clause = ", ".join(f"{k} = ?" for k in updates)
        conn.execute(f"UPDATE transactions SET {set_clause} WHERE id = ?", (*updates.values(), transaction_id))
        return {"success": True, "message": f"Transaction #{transaction_id} updated.", "updated": list(updates.keys())}


@mcp.tool
def delete_transaction(transaction_id: int) -> dict:
    """Delete a transaction and reverse its balance effect."""
    with get_db() as conn:
        tx = conn.execute("SELECT * FROM transactions WHERE id = ?", (transaction_id,)).fetchone()
        if not tx:
            return {"error": f"Transaction #{transaction_id} not found."}
        if tx["type"] == "expense":
            conn.execute("UPDATE accounts SET balance = balance + ? WHERE id = ?", (tx["amount"], tx["account_id"]))
        elif tx["type"] == "income":
            conn.execute("UPDATE accounts SET balance = balance - ? WHERE id = ?", (tx["amount"], tx["account_id"]))
        conn.execute("DELETE FROM transactions WHERE id = ?", (transaction_id,))
        return {"success": True, "message": f"Transaction #{transaction_id} deleted and balance reversed."}


@mcp.tool
def get_transactions(
    limit: int = 20,
    type: str = "",
    category: str = "",
    account: str = "",
    payment_method: str = "",
    start_date: str = "",
    end_date: str = "",
    min_amount: float = 0,
    max_amount: float = 0,
) -> list[dict]:
    """Fetch and filter transactions."""
    with get_db() as conn:
        q = """
            SELECT t.id, t.type, t.amount, t.payment_method, t.description,
                   t.note, t.date, t.tags, t.is_recurring,
                   c.name as category, c.icon,
                   a.display_name as account, a.bank_name
            FROM transactions t
            LEFT JOIN categories c ON t.category_id = c.id
            LEFT JOIN accounts a ON t.account_id = a.id
            WHERE 1=1
        """
        params = []
        if type:           q += " AND t.type = ?";           params.append(type)
        if category:       q += " AND c.name LIKE ?";        params.append(f"%{category}%")
        if payment_method: q += " AND t.payment_method = ?"; params.append(payment_method)
        if account:
            acc = _resolve_account(conn, account)
            if acc:        q += " AND t.account_id = ?";     params.append(acc["id"])
        if start_date:     q += " AND t.date >= ?";          params.append(start_date)
        if end_date:       q += " AND t.date <= ?";          params.append(end_date)
        if min_amount:     q += " AND t.amount >= ?";        params.append(min_amount)
        if max_amount:     q += " AND t.amount <= ?";        params.append(max_amount)
        q += " ORDER BY t.date DESC, t.id DESC LIMIT ?"
        params.append(limit)
        return [dict(r) for r in conn.execute(q, params).fetchall()]


# ─────────────────────────────────────────────
# TOOLS — Lendings
# ─────────────────────────────────────────────

@mcp.tool
def lend_money(
    person_name: str,
    amount: float,
    account: str = "",
    note: str = "",
    date: str = "",
) -> dict:
    """Record money given to a friend. Deducts from account.

    Args:
        person_name: Friend's name e.g. 'Rahul'
        amount: Amount given
        account: Account to deduct from (uses default if empty)
        note: e.g. 'for movie tickets'
        date: YYYY-MM-DD (defaults to today)
    """
    with get_db() as conn:
        acc = _resolve_account(conn, account) if account else _default_account(conn)
        if not acc:
            return {"error": "No account found."}
        if acc["balance"] < amount:
            return {"error": f"Insufficient balance in {acc['display_name']} (₹{acc['balance']:.2f})."}

        existing = conn.execute(
            "SELECT id FROM lendings WHERE lower(person_name) = lower(?)", (person_name,)
        ).fetchone()

        if existing:
            conn.execute("UPDATE lendings SET total_lent = total_lent + ? WHERE id = ?", (amount, existing["id"]))
            lending_id = existing["id"]
        else:
            cursor = conn.execute(
                "INSERT INTO lendings (person_name, total_lent, note) VALUES (?, ?, ?)", (person_name, amount, note)
            )
            lending_id = cursor.lastrowid

        tx_date = date or dt.datetime.now().strftime("%Y-%m-%d")
        conn.execute(
            "INSERT INTO lending_transactions (lending_id, type, amount, account_id, note, date) VALUES (?, 'lent', ?, ?, ?, ?)",
            (lending_id, amount, acc["id"], note, tx_date)
        )
        conn.execute("UPDATE accounts SET balance = balance - ? WHERE id = ?", (amount, acc["id"]))
        new_bal = conn.execute("SELECT balance FROM accounts WHERE id = ?", (acc["id"],)).fetchone()["balance"]
        pending = conn.execute(
            "SELECT total_lent - total_returned as p FROM lendings WHERE id = ?", (lending_id,)
        ).fetchone()["p"]

        return {
            "success": True,
            "message": f"₹{amount} lent to {person_name}",
            "account": acc["display_name"],
            "new_balance": round(new_bal, 2),
            "total_pending_from": person_name,
            "pending_amount": round(pending, 2),
        }


@mcp.tool
def record_repayment(
    person_name: str,
    amount: float,
    account: str = "",
    note: str = "",
    date: str = "",
) -> dict:
    """Record when a friend returns money. Adds back to account.

    Args:
        person_name: Friend's name
        amount: Amount returned
        account: Account to credit (uses default if empty)
    """
    with get_db() as conn:
        lending = conn.execute(
            "SELECT * FROM lendings WHERE lower(person_name) = lower(?)", (person_name,)
        ).fetchone()
        if not lending:
            return {"error": f"No lending record for '{person_name}'."}

        pending = lending["total_lent"] - lending["total_returned"]
        if amount > pending:
            return {"error": f"{person_name} only owes ₹{pending:.2f}, but you entered ₹{amount}."}

        acc = _resolve_account(conn, account) if account else _default_account(conn)
        if not acc:
            return {"error": "No account found."}

        tx_date = date or dt.datetime.now().strftime("%Y-%m-%d")
        conn.execute(
            "UPDATE lendings SET total_returned = total_returned + ? WHERE id = ?", (amount, lending["id"])
        )
        conn.execute(
            "INSERT INTO lending_transactions (lending_id, type, amount, account_id, note, date) VALUES (?, 'returned', ?, ?, ?, ?)",
            (lending["id"], amount, acc["id"], note, tx_date)
        )
        conn.execute("UPDATE accounts SET balance = balance + ? WHERE id = ?", (amount, acc["id"]))
        new_bal = conn.execute("SELECT balance FROM accounts WHERE id = ?", (acc["id"],)).fetchone()["balance"]

        return {
            "success": True,
            "message": f"₹{amount} received back from {person_name}",
            "account": acc["display_name"],
            "new_balance": round(new_bal, 2),
            "still_pending": round(pending - amount, 2),
            "fully_settled": (pending - amount) <= 0,
        }


@mcp.tool
def list_lendings(include_settled: bool = False) -> list[dict]:
    """List all people you've lent money to with pending amounts."""
    with get_db() as conn:
        q = "SELECT id, person_name, total_lent, total_returned, (total_lent - total_returned) as pending, note, created_at FROM lendings"
        if not include_settled:
            q += " WHERE (total_lent - total_returned) > 0"
        q += " ORDER BY pending DESC"
        return [{**dict(r), "status": "✅ Settled" if r["pending"] <= 0 else f"⏳ ₹{r['pending']:.2f} pending"} for r in conn.execute(q).fetchall()]


@mcp.tool
def lending_history(person_name: str) -> dict:
    """Full lending/repayment history for a specific person."""
    with get_db() as conn:
        lending = conn.execute(
            "SELECT * FROM lendings WHERE lower(person_name) = lower(?)", (person_name,)
        ).fetchone()
        if not lending:
            return {"error": f"No record found for '{person_name}'."}

        txns = conn.execute("""
            SELECT lt.type, lt.amount, lt.date, lt.note, a.display_name as account
            FROM lending_transactions lt
            LEFT JOIN accounts a ON lt.account_id = a.id
            WHERE lt.lending_id = ? ORDER BY lt.date DESC
        """, (lending["id"],)).fetchall()

        return {
            "person": person_name,
            "total_lent": lending["total_lent"],
            "total_returned": lending["total_returned"],
            "pending": round(lending["total_lent"] - lending["total_returned"], 2),
            "transactions": [dict(t) for t in txns],
        }


# ─────────────────────────────────────────────
# TOOLS — UPI
# ─────────────────────────────────────────────

@mcp.tool
def generate_upi_link(upi_id: str, amount: float, name: str = "", note: str = "") -> dict:
    """Generate a UPI deep link — opens PhonePe / GPay / Paytm with pre-filled details.
    User must approve the payment manually in their UPI app.

    Args:
        upi_id: Recipient UPI ID e.g. merchant@okaxis
        amount: Amount to pay
        name: Recipient name
        note: Payment remarks
    """
    link = f"upi://pay?pa={upi_id}&am={amount}&cu=INR"
    if name: link += f"&pn={name.replace(' ', '%20')}"
    if note: link += f"&tn={note.replace(' ', '%20')}"
    return {
        "upi_link": link,
        "upi_id": upi_id,
        "amount": amount,
        "note": "Tap the link to open in PhonePe / GPay / Paytm. Payment must be approved manually.",
        "next_step": "After paying, use add_expense() to log this transaction.",
    }


# ─────────────────────────────────────────────
# TOOLS — Analytics
# ─────────────────────────────────────────────

@mcp.tool
def monthly_summary(year: int = 0, month: int = 0) -> dict:
    """Income, expense, savings summary for a month (defaults to current)."""
    now = dt.datetime.now()
    y, m = year or now.year, month or now.month
    start, end = f"{y}-{m:02d}-01", f"{y}-{m:02d}-31"

    with get_db() as conn:
        income  = conn.execute("SELECT COALESCE(SUM(amount),0) as t FROM transactions WHERE type='income'  AND date BETWEEN ? AND ?", (start, end)).fetchone()["t"]
        expense = conn.execute("SELECT COALESCE(SUM(amount),0) as t FROM transactions WHERE type='expense' AND date BETWEEN ? AND ?", (start, end)).fetchone()["t"]

        top_cats = conn.execute("""
            SELECT c.name, c.icon, SUM(t.amount) as total, COUNT(*) as count
            FROM transactions t JOIN categories c ON t.category_id = c.id
            WHERE t.type='expense' AND t.date BETWEEN ? AND ?
            GROUP BY c.id ORDER BY total DESC LIMIT 5
        """, (start, end)).fetchall()

        by_method = conn.execute("""
            SELECT payment_method, SUM(amount) as total, COUNT(*) as count
            FROM transactions WHERE type='expense' AND date BETWEEN ? AND ?
            GROUP BY payment_method ORDER BY total DESC
        """, (start, end)).fetchall()

        pending_lent = conn.execute(
            "SELECT COALESCE(SUM(total_lent - total_returned),0) as t FROM lendings"
        ).fetchone()["t"]

        return {
            "period": f"{y}-{m:02d}",
            "total_income":  round(income, 2),
            "total_expense": round(expense, 2),
            "net_savings":   round(income - expense, 2),
            "savings_rate":  f"{(income-expense)/income*100:.1f}%" if income else "N/A",
            "top_categories": [dict(r) for r in top_cats],
            "by_payment_method": [dict(r) for r in by_method],
            "pending_recoveries": round(pending_lent, 2),
        }


@mcp.tool
def category_breakdown(period: str = "month", year: int = 0, month: int = 0) -> list[dict]:
    """Spending breakdown by category for month / week / year."""
    now = dt.datetime.now()
    y, m = year or now.year, month or now.month
    if period == "month":
        start, end = f"{y}-{m:02d}-01", f"{y}-{m:02d}-31"
    elif period == "week":
        today = dt.date.today()
        start = (today - dt.timedelta(days=today.weekday())).strftime("%Y-%m-%d")
        end   = today.strftime("%Y-%m-%d")
    else:
        start, end = f"{y}-01-01", f"{y}-12-31"

    with get_db() as conn:
        total = conn.execute(
            "SELECT COALESCE(SUM(amount),0) as t FROM transactions WHERE type='expense' AND date BETWEEN ? AND ?",
            (start, end)
        ).fetchone()["t"]
        rows = conn.execute("""
            SELECT c.name, c.icon, SUM(t.amount) as total, COUNT(*) as tx_count
            FROM transactions t JOIN categories c ON t.category_id = c.id
            WHERE t.type='expense' AND t.date BETWEEN ? AND ?
            GROUP BY c.id ORDER BY total DESC
        """, (start, end)).fetchall()
        return [{**dict(r), "percentage": f"{r['total']/total*100:.1f}%" if total else "0%"} for r in rows]


@mcp.tool
def spending_anomalies() -> list[dict]:
    """Detect categories where this month's spending is 30%+ above your average."""
    with get_db() as conn:
        now = dt.datetime.now()
        cm = f"{now.year}-{now.month:02d}"
        rows = conn.execute("""
            SELECT c.name, c.icon,
                   SUM(CASE WHEN strftime('%Y-%m', t.date) = ? THEN t.amount ELSE 0 END) as current_spend,
                   AVG(mt.total) as avg_past
            FROM transactions t
            JOIN categories c ON t.category_id = c.id
            JOIN (
                SELECT category_id, strftime('%Y-%m', date) as ym, SUM(amount) as total
                FROM transactions WHERE type='expense' GROUP BY category_id, ym
            ) mt ON mt.category_id = t.category_id AND mt.ym != ?
            WHERE t.type='expense'
            GROUP BY c.id HAVING current_spend > 0 AND avg_past > 0
        """, (cm, cm)).fetchall()
        return sorted([{
            "category": r["name"], "icon": r["icon"],
            "this_month": round(r["current_spend"], 2),
            "avg_past":   round(r["avg_past"], 2),
            "overspend":  round(r["current_spend"] - r["avg_past"], 2),
            "increase":   f"{(r['current_spend']/r['avg_past']-1)*100:.0f}%",
        } for r in rows if r["current_spend"] > r["avg_past"] * 1.3], key=lambda x: x["overspend"], reverse=True)


@mcp.tool
def financial_health_score() -> dict:
    """Calculate a 0–100 financial health score."""
    now = dt.datetime.now()
    start, end = f"{now.year}-{now.month:02d}-01", f"{now.year}-{now.month:02d}-31"
    with get_db() as conn:
        income  = conn.execute("SELECT COALESCE(SUM(amount),0) as t FROM transactions WHERE type='income'  AND date BETWEEN ? AND ?", (start, end)).fetchone()["t"]
        expense = conn.execute("SELECT COALESCE(SUM(amount),0) as t FROM transactions WHERE type='expense' AND date BETWEEN ? AND ?", (start, end)).fetchone()["t"]
        budgets = conn.execute("""
            SELECT b.amount as budget, COALESCE(SUM(t.amount),0) as spent
            FROM budgets b LEFT JOIN transactions t ON t.category_id = b.category_id
                AND t.date BETWEEN ? AND ? AND t.type='expense'
            WHERE b.period='monthly' GROUP BY b.id
        """, (start, end)).fetchall()

        sr    = (income - expense) / income if income else 0
        ss    = min(100, max(0, sr * 200))
        bs    = (sum(1 for b in budgets if b["spent"] <= b["budget"]) / len(budgets) * 100) if budgets else 50
        total = round(ss * 0.5 + bs * 0.5)

        if total >= 80:   r, t = "Excellent 🟢", "Consider investing your surplus!"
        elif total >= 60: r, t = "Good 🟡",      "Small tweaks can push you to excellent."
        elif total >= 40: r, t = "Fair 🟠",      "Review top spending categories and set budgets."
        else:             r, t = "Needs Work 🔴", "Start tracking every expense and set a savings goal."

        return {"score": total, "rating": r, "savings_rate": f"{sr*100:.1f}%",
                "savings_score": round(ss), "budget_score": round(bs), "tip": t}


@mcp.tool
def predict_monthly_expense(category: str = "") -> dict:
    """Predict next month's expense based on 3-month average."""
    with get_db() as conn:
        q = "SELECT strftime('%Y-%m', date) as month, SUM(amount) as total FROM transactions t"
        params = []
        if category:
            cat = conn.execute("SELECT id FROM categories WHERE lower(name) LIKE lower(?)", (f"%{category}%",)).fetchone()
            if cat:
                q += " JOIN categories c ON t.category_id = c.id WHERE t.type='expense' AND c.id = ?"
                params.append(cat["id"])
        else:
            q += " WHERE t.type='expense'"
        q += " GROUP BY month ORDER BY month DESC LIMIT 3"
        rows = conn.execute(q, params).fetchall()
        if not rows:
            return {"error": "Not enough data to predict."}
        totals = [r["total"] for r in rows]
        avg   = sum(totals) / len(totals)
        trend = totals[0] - totals[-1] if len(totals) > 1 else 0
        return {
            "category": category or "All",
            "prediction": round(avg + trend * 0.2, 2),
            "based_on": len(totals),
            "history": [dict(r) for r in rows],
            "trend": "increasing" if trend > 0 else "decreasing" if trend < 0 else "stable",
        }


# ─────────────────────────────────────────────
# TOOLS — Budgets
# ─────────────────────────────────────────────

@mcp.tool
def set_budget(category: str, amount: float, period: str = "monthly") -> dict:
    """Set a spending budget for a category."""
    with get_db() as conn:
        cat_id = _get_or_create_category(conn, category)
        conn.execute("DELETE FROM budgets WHERE category_id = ? AND period = ?", (cat_id, period))
        conn.execute("INSERT INTO budgets (category_id, amount, period, start_date) VALUES (?, ?, ?, ?)",
                     (cat_id, amount, period, dt.datetime.now().strftime("%Y-%m-%d")))
        return {"success": True, "message": f"Budget ₹{amount}/{period} set for '{category}'."}


@mcp.tool
def check_budgets() -> list[dict]:
    """Check all budgets vs actual spending this month."""
    now = dt.datetime.now()
    start, end = f"{now.year}-{now.month:02d}-01", f"{now.year}-{now.month:02d}-31"
    with get_db() as conn:
        rows = conn.execute("""
            SELECT c.name, c.icon, b.amount as budget, COALESCE(SUM(t.amount),0) as spent
            FROM budgets b JOIN categories c ON b.category_id = c.id
            LEFT JOIN transactions t ON t.category_id = b.category_id
                AND t.date BETWEEN ? AND ? AND t.type='expense'
            WHERE b.period='monthly' GROUP BY b.id ORDER BY (COALESCE(SUM(t.amount),0)/b.amount) DESC
        """, (start, end)).fetchall()
        return [{
            **dict(r),
            "remaining": round(r["budget"] - r["spent"], 2),
            "used_pct":  f"{r['spent']/r['budget']*100:.1f}%",
            "status":    "🔴 Over budget" if r["spent"] > r["budget"]
                         else "🟠 Warning"  if r["spent"] > r["budget"] * 0.8
                         else "🟢 On track",
        } for r in rows]


# ─────────────────────────────────────────────
# TOOLS — Savings Goals
# ─────────────────────────────────────────────

@mcp.tool
def add_savings_goal(name: str, target: float, deadline: str = "", note: str = "") -> dict:
    """Create a savings goal."""
    with get_db() as conn:
        cursor = conn.execute(
            "INSERT INTO savings_goals (name, target_amount, deadline, note) VALUES (?, ?, ?, ?)",
            (name, target, deadline or None, note)
        )
        return {"success": True, "goal_id": cursor.lastrowid, "message": f"Goal '{name}' → ₹{target}"}


@mcp.tool
def update_savings_goal(goal_id: int, add_amount: float) -> dict:
    """Add money to a savings goal."""
    with get_db() as conn:
        goal = conn.execute("SELECT * FROM savings_goals WHERE id = ?", (goal_id,)).fetchone()
        if not goal: return {"error": f"Goal #{goal_id} not found."}
        new_saved = goal["saved_amount"] + add_amount
        conn.execute("UPDATE savings_goals SET saved_amount = ? WHERE id = ?", (new_saved, goal_id))
        return {
            "success": True, "goal": goal["name"], "saved": round(new_saved, 2),
            "target": goal["target_amount"], "progress": f"{new_saved/goal['target_amount']*100:.1f}%",
            "remaining": round(goal["target_amount"] - new_saved, 2),
            "achieved": new_saved >= goal["target_amount"],
        }


@mcp.tool
def list_savings_goals() -> list[dict]:
    """List all savings goals with progress."""
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM savings_goals ORDER BY created_at DESC").fetchall()
        return [{
            **dict(r),
            "progress_pct": f"{r['saved_amount']/r['target_amount']*100:.1f}%",
            "remaining":    round(r["target_amount"] - r["saved_amount"], 2),
            "status":       "✅ Achieved" if r["saved_amount"] >= r["target_amount"] else "🎯 In Progress",
        } for r in rows]


# ─────────────────────────────────────────────
# TOOLS — Loans & Subscriptions
# ─────────────────────────────────────────────

@mcp.tool
def add_loan(name: str, principal: float, interest_rate: float = 0,
             emi_amount: float = 0, due_day: int = 1, lender: str = "", note: str = "") -> dict:
    """Track a loan or EMI."""
    with get_db() as conn:
        cursor = conn.execute(
            "INSERT INTO loans (name, principal, remaining, interest_rate, emi_amount, due_day, lender, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (name, principal, principal, interest_rate, emi_amount, due_day, lender, note)
        )
        return {"success": True, "loan_id": cursor.lastrowid, "message": f"Loan '{name}' ₹{principal} tracked."}


@mcp.tool
def pay_emi(loan_id: int, amount: float = 0) -> dict:
    """Record an EMI payment."""
    with get_db() as conn:
        loan = conn.execute("SELECT * FROM loans WHERE id = ?", (loan_id,)).fetchone()
        if not loan: return {"error": f"Loan #{loan_id} not found."}
        payment = amount or loan["emi_amount"]
        new_remaining = max(0, loan["remaining"] - payment)
        conn.execute("UPDATE loans SET remaining = ? WHERE id = ?", (new_remaining, loan_id))
        return {"success": True, "loan": loan["name"], "paid": payment,
                "remaining": round(new_remaining, 2), "cleared": new_remaining == 0}


@mcp.tool
def add_subscription(name: str, amount: float, billing_cycle: str,
                     next_due: str, category: str = "Entertainment", note: str = "") -> dict:
    """Track a recurring subscription."""
    with get_db() as conn:
        cat_id = _get_or_create_category(conn, category)
        cursor = conn.execute(
            "INSERT INTO subscriptions (name, amount, billing_cycle, next_due, category_id, note) VALUES (?, ?, ?, ?, ?, ?)",
            (name, amount, billing_cycle, next_due, cat_id, note)
        )
        return {"success": True, "sub_id": cursor.lastrowid, "message": f"'{name}' ₹{amount}/{billing_cycle} added."}


@mcp.tool
def upcoming_bills(days_ahead: int = 7) -> list[dict]:
    """Get subscriptions and EMIs due in the next N days."""
    today = dt.date.today()
    future = (today + dt.timedelta(days=days_ahead)).strftime("%Y-%m-%d")
    today_str = today.strftime("%Y-%m-%d")
    with get_db() as conn:
        subs  = conn.execute("SELECT name, amount, billing_cycle, next_due, 'subscription' as type FROM subscriptions WHERE next_due BETWEEN ? AND ? ORDER BY next_due", (today_str, future)).fetchall()
        loans = conn.execute("SELECT name, emi_amount as amount, 'monthly' as billing_cycle, date('now','start of month','+'||(due_day-1)||' days') as next_due, 'loan_emi' as type FROM loans WHERE remaining > 0").fetchall()
        return [dict(r) for r in list(subs) + list(loans)]


# ─────────────────────────────────────────────
# TOOLS — Export
# ─────────────────────────────────────────────

@mcp.tool
def export_to_csv(start_date: str = "", end_date: str = "", filepath: str = "") -> dict:
    """Export transactions to CSV."""
    out = filepath or str(Path(DB_PATH).parent / f"expenses_{dt.datetime.now().strftime('%Y%m%d')}.csv")
    with get_db() as conn:
        q = """
            SELECT t.id, t.date, t.type, t.amount, t.payment_method, t.description,
                   t.note, c.name as category, a.display_name as account, a.bank_name, t.tags
            FROM transactions t
            LEFT JOIN categories c ON t.category_id = c.id
            LEFT JOIN accounts a ON t.account_id = a.id WHERE 1=1
        """
        params = []
        if start_date: q += " AND t.date >= ?"; params.append(start_date)
        if end_date:   q += " AND t.date <= ?"; params.append(end_date)
        q += " ORDER BY t.date DESC"
        rows = conn.execute(q, params).fetchall()

    with open(out, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["id","date","type","amount","payment_method","description","note","category","account","bank_name","tags"])
        writer.writeheader()
        writer.writerows([dict(r) for r in rows])

    return {"success": True, "file": out, "rows_exported": len(rows)}


# ─────────────────────────────────────────────
# RESOURCES
# ─────────────────────────────────────────────

@mcp.resource("config://accounts")
def resource_accounts() -> list[dict]:
    """All accounts — load before transactions to know available accounts."""
    return list_accounts()


@mcp.resource("config://categories")
def resource_categories() -> list[dict]:
    """All categories and sub-categories."""
    return list_categories()


@mcp.resource("dashboard://summary")
def resource_dashboard() -> dict:
    """Full dashboard: monthly summary + net worth + budgets + goals + lendings."""
    return {
        "monthly":   monthly_summary(),
        "net_worth": net_worth(),
        "budgets":   check_budgets(),
        "goals":     list_savings_goals(),
        "lendings":  list_lendings(),
    }


# ─────────────────────────────────────────────
# PROMPTS
# ─────────────────────────────────────────────

@mcp.prompt
def analyze_spending(month: str = "") -> str:
    """Full spending analysis for a month."""
    period = month or dt.datetime.now().strftime("%Y-%m")
    return (
        f"Analyze my spending for {period}. Use monthly_summary, category_breakdown, "
        "and spending_anomalies. Identify top 3 overspent areas, compare to previous month, "
        "and give 3 actionable saving tips."
    )


@mcp.prompt
def savings_plan(goal_name: str, target_amount: float) -> str:
    """Personalized savings plan for a goal."""
    return (
        f"I want to save ₹{target_amount} for '{goal_name}'. "
        "Check monthly_summary for income and savings rate. "
        "Create a monthly savings plan, suggest which categories to cut, "
        "and estimate how many months it will take."
    )


@mcp.prompt
def financial_review() -> str:
    """Complete monthly financial health review."""
    return (
        "Do a complete financial health review for this month. "
        "Use: financial_health_score, monthly_summary, check_budgets, spending_anomalies, "
        "upcoming_bills, list_lendings. "
        "Give: score, what I did well, what needs improvement, pending recoveries, "
        "upcoming bills, and 3 specific action items."
    )


@mcp.prompt
def debt_payoff_strategy() -> str:
    """Best loan payoff strategy."""
    return (
        "Review all active loans. Based on net_worth and monthly_summary surplus, "
        "suggest the best payoff strategy (avalanche vs snowball). "
        "List by priority and estimate payoff timeline."
    )


@mcp.prompt
def recover_money(person_name: str) -> str:
    """Draft a friendly reminder to recover lent money."""
    return (
        f"Check lending_history for '{person_name}'. "
        f"How much does {person_name} owe me? "
        "Draft a short, friendly WhatsApp message I can send them as a reminder."
    )


# ─────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────

init_db()  # always runs on import

if __name__ == "__main__":
    mcp.run(transport="http",host="0.0.0.0", port=8000)