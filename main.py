"""
EXPENSE TRACKER MCP SERVER v4
FastMCP | aiosqlite local database

Key features:
- Account setup wizard: prompts for nickname, UPI ID, linked cards
- Payment instruments (UPI IDs, debit/credit cards) stored per account
- Ambiguous payment detection: asks "which account?" when multiple exist
- All card/UPI transactions correctly reflected in the linked bank balance
- Smart account resolution with conflict detection
- Nickname-first UX throughout
"""

import csv
import datetime as dt
import os
from contextlib import asynccontextmanager
from typing import Optional

import aiosqlite
from fastmcp import FastMCP

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.getenv("DB_PATH", os.path.join(_SCRIPT_DIR, "expense_tracker.db"))


# ── Lifespan: runs init_db() inside FastMCP's own event loop ─────────────────
@asynccontextmanager
async def lifespan(server):
    await init_db()
    yield


# ── Server ────────────────────────────────────────────────────────────────────
mcp = FastMCP(
    name="Expense Tracker",
    lifespan=lifespan,
    instructions="""
You are a personal finance assistant. STRICT RULES:

ACCOUNT RESOLUTION:
- Always resolve accounts by NICKNAME first, then bank name (fuzzy match).
- If the user says 'I paid' or 'I spent' WITHOUT specifying an account, and there are 2+ non-cash accounts,
  ALWAYS ask: "Which account did you use?" — list nicknames clearly.
- Never assume default when multiple real bank accounts exist. Only fall back to default if user has 1 bank account.
- If user says 'my account', match against accounts where is_own=TRUE.
- If user says 'mom's account' or 'dad's account', fuzzy-match the nickname.

PAYMENT METHOD INFERENCE:
- 'paid via UPI' / 'GPay' / 'PhonePe' / 'Paytm' / '@upi' → payment_method='upi', resolve account by UPI ID
- 'swiped card' / 'debit card' / 'ATM' → payment_method='debit_card'
- 'credit card' / 'CC' → payment_method='credit_card'
- 'cash' / 'note' / 'handed' → payment_method='cash', use cash/wallet account
- 'net banking' / 'NEFT' / 'RTGS' / 'IMPS' → payment_method='net_banking'
- UPI and debit_card transactions ALWAYS deduct from the linked bank account balance.
- credit_card transactions deduct from credit card account balance (separate).

ACCOUNT SETUP WIZARD:
- When setup_bank_account() is called with no UPI or card info, the tool itself returns a
  "setup_wizard" response prompting for more details. Surface these questions to the user.
- Always encourage nicknames: "What nickname should I save this as? e.g. 'My BOB', 'Mom HDFC'"

GENERAL:
- Use Rs (INR) for all amounts.
- Auto-create unknown categories via _get_or_create_category.
- Confirm before any delete.
- 'gave money to X' → lend_money(); 'X returned money' → record_repayment().
- 'lend', 'borrowed by', 'gave to' → lending, NOT expense.
""",
)


# ── DB context ────────────────────────────────────────────────────────────────

@asynccontextmanager
async def get_db():
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise


async def _run(conn, sql, params=()):
    return await conn.execute(sql, params)


async def _one(conn, sql, params=()):
    cur = await conn.execute(sql, params)
    row = await cur.fetchone()
    return dict(row) if row else None


async def _all(conn, sql, params=()):
    cur = await conn.execute(sql, params)
    rows = await cur.fetchall()
    return [dict(r) for r in rows]


def _today() -> str:
    return dt.date.today().isoformat()


# ── init_db ───────────────────────────────────────────────────────────────────

async def init_db():
    async with get_db() as conn:
        await conn.execute("""
        CREATE TABLE IF NOT EXISTS accounts (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            bank_name       TEXT NOT NULL,
            nickname        TEXT,
            display_name    TEXT NOT NULL,
            account_type    TEXT NOT NULL CHECK(account_type IN
                            ('savings','current','cash','credit_card','wallet','upi')),
            balance         REAL DEFAULT 0,
            currency        TEXT DEFAULT 'INR',
            is_default      INTEGER DEFAULT 0,
            is_own          INTEGER DEFAULT 1,
            owner_name      TEXT,
            credit_limit    REAL,
            created_at      TEXT DEFAULT (datetime('now'))
        )""")

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS payment_instruments (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id   INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
            type         TEXT NOT NULL CHECK(type IN ('upi','debit_card','credit_card','net_banking')),
            identifier   TEXT NOT NULL,
            label        TEXT,
            is_primary   INTEGER DEFAULT 0,
            created_at   TEXT DEFAULT (datetime('now')),
            UNIQUE(account_id, identifier)
        )""")

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS categories (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            name      TEXT NOT NULL UNIQUE,
            parent_id INTEGER REFERENCES categories(id),
            icon      TEXT DEFAULT '📦'
        )""")

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS transactions (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            type                TEXT NOT NULL CHECK(type IN ('expense','income','transfer')),
            amount              REAL NOT NULL CHECK(amount > 0),
            category_id         INTEGER REFERENCES categories(id),
            account_id          INTEGER NOT NULL REFERENCES accounts(id),
            to_account_id       INTEGER REFERENCES accounts(id),
            payment_method      TEXT DEFAULT 'cash' CHECK(payment_method IN
                                ('cash','upi','debit_card','credit_card','net_banking','other')),
            instrument_id       INTEGER REFERENCES payment_instruments(id),
            description         TEXT,
            note                TEXT,
            date                TEXT NOT NULL DEFAULT (date('now')),
            is_recurring        INTEGER DEFAULT 0,
            recurring_freq      TEXT CHECK(recurring_freq IN ('daily','weekly','monthly','yearly')),
            tags                TEXT,
            created_at          TEXT DEFAULT (datetime('now'))
        )""")

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS budgets (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            category_id INTEGER REFERENCES categories(id),
            amount      REAL NOT NULL,
            period      TEXT NOT NULL CHECK(period IN ('monthly','weekly','yearly')),
            start_date  TEXT NOT NULL
        )""")

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS savings_goals (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            name          TEXT NOT NULL,
            target_amount REAL NOT NULL,
            saved_amount  REAL DEFAULT 0,
            deadline      TEXT,
            note          TEXT,
            created_at    TEXT DEFAULT (datetime('now'))
        )""")

        await conn.execute("""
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
        )""")

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS subscriptions (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            name          TEXT NOT NULL,
            amount        REAL NOT NULL,
            billing_cycle TEXT NOT NULL CHECK(billing_cycle IN ('monthly','yearly','weekly')),
            next_due      TEXT NOT NULL,
            category_id   INTEGER REFERENCES categories(id),
            note          TEXT
        )""")

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS lendings (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            person_name    TEXT NOT NULL,
            total_lent     REAL NOT NULL DEFAULT 0,
            total_returned REAL NOT NULL DEFAULT 0,
            note           TEXT,
            created_at     TEXT DEFAULT (datetime('now'))
        )""")

        await conn.execute("""
        CREATE TABLE IF NOT EXISTS lending_transactions (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            lending_id INTEGER NOT NULL REFERENCES lendings(id),
            type       TEXT NOT NULL CHECK(type IN ('lent','returned')),
            amount     REAL NOT NULL CHECK(amount > 0),
            account_id INTEGER REFERENCES accounts(id),
            note       TEXT,
            date       TEXT DEFAULT (date('now')),
            created_at TEXT DEFAULT (datetime('now'))
        )""")

        # Seed root categories
        for cid, name, icon in [
            (1,'Food & Dining','🍽️'),(2,'Transport','🚗'),(3,'Shopping','🛍️'),
            (4,'Bills & Utilities','💡'),(5,'Health','🏥'),(6,'Entertainment','🎬'),
            (7,'Education','📚'),(8,'Travel','✈️'),(9,'Salary','💼'),
            (10,'Freelance','💻'),(11,'Investment','📈'),(12,'Other','📦'),(13,'Lending','🤝'),
        ]:
            await conn.execute(
                "INSERT OR IGNORE INTO categories(id,name,icon) VALUES(?,?,?)",
                (cid, name, icon)
            )

        for name, pid, icon in [
            ('Groceries',1,'🛒'),('Restaurant',1,'🍜'),('Swiggy/Zomato',1,'📱'),
            ('Petrol',2,'⛽'),('Auto/Taxi',2,'🛺'),('Metro/Bus',2,'🚌'),
            ('Electricity',4,'⚡'),('Internet',4,'🌐'),('Mobile Recharge',4,'📶'),
        ]:
            await conn.execute(
                "INSERT OR IGNORE INTO categories(name,parent_id,icon) VALUES(?,?,?)",
                (name, pid, icon)
            )

        # Default cash wallet
        await conn.execute("""
            INSERT OR IGNORE INTO accounts(id,bank_name,nickname,display_name,account_type,balance,is_default,is_own,owner_name)
            VALUES(1,'Cash','Wallet','Cash Wallet','cash',0,0,1,'Self')
        """)

    print(f"✅ SQLite DB ready — {DB_PATH}")


# ══════════════════════════════════════════════════════════════════════════════
# INTERNAL HELPERS
# ══════════════════════════════════════════════════════════════════════════════

async def _resolve_account(conn, hint: str):
    p = f"%{hint.lower()}%"
    row = await _one(conn, "SELECT * FROM accounts WHERE lower(nickname)=lower(?) LIMIT 1", (hint,))
    if row:
        return row
    return await _one(conn, """
        SELECT * FROM accounts
        WHERE lower(nickname) LIKE ?
           OR lower(display_name) LIKE ?
           OR lower(bank_name) LIKE ?
           OR lower(owner_name) LIKE ?
        ORDER BY is_default DESC LIMIT 1
    """, (p, p, p, p))


async def _resolve_by_instrument(conn, identifier: str):
    p = f"%{identifier.lower()}%"
    return await _one(conn, """
        SELECT a.*, pi.id as instrument_id, pi.type as instrument_type, pi.label as instrument_label
        FROM payment_instruments pi
        JOIN accounts a ON pi.account_id = a.id
        WHERE lower(pi.identifier) LIKE ?
        LIMIT 1
    """, (p,))


async def _get_or_create_category(conn, name: str, parent_hint: str = "") -> int:
    row = await _one(conn, "SELECT id FROM categories WHERE lower(name) LIKE lower(?)", (f"%{name}%",))
    if row:
        return row["id"]
    parent_id = None
    if parent_hint:
        p = await _one(conn, "SELECT id FROM categories WHERE lower(name) LIKE lower(?)", (f"%{parent_hint}%",))
        parent_id = p["id"] if p else None
    cur = await conn.execute(
        "INSERT INTO categories(name,parent_id) VALUES(?,?) RETURNING id",
        (name, parent_id)
    )
    row = await cur.fetchone()
    return row[0]


async def _default_account(conn):
    return (
        await _one(conn, "SELECT * FROM accounts WHERE is_default=1 LIMIT 1")
        or await _one(conn, "SELECT * FROM accounts WHERE account_type != 'cash' LIMIT 1")
        or await _one(conn, "SELECT * FROM accounts LIMIT 1")
    )


async def _list_real_accounts(conn) -> list:
    return await _all(conn, """
        SELECT * FROM accounts
        WHERE account_type != 'cash'
        ORDER BY is_default DESC, owner_name, nickname
    """)


def _ambiguity_response(accounts: list) -> dict:
    choices = []
    for a in accounts:
        owner = f" ({a['owner_name']})" if a.get("owner_name") and a["owner_name"] != "Self" else ""
        choices.append({
            "nickname": a["nickname"] or a["display_name"],
            "bank": a["bank_name"],
            "type": a["account_type"],
            "balance": float(a["balance"]),
            "owner": a.get("owner_name", "Self"),
            "display": f"{a['nickname'] or a['display_name']}{owner} — {a['bank_name']} ({a['account_type']})"
        })
    return {
        "needs_clarification": True,
        "question": "Which account did you use for this transaction?",
        "options": choices,
        "tip": "Reply with the nickname, e.g. 'My BOB' or 'Mom HDFC'"
    }


async def _get_account_instruments(conn, account_id: int) -> list:
    return await _all(conn, """
        SELECT id, type, identifier, label, is_primary
        FROM payment_instruments WHERE account_id=? ORDER BY is_primary DESC
    """, (account_id,))


# ══════════════════════════════════════════════════════════════════════════════
# TOOLS: ACCOUNT SETUP WIZARD
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool
async def setup_bank_account(
    bank_name: str,
    account_type: str = "savings",
    nickname: str = "",
    owner_name: str = "Self",
    initial_balance: float = 0,
    make_default: bool = True,
    upi_id_1: str = "",
    upi_label_1: str = "Primary UPI",
    upi_id_2: str = "",
    upi_label_2: str = "Secondary UPI",
    debit_card_last4_1: str = "",
    debit_card_label_1: str = "Debit Card",
    debit_card_last4_2: str = "",
    debit_card_label_2: str = "Second Debit Card",
    credit_card_last4: str = "",
    credit_card_label: str = "Credit Card",
    credit_limit: float = 0,
    net_banking_label: str = "",
) -> dict:
    """
    Full account setup wizard. Creates a bank account with all linked payment instruments.

    Args:
        bank_name: Bank name e.g. 'Bank of Baroda', 'HDFC', 'SBI'
        account_type: savings / current / cash / credit_card / wallet
        nickname: SHORT friendly name e.g. 'My BOB', "Mom HDFC", "Salary Acc"
                  IMPORTANT: If not provided, the AI should ask the user for one.
        owner_name: Who owns this account — 'Self', 'Mom', 'Dad', 'Spouse', etc.
        initial_balance: Opening balance in Rs
        make_default: Make this the default account for transactions
        upi_id_1: Primary UPI ID e.g. 'harsh@okaxis', '9876543210@ybl'
        upi_label_1: Label for UPI 1 e.g. 'GPay', 'PhonePe', 'Paytm'
        upi_id_2: Secondary UPI ID (optional)
        upi_label_2: Label for UPI 2
        debit_card_last4_1: Last 4 digits of debit card e.g. '4242'
        debit_card_label_1: Label e.g. 'Visa Debit', 'RuPay ATM Card'
        debit_card_last4_2: Second debit card last 4 (optional)
        debit_card_label_2: Label for second debit card
        credit_card_last4: Last 4 of credit card — will create a separate credit account
        credit_card_label: e.g. 'HDFC Regalia CC'
        credit_limit: Credit card limit in Rs
        net_banking_label: Label if net banking is set up e.g. 'HDFC NetBanking'
    """
    if not nickname:
        return {
            "needs_clarification": True,
            "question": f"What nickname should I save this {bank_name} account as?",
            "suggestion": f"e.g. 'My {bank_name[:3].upper()}', 'Salary {bank_name[:3].upper()}', 'Mom {bank_name[:3].upper()}'",
            "tip": "Nicknames make it easy to say 'paid from My BOB' or 'transfer to Mom HDFC'",
            "next_step": "Call setup_bank_account() again with your chosen nickname."
        }

    display = f"{nickname} ({bank_name})"
    is_own = 1 if owner_name.lower() in ("self", "me", "mine", "myself", "") else 0

    async with get_db() as conn:
        if make_default:
            await conn.execute("UPDATE accounts SET is_default=0")

        cur = await conn.execute("""
            INSERT INTO accounts(bank_name,nickname,display_name,account_type,balance,is_default,is_own,owner_name)
            VALUES(?,?,?,?,?,?,?,?) 
        """, (bank_name, nickname, display, account_type, initial_balance, int(make_default), is_own, owner_name))
        acc_id = cur.lastrowid

        instruments_added = []

        for upi_id, label in [(upi_id_1, upi_label_1), (upi_id_2, upi_label_2)]:
            if upi_id.strip():
                await conn.execute("""
                    INSERT OR IGNORE INTO payment_instruments(account_id, type, identifier, label, is_primary)
                    VALUES(?, 'upi', ?, ?, ?)
                """, (acc_id, upi_id.strip().lower(), label, 0 if instruments_added else 1))
                instruments_added.append(f"UPI: {upi_id} ({label})")

        for last4, label in [(debit_card_last4_1, debit_card_label_1), (debit_card_last4_2, debit_card_label_2)]:
            if last4.strip() and last4.isdigit() and len(last4) == 4:
                await conn.execute("""
                    INSERT OR IGNORE INTO payment_instruments(account_id, type, identifier, label, is_primary)
                    VALUES(?, 'debit_card', ?, ?, ?)
                """, (acc_id, last4.strip(), label, 0 if instruments_added else 1))
                instruments_added.append(f"Debit Card *{last4} ({label})")

        if net_banking_label.strip():
            await conn.execute("""
                INSERT OR IGNORE INTO payment_instruments(account_id, type, identifier, label, is_primary)
                VALUES(?, 'net_banking', ?, ?, 0)
            """, (acc_id, net_banking_label.strip().lower(), net_banking_label.strip()))
            instruments_added.append(f"Net Banking: {net_banking_label}")

        cc_account_id = None
        if credit_card_last4.strip() and len(credit_card_last4) == 4:
            cc_nick = f"{nickname} CC"
            cc_display = f"{cc_nick} (*{credit_card_last4})"
            cur2 = await conn.execute("""
                INSERT INTO accounts(bank_name,nickname,display_name,account_type,balance,is_default,is_own,owner_name,credit_limit)
                VALUES(?,?,?,'credit_card',0,0,?,?,?)
            """, (bank_name, cc_nick, cc_display, is_own, owner_name, credit_limit or None))
            cc_account_id = cur2.lastrowid
            await conn.execute("""
                INSERT OR IGNORE INTO payment_instruments(account_id, type, identifier, label, is_primary)
                VALUES(?, 'credit_card', ?, ?, 1)
            """, (cc_account_id, credit_card_last4.strip(), credit_card_label or f"*{credit_card_last4}"))
            instruments_added.append(f"Credit Card *{credit_card_last4} ({credit_card_label}) — separate account created")

        result = {
            "success": True,
            "account_id": acc_id,
            "display_name": display,
            "nickname": nickname,
            "owner": owner_name,
            "balance": initial_balance,
            "is_default": make_default,
            "instruments_linked": instruments_added,
            "message": f"✅ Account '{display}' set up successfully!",
        }

        if cc_account_id:
            result["credit_card_account_id"] = cc_account_id
            result["credit_card_note"] = "Credit card tracked as a separate account for accurate balance management."

        if not instruments_added:
            result["setup_incomplete"] = True
            result["next_steps"] = [
                f"Add UPI: call add_payment_instrument(account_id={acc_id}, type='upi', identifier='yourname@bank', label='GPay')",
                f"Add Debit Card: call add_payment_instrument(account_id={acc_id}, type='debit_card', identifier='4242', label='Visa Debit')",
                "Or call setup_bank_account() again with upi_id_1 and/or debit_card_last4_1 filled in."
            ]

        return result


@mcp.tool
async def add_payment_instrument(
    account_hint: str,
    type: str,
    identifier: str,
    label: str = "",
    is_primary: bool = False
) -> dict:
    """
    Link a UPI ID, debit card, or credit card to an existing account.

    Args:
        account_hint: Nickname or bank name of the account
        type: 'upi' / 'debit_card' / 'credit_card' / 'net_banking'
        identifier: UPI: 'harsh@okaxis'; Card: last 4 digits '4242'; NB: 'HDFC NB'
        label: Friendly label e.g. 'GPay', 'PhonePe', 'Visa Debit *4242'
        is_primary: Set as the primary instrument for this account
    """
    async with get_db() as conn:
        acc = await _resolve_account(conn, account_hint)
        if not acc:
            return {"error": f"Account '{account_hint}' not found. Use list_accounts() to see available accounts."}

        if type == "debit_card" and not (identifier.isdigit() and len(identifier) == 4):
            return {"error": "For debit_card, identifier must be exactly the last 4 digits e.g. '4242'"}

        if is_primary:
            await conn.execute(
                "UPDATE payment_instruments SET is_primary=0 WHERE account_id=? AND type=?",
                (acc["id"], type)
            )

        await conn.execute("""
            INSERT INTO payment_instruments(account_id, type, identifier, label, is_primary)
            VALUES(?, ?, ?, ?, ?)
            ON CONFLICT(account_id, identifier) DO UPDATE SET label=excluded.label, is_primary=excluded.is_primary
        """, (acc["id"], type, identifier.strip().lower(), label or identifier, int(is_primary)))

        return {
            "success": True,
            "account": acc["display_name"],
            "instrument_added": f"{type}: {identifier} ({label or identifier})",
            "message": f"✅ {type.upper()} '{identifier}' linked to '{acc['display_name']}'"
        }


@mcp.tool
async def list_payment_instruments(account_hint: str = "") -> list[dict]:
    """List all payment instruments (UPI IDs, cards) across all or a specific account."""
    async with get_db() as conn:
        if account_hint:
            acc = await _resolve_account(conn, account_hint)
            if not acc:
                return [{"error": f"Account '{account_hint}' not found."}]
            return await _all(conn, """
                SELECT pi.*, a.nickname, a.display_name, a.bank_name, a.owner_name
                FROM payment_instruments pi JOIN accounts a ON pi.account_id=a.id
                WHERE pi.account_id=? ORDER BY pi.is_primary DESC, pi.type
            """, (acc["id"],))
        return await _all(conn, """
            SELECT pi.*, a.nickname, a.display_name, a.bank_name, a.owner_name
            FROM payment_instruments pi JOIN accounts a ON pi.account_id=a.id
            ORDER BY a.owner_name, a.nickname, pi.is_primary DESC, pi.type
        """)


# ══════════════════════════════════════════════════════════════════════════════
# TOOLS: ACCOUNTS
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool
async def check_setup() -> dict:
    """Check if initial account setup is complete. Call this first."""
    async with get_db() as conn:
        accounts = await _all(conn, "SELECT * FROM accounts WHERE account_type != 'cash'")
        total = (await _one(conn, "SELECT COUNT(*) as c FROM accounts"))["c"]
        instr_row = await _one(conn, "SELECT COUNT(*) as c FROM payment_instruments")
        if not accounts:
            return {
                "setup_complete": False,
                "message": "No bank accounts set up yet!",
                "next_step": "Call setup_bank_account() to add your first bank account.",
                "example": {
                    "function": "setup_bank_account",
                    "bank_name": "Bank of Baroda",
                    "nickname": "My BOB",
                    "owner_name": "Self",
                    "initial_balance": 15000,
                    "upi_id_1": "yourname@okaxis",
                    "upi_label_1": "GPay",
                    "debit_card_last4_1": "4242",
                    "debit_card_label_1": "BOB RuPay Card"
                }
            }
        accs_out = []
        for a in accounts:
            instruments_for = await _get_account_instruments(conn, a["id"])
            accs_out.append({
                "nickname": a["nickname"],
                "display": a["display_name"],
                "owner": a.get("owner_name", "Self"),
                "type": a["account_type"],
                "balance": float(a["balance"]),
                "is_default": bool(a["is_default"]),
                "instruments": instruments_for
            })
        return {
            "setup_complete": True,
            "total_accounts": total,
            "total_instruments": instr_row["c"] if instr_row else 0,
            "accounts": accs_out
        }


@mcp.tool
async def list_accounts() -> list[dict]:
    """List all accounts with balances, nicknames, owners, and linked instruments."""
    async with get_db() as conn:
        accounts = await _all(conn, """
            SELECT id,bank_name,nickname,display_name,account_type,balance,currency,
                   is_default,is_own,owner_name,credit_limit
            FROM accounts ORDER BY is_default DESC, owner_name, nickname
        """)
        result = []
        for a in accounts:
            instr = await _get_account_instruments(conn, a["id"])
            result.append({**a, "payment_instruments": instr})
        return result


@mcp.tool
async def set_default_account(account_hint: str) -> dict:
    """Set an account as the default for transactions."""
    async with get_db() as conn:
        acc = await _resolve_account(conn, account_hint)
        if not acc:
            return {"error": f"Account '{account_hint}' not found."}
        await conn.execute("UPDATE accounts SET is_default=0")
        await conn.execute("UPDATE accounts SET is_default=1 WHERE id=?", (acc["id"],))
        return {"success": True, "message": f"✅ '{acc['display_name']}' is now the default account."}


@mcp.tool
async def update_account_balance(account_hint: str, new_balance: float) -> dict:
    """Manually correct an account balance after bank reconciliation."""
    async with get_db() as conn:
        acc = await _resolve_account(conn, account_hint)
        if not acc:
            return {"error": f"Account '{account_hint}' not found."}
        old_bal = float(acc["balance"])
        await conn.execute("UPDATE accounts SET balance=? WHERE id=?", (new_balance, acc["id"]))
        return {
            "success": True,
            "account": acc["display_name"],
            "old_balance": old_bal,
            "new_balance": new_balance,
            "difference": round(new_balance - old_bal, 2)
        }


@mcp.tool
async def rename_account(account_hint: str, new_nickname: str, new_owner: str = "") -> dict:
    """Rename an account nickname or update owner name."""
    async with get_db() as conn:
        acc = await _resolve_account(conn, account_hint)
        if not acc:
            return {"error": f"Account '{account_hint}' not found."}
        new_display = f"{new_nickname} ({acc['bank_name']})"
        if new_owner:
            is_own = 1 if new_owner.lower() in ("self", "me", "mine", "myself", "") else 0
            await conn.execute(
                "UPDATE accounts SET nickname=?, display_name=?, owner_name=?, is_own=? WHERE id=?",
                (new_nickname, new_display, new_owner, is_own, acc["id"])
            )
        else:
            await conn.execute(
                "UPDATE accounts SET nickname=?, display_name=? WHERE id=?",
                (new_nickname, new_display, acc["id"])
            )
        return {"success": True, "old_nickname": acc["nickname"], "new_nickname": new_nickname,
                "message": f"✅ Renamed to '{new_nickname}'"}


@mcp.tool
async def net_worth() -> dict:
    """Calculate total net worth across all accounts."""
    async with get_db() as conn:
        rows = await _all(conn, """
            SELECT account_type, owner_name, SUM(balance) as total
            FROM accounts GROUP BY account_type, owner_name
        """)
        by_type = {}
        by_owner = {}
        for r in rows:
            by_type[r["account_type"]] = by_type.get(r["account_type"], 0) + float(r["total"])
            owner = r["owner_name"] or "Self"
            by_owner[owner] = by_owner.get(owner, 0) + float(r["total"])
        total = round(sum(by_type.values()), 2)
        pending_row = await _one(conn, "SELECT COALESCE(SUM(total_lent-total_returned),0) as p FROM lendings")
        pending = float(pending_row["p"])
        return {
            "net_worth": total, "by_account_type": by_type, "by_owner": by_owner,
            "pending_recoveries": pending, "actual_net_worth": round(total + pending, 2),
            "currency": "INR"
        }


# ══════════════════════════════════════════════════════════════════════════════
# TOOLS: SMART TRANSACTION ENTRY
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool
async def add_expense(
    amount: float,
    description: str,
    category: str = "Other",
    account: str = "",
    payment_method: str = "",
    upi_id: str = "",
    card_last4: str = "",
    date: str = "",
    note: str = "",
    tags: str = "",
    is_recurring: bool = False,
    recurring_freq: str = ""
) -> dict:
    """
    Add a new expense. Automatically resolves the correct account based on payment method.

    Smart resolution logic:
    - If upi_id is given → find account by UPI ID → deduct from that bank account
    - If card_last4 is given → find account by card → deduct from that bank account
    - If account nickname is given → use that account
    - If nothing is given AND multiple accounts exist → return ambiguity question
    - payment_method is auto-inferred if not provided

    Args:
        amount: Amount spent (Rs)
        description: What was purchased
        category: Category name (auto-created if new)
        account: Nickname or bank name e.g. 'My BOB', 'Mom HDFC'
        payment_method: cash / upi / debit_card / credit_card / net_banking (auto-inferred)
        upi_id: UPI ID used e.g. 'harsh@okaxis' — auto-finds linked account
        card_last4: Last 4 digits of card used e.g. '4242' — auto-finds linked account
        date: YYYY-MM-DD (defaults to today)
        note: Extra note
        tags: Comma-separated tags e.g. 'weekend,family'
        is_recurring: Does this repeat?
        recurring_freq: daily / weekly / monthly / yearly
    """
    async with get_db() as conn:
        acc = None
        instrument_id = None
        inferred_method = payment_method

        if upi_id.strip():
            row = await _resolve_by_instrument(conn, upi_id.strip())
            if row:
                acc = row
                instrument_id = row.get("instrument_id")
                if not inferred_method:
                    inferred_method = "upi"
            else:
                return {
                    "error": f"UPI ID '{upi_id}' not linked to any account.",
                    "fix": f"Call add_payment_instrument() to link '{upi_id}' to an account first."
                }

        elif card_last4.strip():
            row = await _resolve_by_instrument(conn, card_last4.strip())
            if row:
                acc = row
                instrument_id = row.get("instrument_id")
                itype = row.get("instrument_type", "")
                if not inferred_method:
                    inferred_method = "credit_card" if itype == "credit_card" else "debit_card"
            else:
                return {
                    "error": f"Card ending in *{card_last4} not linked to any account.",
                    "fix": f"Call add_payment_instrument(type='debit_card', identifier='{card_last4}') to link it."
                }

        elif account.strip():
            acc = await _resolve_account(conn, account.strip())
            if not acc:
                return {"error": f"Account '{account}' not found.", "tip": "Use list_accounts() to see nicknames."}

        else:
            real_accounts = await _list_real_accounts(conn)
            if len(real_accounts) > 1:
                return _ambiguity_response(real_accounts)
            elif len(real_accounts) == 1:
                acc = real_accounts[0]
            else:
                acc = await _default_account(conn)

        if not acc:
            return {"error": "No account found. Call setup_bank_account() first."}

        if not inferred_method:
            type_map = {"cash": "cash", "credit_card": "credit_card", "upi": "upi"}
            inferred_method = type_map.get(acc["account_type"], "debit_card")

        cat_id = await _get_or_create_category(conn, category)
        tx_date = date or _today()

        cur = await conn.execute("""
            INSERT INTO transactions(type,amount,category_id,account_id,payment_method,
                                     instrument_id,description,note,date,is_recurring,recurring_freq,tags)
            VALUES('expense',?,?,?,?,?,?,?,?,?,?,?)
        """, (amount, cat_id, acc["id"], inferred_method, instrument_id,
              description, note, tx_date, int(is_recurring), recurring_freq or None, tags or None))
        tx_id = cur.lastrowid

        await conn.execute("UPDATE accounts SET balance=balance-? WHERE id=?", (amount, acc["id"]))
        new_bal_row = await _one(conn, "SELECT balance FROM accounts WHERE id=?", (acc["id"],))
        new_bal = float(new_bal_row["balance"])

        return {
            "success": True,
            "transaction_id": tx_id,
            "message": f"✅ Rs{amount} expense recorded — {description}",
            "account": acc["display_name"],
            "account_nickname": acc.get("nickname") or acc["display_name"],
            "payment_method": inferred_method,
            "new_balance": new_bal,
            "date": tx_date
        }


@mcp.tool
async def add_income(
    amount: float,
    description: str,
    category: str = "Salary",
    account: str = "",
    payment_method: str = "net_banking",
    date: str = "",
    note: str = ""
) -> dict:
    """
    Add an income transaction (salary, freelance, refund, etc.).

    Args:
        account: Nickname or bank name — if empty and multiple accounts exist, will ask for clarification.
    """
    async with get_db() as conn:
        if not account.strip():
            real_accounts = await _list_real_accounts(conn)
            if len(real_accounts) > 1:
                resp = _ambiguity_response(real_accounts)
                resp["question"] = "Which account did this income go into?"
                return resp

        acc = await _resolve_account(conn, account) if account.strip() else await _default_account(conn)
        if not acc:
            return {"error": "No account found. Call setup_bank_account() first."}

        cat_id = await _get_or_create_category(conn, category)
        tx_date = date or _today()
        cur = await conn.execute("""
            INSERT INTO transactions(type,amount,category_id,account_id,payment_method,description,note,date)
            VALUES('income',?,?,?,?,?,?,?)
        """, (amount, cat_id, acc["id"], payment_method, description, note, tx_date))
        tx_id = cur.lastrowid
        await conn.execute("UPDATE accounts SET balance=balance+? WHERE id=?", (amount, acc["id"]))
        new_bal_row = await _one(conn, "SELECT balance FROM accounts WHERE id=?", (acc["id"],))
        new_bal = float(new_bal_row["balance"])
        return {
            "success": True, "transaction_id": tx_id,
            "message": f"✅ Rs{amount} income — {description}",
            "account": acc["display_name"], "new_balance": new_bal
        }


@mcp.tool
async def transfer_funds(amount: float, from_account: str, to_account: str, note: str = "") -> dict:
    """Transfer money between two accounts (bank-to-bank, bank-to-wallet, etc.)."""
    async with get_db() as conn:
        src = await _resolve_account(conn, from_account)
        dst = await _resolve_account(conn, to_account)
        if not src:
            return {"error": f"Source account '{from_account}' not found."}
        if not dst:
            return {"error": f"Destination account '{to_account}' not found."}
        if src["id"] == dst["id"]:
            return {"error": "Source and destination accounts are the same."}
        if float(src["balance"]) < amount:
            return {"error": f"Insufficient balance in '{src['display_name']}' (Rs{src['balance']:.2f} available)."}
        await conn.execute("""
            INSERT INTO transactions(type,amount,account_id,to_account_id,description,note,date,payment_method)
            VALUES('transfer',?,?,?,?,?,?,'other')
        """, (amount, src["id"], dst["id"], f"Transfer → {dst['display_name']}", note, _today()))
        await conn.execute("UPDATE accounts SET balance=balance-? WHERE id=?", (amount, src["id"]))
        await conn.execute("UPDATE accounts SET balance=balance+? WHERE id=?", (amount, dst["id"]))
        src_bal = float((await _one(conn, "SELECT balance FROM accounts WHERE id=?", (src["id"],)))["balance"])
        dst_bal = float((await _one(conn, "SELECT balance FROM accounts WHERE id=?", (dst["id"],)))["balance"])
        return {
            "success": True,
            "message": f"✅ Rs{amount} transferred: '{src['display_name']}' → '{dst['display_name']}'",
            "from_new_balance": src_bal,
            "to_new_balance": dst_bal
        }


@mcp.tool
async def pay_credit_card_bill(credit_card_hint: str, amount: float, from_account: str, note: str = "") -> dict:
    """
    Pay a credit card bill — transfers from bank account to credit card account.

    Args:
        credit_card_hint: Nickname of credit card account e.g. 'My BOB CC'
        amount: Bill payment amount
        from_account: Bank account to pay from e.g. 'My BOB'
    """
    async with get_db() as conn:
        cc = await _resolve_account(conn, credit_card_hint)
        bank = await _resolve_account(conn, from_account)
        if not cc:
            return {"error": f"Credit card account '{credit_card_hint}' not found."}
        if cc["account_type"] != "credit_card":
            return {"error": f"'{cc['display_name']}' is not a credit card account."}
        if not bank:
            return {"error": f"Bank account '{from_account}' not found."}
        if float(bank["balance"]) < amount:
            return {"error": f"Insufficient balance in '{bank['display_name']}' (Rs{bank['balance']:.2f})."}

        await conn.execute("UPDATE accounts SET balance=balance-? WHERE id=?", (amount, bank["id"]))
        await conn.execute("UPDATE accounts SET balance=balance-? WHERE id=?", (amount, cc["id"]))
        await conn.execute("""
            INSERT INTO transactions(type,amount,account_id,to_account_id,description,note,date,payment_method)
            VALUES('transfer',?,?,?,?,?,?,'net_banking')
        """, (amount, bank["id"], cc["id"], f"CC Bill Payment → {cc['display_name']}", note, _today()))

        cc_bal = float((await _one(conn, "SELECT balance FROM accounts WHERE id=?", (cc["id"],)))["balance"])
        return {
            "success": True,
            "message": f"✅ Rs{amount} CC bill paid from '{bank['display_name']}'",
            "credit_card_outstanding": cc_bal,
            "note": "Outstanding balance reduced. If negative, it shows credit available."
        }


@mcp.tool
async def edit_transaction(
    transaction_id: int,
    amount: Optional[float] = None,
    description: Optional[str] = None,
    category: Optional[str] = None,
    payment_method: Optional[str] = None,
    note: Optional[str] = None,
    date: Optional[str] = None
) -> dict:
    """Edit an existing transaction by ID."""
    async with get_db() as conn:
        tx = await _one(conn, "SELECT * FROM transactions WHERE id=?", (transaction_id,))
        if not tx:
            return {"error": f"Transaction #{transaction_id} not found."}
        updates = {}
        if amount is not None:
            diff = amount - float(tx["amount"])
            if tx["type"] == "expense":
                await conn.execute("UPDATE accounts SET balance=balance-? WHERE id=?", (diff, tx["account_id"]))
            elif tx["type"] == "income":
                await conn.execute("UPDATE accounts SET balance=balance+? WHERE id=?", (diff, tx["account_id"]))
            updates["amount"] = amount
        if description is not None:    updates["description"] = description
        if note is not None:           updates["note"] = note
        if date is not None:           updates["date"] = date
        if payment_method is not None: updates["payment_method"] = payment_method
        if category is not None:       updates["category_id"] = await _get_or_create_category(conn, category)
        if not updates:
            return {"message": "Nothing to update."}
        set_clause = ", ".join(f"{k}=?" for k in updates)
        await conn.execute(
            f"UPDATE transactions SET {set_clause} WHERE id=?",
            (*updates.values(), transaction_id)
        )
        return {"success": True, "message": f"✅ Transaction #{transaction_id} updated.", "updated_fields": list(updates.keys())}


@mcp.tool
async def delete_transaction(transaction_id: int, confirmed: bool = False) -> dict:
    """Delete a transaction and reverse its balance effect. Requires confirmed=True."""
    if not confirmed:
        async with get_db() as conn:
            tx = await _one(conn, """
                SELECT t.*, c.name as category, a.display_name as account
                FROM transactions t
                LEFT JOIN categories c ON t.category_id=c.id
                LEFT JOIN accounts a ON t.account_id=a.id
                WHERE t.id=?
            """, (transaction_id,))
            if not tx:
                return {"error": f"Transaction #{transaction_id} not found."}
            return {
                "needs_confirmation": True,
                "transaction": tx,
                "warning": f"This will delete the Rs{tx['amount']} '{tx['description']}' transaction and reverse the balance change.",
                "confirm": f"Call delete_transaction(transaction_id={transaction_id}, confirmed=True) to proceed."
            }
    async with get_db() as conn:
        tx = await _one(conn, "SELECT * FROM transactions WHERE id=?", (transaction_id,))
        if not tx:
            return {"error": f"Transaction #{transaction_id} not found."}
        if tx["type"] == "expense":
            await conn.execute("UPDATE accounts SET balance=balance+? WHERE id=?", (tx["amount"], tx["account_id"]))
        elif tx["type"] == "income":
            await conn.execute("UPDATE accounts SET balance=balance-? WHERE id=?", (tx["amount"], tx["account_id"]))
        await conn.execute("DELETE FROM transactions WHERE id=?", (transaction_id,))
        return {"success": True, "message": f"✅ Transaction #{transaction_id} deleted and balance reversed."}


@mcp.tool
async def get_transactions(
    limit: int = 20,
    type: str = "",
    category: str = "",
    account: str = "",
    payment_method: str = "",
    start_date: str = "",
    end_date: str = "",
    min_amount: float = 0,
    max_amount: float = 0
) -> list[dict]:
    """Fetch and filter transactions with full detail."""
    async with get_db() as conn:
        q = """
            SELECT t.id,t.type,t.amount,t.payment_method,t.description,t.note,t.date,t.tags,
                   t.is_recurring,c.name as category,c.icon,
                   a.display_name as account,a.nickname,a.bank_name,a.owner_name,
                   pi.identifier as instrument_identifier, pi.label as instrument_label, pi.type as instrument_type
            FROM transactions t
            LEFT JOIN categories c ON t.category_id=c.id
            LEFT JOIN accounts a ON t.account_id=a.id
            LEFT JOIN payment_instruments pi ON t.instrument_id=pi.id
            WHERE 1=1
        """
        params = []
        if type:            q += " AND t.type=?";           params.append(type)
        if category:        q += " AND c.name LIKE ?";      params.append(f"%{category}%")
        if payment_method:  q += " AND t.payment_method=?"; params.append(payment_method)
        if account:
            acc = await _resolve_account(conn, account)
            if acc:         q += " AND t.account_id=?";     params.append(acc["id"])
        if start_date:      q += " AND t.date>=?";          params.append(start_date)
        if end_date:        q += " AND t.date<=?";          params.append(end_date)
        if min_amount:      q += " AND t.amount>=?";        params.append(min_amount)
        if max_amount:      q += " AND t.amount<=?";        params.append(max_amount)
        q += " ORDER BY t.date DESC, t.id DESC LIMIT ?"
        params.append(limit)
        return await _all(conn, q, params)


# ══════════════════════════════════════════════════════════════════════════════
# TOOLS: CATEGORIES
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool
async def get_or_create_category(name: str, parent_category: str = "", icon: str = "📦") -> dict:
    """Get a category by name, or auto-create it if not found."""
    async with get_db() as conn:
        ex = await _one(conn, "SELECT id,name FROM categories WHERE lower(name) LIKE lower(?)", (f"%{name}%",))
        if ex:
            return {"found": True, "id": ex["id"], "name": ex["name"]}
        parent_id = None
        if parent_category:
            p = await _one(conn, "SELECT id FROM categories WHERE lower(name) LIKE lower(?)", (f"%{parent_category}%",))
            parent_id = p["id"] if p else None
        cur = await conn.execute(
            "INSERT INTO categories(name,parent_id,icon) VALUES(?,?,?) RETURNING id",
            (name, parent_id, icon)
        )
        row = await cur.fetchone()
        return {"found": False, "created": True, "id": row[0], "name": name}


@mcp.tool
async def list_categories() -> list[dict]:
    """List all categories and sub-categories."""
    async with get_db() as conn:
        return await _all(conn, """
            SELECT c.id, c.name, c.icon, p.name as parent
            FROM categories c LEFT JOIN categories p ON c.parent_id=p.id
            ORDER BY p.name IS NULL DESC, p.name, c.name
        """)


@mcp.tool
async def add_category(name: str, icon: str = "📦", parent_category: str = "") -> dict:
    """Explicitly add a custom category or sub-category."""
    return await get_or_create_category(name, parent_category, icon)


# ══════════════════════════════════════════════════════════════════════════════
# TOOLS: LENDINGS
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool
async def lend_money(person_name: str, amount: float, account: str = "", note: str = "", date: str = "") -> dict:
    """
    Record money given to a friend/family. Deducts from your account.

    Args:
        person_name: Friend's name e.g. 'Rahul'
        amount: Amount given
        account: Your account nickname to deduct from (asks if ambiguous)
        note: Reason e.g. 'for movie tickets', 'emergency'
    """
    async with get_db() as conn:
        if not account.strip():
            real_accounts = await _list_real_accounts(conn)
            if len(real_accounts) > 1:
                resp = _ambiguity_response(real_accounts)
                resp["question"] = f"Which account did you give money to {person_name} from?"
                return resp

        acc = await _resolve_account(conn, account) if account.strip() else await _default_account(conn)
        if not acc:
            return {"error": "No account found."}
        if float(acc["balance"]) < amount:
            return {"error": f"Insufficient balance in '{acc['display_name']}' (Rs{acc['balance']:.2f})."}

        ex = await _one(conn, "SELECT id FROM lendings WHERE lower(person_name)=lower(?)", (person_name,))
        if ex:
            await conn.execute("UPDATE lendings SET total_lent=total_lent+? WHERE id=?", (amount, ex["id"]))
            lending_id = ex["id"]
        else:
            cur = await conn.execute(
                "INSERT INTO lendings(person_name,total_lent,note) VALUES(?,?,?) RETURNING id",
                (person_name, amount, note)
            )
            row = await cur.fetchone()
            lending_id = row[0]

        await conn.execute(
            "INSERT INTO lending_transactions(lending_id,type,amount,account_id,note,date) VALUES(?,'lent',?,?,?,?)",
            (lending_id, amount, acc["id"], note, date or _today())
        )
        await conn.execute("UPDATE accounts SET balance=balance-? WHERE id=?", (amount, acc["id"]))
        new_bal = float((await _one(conn, "SELECT balance FROM accounts WHERE id=?", (acc["id"],)))["balance"])
        pending_row = await _one(conn, "SELECT total_lent-total_returned as p FROM lendings WHERE id=?", (lending_id,))
        pending = float(pending_row["p"])
        return {
            "success": True,
            "message": f"✅ Rs{amount} lent to {person_name}",
            "account": acc["display_name"],
            "new_balance": new_bal,
            "total_pending_from": person_name,
            "pending_amount": pending
        }


@mcp.tool
async def record_repayment(person_name: str, amount: float, account: str = "", note: str = "", date: str = "") -> dict:
    """Record when a friend returns money. Adds back to your account."""
    async with get_db() as conn:
        lending = await _one(conn, "SELECT * FROM lendings WHERE lower(person_name)=lower(?)", (person_name,))
        if not lending:
            return {"error": f"No lending record for '{person_name}'."}
        pending = float(lending["total_lent"]) - float(lending["total_returned"])
        if amount > pending + 0.01:
            return {"error": f"{person_name} only owes Rs{pending:.2f}, but you entered Rs{amount}."}

        if not account.strip():
            real_accounts = await _list_real_accounts(conn)
            if len(real_accounts) > 1:
                resp = _ambiguity_response(real_accounts)
                resp["question"] = f"Which account did {person_name} return the money to?"
                return resp

        acc = await _resolve_account(conn, account) if account.strip() else await _default_account(conn)
        if not acc:
            return {"error": "No account found."}

        await conn.execute(
            "UPDATE lendings SET total_returned=total_returned+? WHERE id=?",
            (amount, lending["id"])
        )
        await conn.execute(
            "INSERT INTO lending_transactions(lending_id,type,amount,account_id,note,date) VALUES(?,'returned',?,?,?,?)",
            (lending["id"], amount, acc["id"], note, date or _today())
        )
        await conn.execute("UPDATE accounts SET balance=balance+? WHERE id=?", (amount, acc["id"]))
        new_bal = float((await _one(conn, "SELECT balance FROM accounts WHERE id=?", (acc["id"],)))["balance"])
        still_pending = round(pending - amount, 2)
        return {
            "success": True,
            "message": f"✅ Rs{amount} received from {person_name}",
            "account": acc["display_name"],
            "new_balance": new_bal,
            "still_pending": still_pending,
            "fully_settled": still_pending <= 0
        }


@mcp.tool
async def list_lendings(include_settled: bool = False) -> list[dict]:
    """List all people you've lent money to with pending amounts."""
    async with get_db() as conn:
        q = "SELECT id,person_name,total_lent,total_returned,(total_lent-total_returned) as pending,note,created_at FROM lendings"
        if not include_settled:
            q += " WHERE (total_lent-total_returned)>0"
        q += " ORDER BY pending DESC"
        rows = await _all(conn, q)
        return [{
            **r,
            "status": "✅ Settled" if float(r["pending"]) <= 0 else f"Rs{float(r['pending']):.2f} pending"
        } for r in rows]


@mcp.tool
async def lending_history(person_name: str) -> dict:
    """Full lending/repayment history for a specific person."""
    async with get_db() as conn:
        lending = await _one(conn, "SELECT * FROM lendings WHERE lower(person_name)=lower(?)", (person_name,))
        if not lending:
            return {"error": f"No record for '{person_name}'."}
        txns = await _all(conn, """
            SELECT lt.type,lt.amount,lt.date,lt.note,a.display_name as account,a.nickname
            FROM lending_transactions lt LEFT JOIN accounts a ON lt.account_id=a.id
            WHERE lt.lending_id=? ORDER BY lt.date DESC
        """, (lending["id"],))
        return {
            "person": person_name,
            "total_lent": float(lending["total_lent"]),
            "total_returned": float(lending["total_returned"]),
            "pending": float(lending["total_lent"]) - float(lending["total_returned"]),
            "transactions": txns
        }


# ══════════════════════════════════════════════════════════════════════════════
# TOOLS: UPI
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool
async def generate_upi_link(upi_id: str, amount: float, name: str = "", note: str = "") -> dict:
    """Generate a UPI deep link — opens PhonePe / GPay / Paytm with pre-filled details."""
    link = f"upi://pay?pa={upi_id}&am={amount}&cu=INR"
    if name:
        link += f"&pn={name.replace(' ', '%20')}"
    if note:
        link += f"&tn={note.replace(' ', '%20')}"
    return {
        "upi_link": link, "upi_id": upi_id, "amount": amount,
        "note": "Tap to open in PhonePe/GPay/Paytm. Approve payment manually.",
        "next_step": f"After paying, call add_expense(amount={amount}, upi_id='{upi_id}') to log it."
    }


# ══════════════════════════════════════════════════════════════════════════════
# TOOLS: ANALYTICS
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool
async def monthly_summary(year: int = 0, month: int = 0) -> dict:
    """Income, expense, savings summary for a month (defaults to current month)."""
    now = dt.datetime.now()
    y, m = year or now.year, month or now.month
    start, end = f"{y}-{m:02d}-01", f"{y}-{m:02d}-31"
    async with get_db() as conn:
        income_row  = await _one(conn, "SELECT COALESCE(SUM(amount),0) as t FROM transactions WHERE type='income'  AND date BETWEEN ? AND ?", (start, end))
        expense_row = await _one(conn, "SELECT COALESCE(SUM(amount),0) as t FROM transactions WHERE type='expense' AND date BETWEEN ? AND ?", (start, end))
        income  = float(income_row["t"])
        expense = float(expense_row["t"])
        top_cats = await _all(conn, """
            SELECT c.name,c.icon,SUM(t.amount) as total,COUNT(*) as count
            FROM transactions t JOIN categories c ON t.category_id=c.id
            WHERE t.type='expense' AND t.date BETWEEN ? AND ?
            GROUP BY c.id,c.name,c.icon ORDER BY total DESC LIMIT 5
        """, (start, end))
        by_method = await _all(conn, """
            SELECT payment_method,SUM(amount) as total,COUNT(*) as count
            FROM transactions WHERE type='expense' AND date BETWEEN ? AND ?
            GROUP BY payment_method ORDER BY total DESC
        """, (start, end))
        by_account = await _all(conn, """
            SELECT a.nickname, a.display_name, a.owner_name, SUM(t.amount) as spent, COUNT(*) as count
            FROM transactions t JOIN accounts a ON t.account_id=a.id
            WHERE t.type='expense' AND t.date BETWEEN ? AND ?
            GROUP BY a.id, a.nickname, a.display_name, a.owner_name ORDER BY spent DESC
        """, (start, end))
        pending_row = await _one(conn, "SELECT COALESCE(SUM(total_lent-total_returned),0) as t FROM lendings")
        pending_lent = float(pending_row["t"])
        return {
            "period": f"{y}-{m:02d}",
            "total_income": round(income, 2),
            "total_expense": round(expense, 2),
            "net_savings": round(income - expense, 2),
            "savings_rate": f"{(income-expense)/income*100:.1f}%" if income else "N/A",
            "top_categories": top_cats,
            "by_payment_method": by_method,
            "by_account": by_account,
            "pending_recoveries": round(pending_lent, 2)
        }


@mcp.tool
async def category_breakdown(period: str = "month", year: int = 0, month: int = 0) -> list[dict]:
    """Spending breakdown by category for month / week / year."""
    now = dt.datetime.now()
    y, m = year or now.year, month or now.month
    if period == "month":
        start, end = f"{y}-{m:02d}-01", f"{y}-{m:02d}-31"
    elif period == "week":
        today = dt.date.today()
        start = (today - dt.timedelta(days=today.weekday())).isoformat()
        end = today.isoformat()
    else:
        start, end = f"{y}-01-01", f"{y}-12-31"
    async with get_db() as conn:
        total_row = await _one(conn, "SELECT COALESCE(SUM(amount),0) as t FROM transactions WHERE type='expense' AND date BETWEEN ? AND ?", (start, end))
        total = float(total_row["t"])
        rows = await _all(conn, """
            SELECT c.name,c.icon,SUM(t.amount) as total,COUNT(*) as tx_count
            FROM transactions t JOIN categories c ON t.category_id=c.id
            WHERE t.type='expense' AND t.date BETWEEN ? AND ?
            GROUP BY c.id,c.name,c.icon ORDER BY total DESC
        """, (start, end))
        return [{**r, "percentage": f"{float(r['total'])/total*100:.1f}%" if total else "0%"} for r in rows]


@mcp.tool
async def spending_anomalies() -> list[dict]:
    """Detect categories where this month's spending is 30%+ above your historical average."""
    async with get_db() as conn:
        now = dt.datetime.now()
        cm = f"{now.year}-{now.month:02d}"
        rows = await _all(conn, """
            SELECT c.name, c.icon,
                   SUM(CASE WHEN strftime('%Y-%m', t.date)=? THEN t.amount ELSE 0 END) as current_spend,
                   AVG(mt.total) as avg_past
            FROM transactions t JOIN categories c ON t.category_id=c.id
            JOIN (
                SELECT category_id, strftime('%Y-%m', date) as ym, SUM(amount) as total
                FROM transactions WHERE type='expense'
                GROUP BY category_id, ym
            ) mt ON mt.category_id=t.category_id AND mt.ym!=?
            WHERE t.type='expense'
            GROUP BY c.id, c.name, c.icon
            HAVING SUM(CASE WHEN strftime('%Y-%m', t.date)=? THEN t.amount ELSE 0 END)>0
               AND AVG(mt.total)>0
        """, (cm, cm, cm))
        return sorted([{
            "category": r["name"], "icon": r["icon"],
            "this_month": round(float(r["current_spend"]), 2),
            "avg_past": round(float(r["avg_past"]), 2),
            "overspend": round(float(r["current_spend"]) - float(r["avg_past"]), 2),
            "increase": f"{(float(r['current_spend'])/float(r['avg_past'])-1)*100:.0f}%",
        } for r in rows if float(r["current_spend"]) > float(r["avg_past"]) * 1.3],
            key=lambda x: x["overspend"], reverse=True)


@mcp.tool
async def financial_health_score() -> dict:
    """Calculate a 0-100 financial health score with breakdown."""
    now = dt.datetime.now()
    start, end = f"{now.year}-{now.month:02d}-01", f"{now.year}-{now.month:02d}-31"
    async with get_db() as conn:
        income_row  = await _one(conn, "SELECT COALESCE(SUM(amount),0) as t FROM transactions WHERE type='income'  AND date BETWEEN ? AND ?", (start, end))
        expense_row = await _one(conn, "SELECT COALESCE(SUM(amount),0) as t FROM transactions WHERE type='expense' AND date BETWEEN ? AND ?", (start, end))
        income  = float(income_row["t"])
        expense = float(expense_row["t"])
        budgets = await _all(conn, """
            SELECT b.amount as budget, COALESCE(SUM(t.amount),0) as spent FROM budgets b
            LEFT JOIN transactions t ON t.category_id=b.category_id
                AND t.date BETWEEN ? AND ? AND t.type='expense'
            WHERE b.period='monthly' GROUP BY b.id, b.amount
        """, (start, end))
        sr = (income - expense) / income if income else 0
        ss = min(100, max(0, sr * 200))
        bs = (sum(1 for b in budgets if float(b["spent"]) <= float(b["budget"])) / len(budgets) * 100) if budgets else 50
        total = round(ss * 0.5 + bs * 0.5)
        if total >= 80:   r, tip = "Excellent 🌟", "Consider investing your surplus!"
        elif total >= 60: r, tip = "Good 👍",       "Small tweaks can push you to excellent."
        elif total >= 40: r, tip = "Fair ⚠️",        "Review top categories and set budgets."
        else:             r, tip = "Needs Work 🔴",  "Start tracking every expense and set a savings goal."
        return {
            "score": total, "rating": r,
            "savings_rate": f"{sr*100:.1f}%",
            "savings_score": round(ss),
            "budget_score": round(bs),
            "tip": tip
        }


@mcp.tool
async def predict_monthly_expense(category: str = "") -> dict:
    """Predict next month's expense based on 3-month rolling average."""
    async with get_db() as conn:
        if category:
            cat = await _one(conn, "SELECT id FROM categories WHERE lower(name) LIKE lower(?)", (f"%{category}%",))
            if not cat:
                return {"error": f"Category '{category}' not found."}
            rows = await _all(conn, """
                SELECT strftime('%Y-%m', date) as month, SUM(amount) as total
                FROM transactions WHERE type='expense' AND category_id=?
                GROUP BY month ORDER BY month DESC LIMIT 3
            """, (cat["id"],))
        else:
            rows = await _all(conn, """
                SELECT strftime('%Y-%m', date) as month, SUM(amount) as total
                FROM transactions WHERE type='expense'
                GROUP BY month ORDER BY month DESC LIMIT 3
            """)
        if not rows:
            return {"error": "Not enough data to predict."}
        totals = [float(r["total"]) for r in rows]
        avg = sum(totals) / len(totals)
        trend = totals[0] - totals[-1] if len(totals) > 1 else 0
        return {
            "category": category or "All",
            "prediction": round(avg + trend * 0.2, 2),
            "based_on_months": len(totals),
            "history": rows,
            "trend": "📈 increasing" if trend > 0 else "📉 decreasing" if trend < 0 else "➡️ stable"
        }


# ══════════════════════════════════════════════════════════════════════════════
# TOOLS: BUDGETS
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool
async def set_budget(category: str, amount: float, period: str = "monthly") -> dict:
    """Set a spending budget for a category."""
    async with get_db() as conn:
        cat_id = await _get_or_create_category(conn, category)
        await conn.execute("DELETE FROM budgets WHERE category_id=? AND period=?", (cat_id, period))
        await conn.execute(
            "INSERT INTO budgets(category_id,amount,period,start_date) VALUES(?,?,?,?)",
            (cat_id, amount, period, _today())
        )
        return {"success": True, "message": f"✅ Budget Rs{amount}/{period} set for '{category}'."}


@mcp.tool
async def check_budgets() -> list[dict]:
    """Check all budgets vs actual spending this month."""
    now = dt.datetime.now()
    start, end = f"{now.year}-{now.month:02d}-01", f"{now.year}-{now.month:02d}-31"
    async with get_db() as conn:
        rows = await _all(conn, """
            SELECT c.name,c.icon,b.amount as budget,COALESCE(SUM(t.amount),0) as spent
            FROM budgets b JOIN categories c ON b.category_id=c.id
            LEFT JOIN transactions t ON t.category_id=b.category_id
                AND t.date BETWEEN ? AND ? AND t.type='expense'
            WHERE b.period='monthly'
            GROUP BY b.id,b.amount,c.name,c.icon
            ORDER BY (COALESCE(SUM(t.amount),0) * 1.0 / b.amount) DESC
        """, (start, end))
        return [{
            **r,
            "remaining": round(float(r["budget"]) - float(r["spent"]), 2),
            "used_pct": f"{float(r['spent'])/float(r['budget'])*100:.1f}%",
            "status": "🔴 Over budget" if float(r["spent"]) > float(r["budget"])
                      else "⚠️ Warning" if float(r["spent"]) > float(r["budget"]) * 0.8
                      else "✅ On track"
        } for r in rows]


# ══════════════════════════════════════════════════════════════════════════════
# TOOLS: SAVINGS GOALS
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool
async def add_savings_goal(name: str, target: float, deadline: str = "", note: str = "") -> dict:
    """Create a savings goal (e.g. 'New Bike', 'Emergency Fund')."""
    async with get_db() as conn:
        cur = await conn.execute(
            "INSERT INTO savings_goals(name,target_amount,deadline,note) VALUES(?,?,?,?) RETURNING id",
            (name, target, deadline or None, note)
        )
        row = await cur.fetchone()
        return {"success": True, "goal_id": row[0], "message": f"✅ Goal '{name}' → Rs{target}"}


@mcp.tool
async def update_savings_goal(goal_id: int, add_amount: float) -> dict:
    """Add money saved toward a goal."""
    async with get_db() as conn:
        goal = await _one(conn, "SELECT * FROM savings_goals WHERE id=?", (goal_id,))
        if not goal:
            return {"error": f"Goal #{goal_id} not found."}
        new_saved = float(goal["saved_amount"]) + add_amount
        await conn.execute("UPDATE savings_goals SET saved_amount=? WHERE id=?", (new_saved, goal_id))
        return {
            "success": True, "goal": goal["name"],
            "saved": round(new_saved, 2), "target": float(goal["target_amount"]),
            "progress": f"{new_saved/float(goal['target_amount'])*100:.1f}%",
            "remaining": round(float(goal["target_amount"]) - new_saved, 2),
            "achieved": new_saved >= float(goal["target_amount"])
        }


@mcp.tool
async def list_savings_goals() -> list[dict]:
    """List all savings goals with progress."""
    async with get_db() as conn:
        rows = await _all(conn, "SELECT * FROM savings_goals ORDER BY created_at DESC")
        return [{
            **r,
            "progress_pct": f"{float(r['saved_amount'])/float(r['target_amount'])*100:.1f}%",
            "remaining": round(float(r["target_amount"]) - float(r["saved_amount"]), 2),
            "status": "🎉 Achieved!" if float(r["saved_amount"]) >= float(r["target_amount"]) else "⏳ In Progress"
        } for r in rows]


# ══════════════════════════════════════════════════════════════════════════════
# TOOLS: LOANS & SUBSCRIPTIONS
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool
async def add_loan(name: str, principal: float, interest_rate: float = 0, emi_amount: float = 0,
                   due_day: int = 1, lender: str = "", note: str = "") -> dict:
    """Track a loan or EMI."""
    async with get_db() as conn:
        cur = await conn.execute(
            "INSERT INTO loans(name,principal,remaining,interest_rate,emi_amount,due_day,lender,note) VALUES(?,?,?,?,?,?,?,?) RETURNING id",
            (name, principal, principal, interest_rate, emi_amount, due_day, lender, note)
        )
        row = await cur.fetchone()
        return {"success": True, "loan_id": row[0], "message": f"✅ Loan '{name}' Rs{principal} tracked."}


@mcp.tool
async def pay_emi(loan_id: int, amount: float = 0, account: str = "") -> dict:
    """Record an EMI payment and deduct from account."""
    async with get_db() as conn:
        loan = await _one(conn, "SELECT * FROM loans WHERE id=?", (loan_id,))
        if not loan:
            return {"error": f"Loan #{loan_id} not found."}
        payment = amount or float(loan["emi_amount"])

        if not account.strip():
            real_accounts = await _list_real_accounts(conn)
            if len(real_accounts) > 1:
                resp = _ambiguity_response(real_accounts)
                resp["question"] = f"Which account did you pay EMI for '{loan['name']}' from?"
                return resp

        acc = await _resolve_account(conn, account) if account.strip() else await _default_account(conn)
        if acc and float(acc["balance"]) >= payment:
            await conn.execute("UPDATE accounts SET balance=balance-? WHERE id=?", (payment, acc["id"]))

        new_remaining = max(0, float(loan["remaining"]) - payment)
        await conn.execute("UPDATE loans SET remaining=? WHERE id=?", (new_remaining, loan_id))
        return {
            "success": True, "loan": loan["name"], "paid": payment,
            "remaining": round(new_remaining, 2), "cleared": new_remaining == 0,
            "account_debited": acc["display_name"] if acc else "Unknown"
        }


@mcp.tool
async def add_subscription(name: str, amount: float, billing_cycle: str, next_due: str,
                            category: str = "Entertainment", note: str = "") -> dict:
    """Track a recurring subscription (Netflix, Spotify, etc.)."""
    async with get_db() as conn:
        cat_id = await _get_or_create_category(conn, category)
        cur = await conn.execute(
            "INSERT INTO subscriptions(name,amount,billing_cycle,next_due,category_id,note) VALUES(?,?,?,?,?,?) RETURNING id",
            (name, amount, billing_cycle, next_due, cat_id, note)
        )
        row = await cur.fetchone()
        return {"success": True, "sub_id": row[0], "message": f"✅ '{name}' Rs{amount}/{billing_cycle} tracked."}


@mcp.tool
async def upcoming_bills(days_ahead: int = 7) -> list[dict]:
    """Get subscriptions and EMIs due in the next N days."""
    today = dt.date.today()
    future = (today + dt.timedelta(days=days_ahead)).isoformat()
    async with get_db() as conn:
        subs = await _all(conn, """
            SELECT name, amount, billing_cycle, next_due, 'subscription' as type
            FROM subscriptions WHERE next_due BETWEEN ? AND ? ORDER BY next_due
        """, (today.isoformat(), future))
        loans = await _all(conn, """
            SELECT name, emi_amount as amount, 'monthly' as billing_cycle,
                   date(
                       strftime('%Y-%m', 'now') || '-' || printf('%02d', due_day)
                   ) as next_due,
                   'loan_emi' as type
            FROM loans WHERE remaining > 0
        """)
        return subs + loans


# ══════════════════════════════════════════════════════════════════════════════
# TOOLS: EXPORT
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool
async def export_to_csv(start_date: str = "", end_date: str = "", filepath: str = "") -> dict:
    """Export all transactions to a CSV file."""
    out = filepath or f"/tmp/expenses_{dt.datetime.now().strftime('%Y%m%d_%H%M')}.csv"
    async with get_db() as conn:
        q = """
            SELECT t.id,t.date,t.type,t.amount,t.payment_method,t.description,t.note,
                   c.name as category,a.display_name as account,a.nickname,a.bank_name,
                   a.owner_name,pi.identifier as instrument,pi.label as instrument_label,t.tags
            FROM transactions t
            LEFT JOIN categories c ON t.category_id=c.id
            LEFT JOIN accounts a ON t.account_id=a.id
            LEFT JOIN payment_instruments pi ON t.instrument_id=pi.id
            WHERE 1=1
        """
        params = []
        if start_date: q += " AND t.date>=?"; params.append(start_date)
        if end_date:   q += " AND t.date<=?"; params.append(end_date)
        q += " ORDER BY t.date DESC"
        rows = await _all(conn, q, params)

    fieldnames = ["id","date","type","amount","payment_method","description","note",
                  "category","account","nickname","bank_name","owner_name","instrument","instrument_label","tags"]
    with open(out, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    return {"success": True, "file": out, "rows_exported": len(rows)}


# ══════════════════════════════════════════════════════════════════════════════
# RESOURCES
# ══════════════════════════════════════════════════════════════════════════════

@mcp.resource("config://accounts")
async def resource_accounts() -> list[dict]:
    """All accounts with linked instruments — load before transactions."""
    return await list_accounts()

@mcp.resource("config://categories")
async def resource_categories() -> list[dict]:
    """All categories and sub-categories."""
    return await list_categories()

@mcp.resource("config://instruments")
async def resource_instruments() -> list[dict]:
    """All linked payment instruments (UPI IDs, cards) across all accounts."""
    return await list_payment_instruments()

@mcp.resource("dashboard://summary")
async def resource_dashboard() -> dict:
    """Full dashboard snapshot."""
    return {
        "monthly": await monthly_summary(),
        "net_worth": await net_worth(),
        "budgets": await check_budgets(),
        "goals": await list_savings_goals(),
        "lendings": await list_lendings()
    }


# ══════════════════════════════════════════════════════════════════════════════
# PROMPTS
# ══════════════════════════════════════════════════════════════════════════════

@mcp.prompt
def analyze_spending(month: str = "") -> str:
    period = month or dt.datetime.now().strftime("%Y-%m")
    return f"Analyze my spending for {period}. Use monthly_summary, category_breakdown, spending_anomalies. Identify top 3 overspent areas and give 3 actionable saving tips."

@mcp.prompt
def savings_plan(goal_name: str, target_amount: float) -> str:
    return f"I want to save Rs{target_amount} for '{goal_name}'. Check monthly_summary. Create a monthly savings plan, suggest which categories to cut, and estimate months needed."

@mcp.prompt
def financial_review() -> str:
    return "Do a complete financial review. Use: financial_health_score, monthly_summary, check_budgets, spending_anomalies, upcoming_bills, list_lendings. Give score, wins, areas to improve, pending recoveries, upcoming bills, and 3 action items."

@mcp.prompt
def debt_payoff_strategy() -> str:
    return "Review all active loans. Based on net_worth and monthly surplus, suggest avalanche vs snowball strategy. List by priority and estimate payoff timeline."

@mcp.prompt
def recover_money(person_name: str) -> str:
    return f"Check lending_history for '{person_name}'. How much do they owe and for how long? Draft a short, friendly WhatsApp reminder message I can send."

@mcp.prompt
def account_health_check() -> str:
    return "Run a full account health check: list_accounts, check_budgets, upcoming_bills, spending_anomalies, list_lendings. Highlight any accounts with low balance, overdue bills, or unusual spending."


# ══════════════════════════════════════════════════════════════════════════════
# ENTRY POINT
# ══════════════════════════════════════════════════════════════════════════════
if __name__ == "__main__":
    mcp.run(
        transport="http",
        host="0.0.0.0",
        port=8000,
    )