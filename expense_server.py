"""
EXPENSE TRACKER MCP SERVER v4
FastMCP v3 | PostgreSQL / Supabase backend

Key improvements over v3:
- Account setup wizard: prompts for nickname, UPI ID, linked cards
- Payment instruments (UPI IDs, debit/credit cards) stored per account
- Ambiguous payment detection: asks "which account?" when multiple exist
- All card/UPI transactions correctly reflected in the linked bank balance
- Smart account resolution with conflict detection
- Nickname-first UX throughout
"""

import os, csv, datetime as dt, json
from typing import Optional
from contextlib import contextmanager
from dotenv import load_dotenv
import psycopg2, psycopg2.extras
from fastmcp import FastMCP

load_dotenv()

# ── Server ────────────────────────────────────────────────────────────────────
mcp = FastMCP(
    name="Expense Tracker",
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

# ── Helpers ───────────────────────────────────────────────────────────────────

def is_inspect_mode():
    return os.getenv("FASTMCP_INSPECT") == "1"

# ── DB context ────────────────────────────────────────────────────────────────

@contextmanager
def get_db():
    # Skip DB connection during build/inspect phase
    if is_inspect_mode():
        raise RuntimeError("DB not available during inspect")
    db_url = os.getenv("DATABASE_URL")
    if not db_url:
        raise RuntimeError("DATABASE_URL is not set")
    conn = psycopg2.connect(
        db_url,
        cursor_factory=psycopg2.extras.RealDictCursor
    )
    conn.autocommit = False
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
        
def _run(conn, sql, params=None):
    cur = conn.cursor()
    cur.execute(sql, params or ())
    return cur

def _one(conn, sql, params=None):
    return _run(conn, sql, params).fetchone()

def _all(conn, sql, params=None):
    return _run(conn, sql, params).fetchall()

def _rows(rows) -> list[dict]:
    return [dict(r) for r in rows] if rows else []

def _today() -> str:
    return dt.date.today().isoformat()

# ── init_db ───────────────────────────────────────────────────────────────────
def init_db():
    with get_db() as conn:
        _run(conn, """
        CREATE TABLE IF NOT EXISTS accounts (
            id              SERIAL PRIMARY KEY,
            bank_name       TEXT NOT NULL,
            nickname        TEXT,                          -- e.g. "My BOB", "Mom HDFC"
            display_name    TEXT NOT NULL,
            account_type    TEXT NOT NULL CHECK(account_type IN
                            ('savings','current','cash','credit_card','wallet','upi')),
            balance         NUMERIC(14,2) DEFAULT 0,
            currency        TEXT DEFAULT 'INR',
            is_default      BOOLEAN DEFAULT FALSE,
            is_own          BOOLEAN DEFAULT TRUE,          -- FALSE for family/shared accounts
            owner_name      TEXT,                          -- e.g. "Mom", "Dad", "Self"
            credit_limit    NUMERIC(14,2),                 -- for credit_card type
            created_at      TIMESTAMPTZ DEFAULT NOW()
        )""")

        # Payment instruments: each UPI ID or card linked to an account
        _run(conn, """
        CREATE TABLE IF NOT EXISTS payment_instruments (
            id           SERIAL PRIMARY KEY,
            account_id   INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
            type         TEXT NOT NULL CHECK(type IN ('upi','debit_card','credit_card','net_banking')),
            identifier   TEXT NOT NULL,        -- UPI: 'harsh@okaxis'; card: last 4 digits '4242'; net: 'HDFC NB'
            label        TEXT,                 -- friendly label e.g. 'GPay UPI', 'Visa Debit *4242'
            is_primary   BOOLEAN DEFAULT FALSE,
            created_at   TIMESTAMPTZ DEFAULT NOW(),
            UNIQUE(account_id, identifier)
        )""")

        _run(conn, """
        CREATE TABLE IF NOT EXISTS categories (
            id        SERIAL PRIMARY KEY,
            name      TEXT NOT NULL UNIQUE,
            parent_id INTEGER REFERENCES categories(id),
            icon      TEXT DEFAULT '📦'
        )""")

        _run(conn, """
        CREATE TABLE IF NOT EXISTS transactions (
            id                  SERIAL PRIMARY KEY,
            type                TEXT NOT NULL CHECK(type IN ('expense','income','transfer')),
            amount              NUMERIC(14,2) NOT NULL CHECK(amount > 0),
            category_id         INTEGER REFERENCES categories(id),
            account_id          INTEGER NOT NULL REFERENCES accounts(id),
            to_account_id       INTEGER REFERENCES accounts(id),
            payment_method      TEXT DEFAULT 'cash' CHECK(payment_method IN
                                ('cash','upi','debit_card','credit_card','net_banking','other')),
            instrument_id       INTEGER REFERENCES payment_instruments(id),  -- which card/UPI was used
            description         TEXT,
            note                TEXT,
            date                DATE NOT NULL DEFAULT CURRENT_DATE,
            is_recurring        BOOLEAN DEFAULT FALSE,
            recurring_freq      TEXT CHECK(recurring_freq IN ('daily','weekly','monthly','yearly')),
            tags                TEXT,
            created_at          TIMESTAMPTZ DEFAULT NOW()
        )""")

        _run(conn, """
        CREATE TABLE IF NOT EXISTS budgets (
            id          SERIAL PRIMARY KEY,
            category_id INTEGER REFERENCES categories(id),
            amount      NUMERIC(14,2) NOT NULL,
            period      TEXT NOT NULL CHECK(period IN ('monthly','weekly','yearly')),
            start_date  DATE NOT NULL
        )""")

        _run(conn, """
        CREATE TABLE IF NOT EXISTS savings_goals (
            id            SERIAL PRIMARY KEY,
            name          TEXT NOT NULL,
            target_amount NUMERIC(14,2) NOT NULL,
            saved_amount  NUMERIC(14,2) DEFAULT 0,
            deadline      DATE,
            note          TEXT,
            created_at    TIMESTAMPTZ DEFAULT NOW()
        )""")

        _run(conn, """
        CREATE TABLE IF NOT EXISTS loans (
            id            SERIAL PRIMARY KEY,
            name          TEXT NOT NULL,
            principal     NUMERIC(14,2) NOT NULL,
            remaining     NUMERIC(14,2) NOT NULL,
            emi_amount    NUMERIC(14,2),
            interest_rate NUMERIC(6,3),
            due_day       INTEGER,
            lender        TEXT,
            note          TEXT,
            created_at    TIMESTAMPTZ DEFAULT NOW()
        )""")

        _run(conn, """
        CREATE TABLE IF NOT EXISTS subscriptions (
            id            SERIAL PRIMARY KEY,
            name          TEXT NOT NULL,
            amount        NUMERIC(14,2) NOT NULL,
            billing_cycle TEXT NOT NULL CHECK(billing_cycle IN ('monthly','yearly','weekly')),
            next_due      DATE NOT NULL,
            category_id   INTEGER REFERENCES categories(id),
            note          TEXT
        )""")

        _run(conn, """
        CREATE TABLE IF NOT EXISTS lendings (
            id             SERIAL PRIMARY KEY,
            person_name    TEXT NOT NULL,
            total_lent     NUMERIC(14,2) NOT NULL DEFAULT 0,
            total_returned NUMERIC(14,2) NOT NULL DEFAULT 0,
            note           TEXT,
            created_at     TIMESTAMPTZ DEFAULT NOW()
        )""")

        _run(conn, """
        CREATE TABLE IF NOT EXISTS lending_transactions (
            id         SERIAL PRIMARY KEY,
            lending_id INTEGER NOT NULL REFERENCES lendings(id),
            type       TEXT NOT NULL CHECK(type IN ('lent','returned')),
            amount     NUMERIC(14,2) NOT NULL CHECK(amount > 0),
            account_id INTEGER REFERENCES accounts(id),
            note       TEXT,
            date       DATE DEFAULT CURRENT_DATE,
            created_at TIMESTAMPTZ DEFAULT NOW()
        )""")

        # Seed root categories
        for cid, name, icon in [
            (1,'Food & Dining','🍽️'),(2,'Transport','🚗'),(3,'Shopping','🛍️'),
            (4,'Bills & Utilities','💡'),(5,'Health','🏥'),(6,'Entertainment','🎬'),
            (7,'Education','📚'),(8,'Travel','✈️'),(9,'Salary','💼'),
            (10,'Freelance','💻'),(11,'Investment','📈'),(12,'Other','📦'),(13,'Lending','🤝'),
        ]:
            _run(conn, "INSERT INTO categories(id,name,icon) VALUES(%s,%s,%s) ON CONFLICT(id) DO NOTHING", (cid,name,icon))

        _run(conn, "SELECT setval('categories_id_seq', GREATEST((SELECT MAX(id) FROM categories), 13))")

        for name, pid, icon in [
            ('Groceries',1,'🛒'),('Restaurant',1,'🍜'),('Swiggy/Zomato',1,'📱'),
            ('Petrol',2,'⛽'),('Auto/Taxi',2,'🛺'),('Metro/Bus',2,'🚌'),
            ('Electricity',4,'⚡'),('Internet',4,'🌐'),('Mobile Recharge',4,'📶'),
        ]:
            _run(conn, "INSERT INTO categories(name,parent_id,icon) VALUES(%s,%s,%s) ON CONFLICT(name) DO NOTHING", (name,pid,icon))

        # Default cash wallet (always present, no bank)
        _run(conn, """
            INSERT INTO accounts(bank_name,nickname,display_name,account_type,balance,is_default,is_own,owner_name)
            VALUES('Cash','Wallet','Cash Wallet','cash',0,FALSE,TRUE,'Self')
            ON CONFLICT DO NOTHING
        """)

    print("✅ PostgreSQL DB ready (Supabase) — v4 schema")


# ══════════════════════════════════════════════════════════════════════════════
# INTERNAL HELPERS
# ══════════════════════════════════════════════════════════════════════════════

def _resolve_account(conn, hint: str):
    """
    Smart account resolution:
    1. Exact nickname match (case-insensitive)
    2. Partial nickname / display_name / bank_name match
    3. Match by owner_name (e.g. "mom", "dad")
    Returns None if not found.
    """
    p = f"%{hint.lower()}%"
    # Priority 1: exact nickname
    row = _one(conn, "SELECT * FROM accounts WHERE lower(nickname)=lower(%s) LIMIT 1", (hint,))
    if row: return row
    # Priority 2: partial match across key fields + owner_name
    return _one(conn, """
        SELECT * FROM accounts
        WHERE lower(nickname) LIKE %s
           OR lower(display_name) LIKE %s
           OR lower(bank_name) LIKE %s
           OR lower(owner_name) LIKE %s
        ORDER BY is_default DESC LIMIT 1
    """, (p, p, p, p))


def _resolve_by_instrument(conn, identifier: str):
    """Resolve account by UPI ID or card last-4 digits."""
    p = f"%{identifier.lower()}%"
    row = _one(conn, """
        SELECT a.*, pi.id as instrument_id, pi.type as instrument_type, pi.label as instrument_label
        FROM payment_instruments pi
        JOIN accounts a ON pi.account_id = a.id
        WHERE lower(pi.identifier) LIKE %s
        LIMIT 1
    """, (p,))
    return row


def _get_or_create_category(conn, name: str, parent_hint: str = "") -> int:
    row = _one(conn, "SELECT id FROM categories WHERE lower(name) LIKE lower(%s)", (f"%{name}%",))
    if row: return row["id"]
    parent_id = None
    if parent_hint:
        p = _one(conn, "SELECT id FROM categories WHERE lower(name) LIKE lower(%s)", (f"%{parent_hint}%",))
        parent_id = p["id"] if p else None
    cur = _run(conn, "INSERT INTO categories(name,parent_id) VALUES(%s,%s) RETURNING id", (name, parent_id))
    return cur.fetchone()["id"]


def _default_account(conn):
    return _one(conn, "SELECT * FROM accounts WHERE is_default=TRUE LIMIT 1") or \
           _one(conn, "SELECT * FROM accounts WHERE account_type != 'cash' LIMIT 1") or \
           _one(conn, "SELECT * FROM accounts LIMIT 1")


def _list_real_accounts(conn) -> list:
    """All accounts except cash wallet — used for ambiguity checks."""
    return _all(conn, """
        SELECT * FROM accounts
        WHERE account_type != 'cash'
        ORDER BY is_default DESC, owner_name, nickname
    """)


def _ambiguity_response(accounts: list) -> dict:
    """
    Returns a structured response asking the user to clarify which account.
    The AI should surface this as a question to the user.
    """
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


def _get_account_instruments(conn, account_id: int) -> list:
    return _rows(_all(conn, """
        SELECT id, type, identifier, label, is_primary
        FROM payment_instruments WHERE account_id=%s ORDER BY is_primary DESC
    """, (account_id,)))


# ══════════════════════════════════════════════════════════════════════════════
# TOOLS: ACCOUNT SETUP WIZARD
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool
def setup_bank_account(
    bank_name: str,
    account_type: str = "savings",
    nickname: str = "",
    owner_name: str = "Self",
    initial_balance: float = 0,
    make_default: bool = True,
    # UPI
    upi_id_1: str = "",
    upi_label_1: str = "Primary UPI",
    upi_id_2: str = "",
    upi_label_2: str = "Secondary UPI",
    # Debit cards (store last 4 digits only — never full number)
    debit_card_last4_1: str = "",
    debit_card_label_1: str = "Debit Card",
    debit_card_last4_2: str = "",
    debit_card_label_2: str = "Second Debit Card",
    # Credit cards (separate account balance tracking)
    credit_card_last4: str = "",
    credit_card_label: str = "Credit Card",
    credit_limit: float = 0,
    # Net banking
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

    display = f"{nickname} ({bank_name})" if nickname else bank_name
    is_own = owner_name.lower() in ("self", "me", "mine", "myself", "")

    with get_db() as conn:
        if make_default:
            _run(conn, "UPDATE accounts SET is_default=FALSE")

        cur = _run(conn, """
            INSERT INTO accounts(bank_name,nickname,display_name,account_type,balance,is_default,is_own,owner_name)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id
        """, (bank_name, nickname, display, account_type, initial_balance, make_default, is_own, owner_name))
        acc_id = cur.fetchone()["id"]

        instruments_added = []

        # Add UPI IDs
        for upi_id, label in [(upi_id_1, upi_label_1), (upi_id_2, upi_label_2)]:
            if upi_id.strip():
                _run(conn, """
                    INSERT INTO payment_instruments(account_id, type, identifier, label, is_primary)
                    VALUES(%s, 'upi', %s, %s, %s)
                    ON CONFLICT(account_id, identifier) DO NOTHING
                """, (acc_id, upi_id.strip().lower(), label, not instruments_added))
                instruments_added.append(f"UPI: {upi_id} ({label})")

        # Add Debit Cards
        for last4, label in [(debit_card_last4_1, debit_card_label_1), (debit_card_last4_2, debit_card_label_2)]:
            if last4.strip() and last4.isdigit() and len(last4) == 4:
                _run(conn, """
                    INSERT INTO payment_instruments(account_id, type, identifier, label, is_primary)
                    VALUES(%s, 'debit_card', %s, %s, %s)
                    ON CONFLICT(account_id, identifier) DO NOTHING
                """, (acc_id, last4.strip(), label, not instruments_added))
                instruments_added.append(f"Debit Card *{last4} ({label})")

        # Add Net Banking
        if net_banking_label.strip():
            _run(conn, """
                INSERT INTO payment_instruments(account_id, type, identifier, label, is_primary)
                VALUES(%s, 'net_banking', %s, %s, FALSE)
                ON CONFLICT(account_id, identifier) DO NOTHING
            """, (acc_id, net_banking_label.strip().lower(), net_banking_label.strip()))
            instruments_added.append(f"Net Banking: {net_banking_label}")

        # If credit card was provided, create a SEPARATE credit card account
        cc_account_id = None
        if credit_card_last4.strip() and len(credit_card_last4) == 4:
            cc_nick = f"{nickname} CC" if nickname else f"{bank_name} CC"
            cc_display = f"{cc_nick} (*{credit_card_last4})"
            cc_balance = -credit_limit if credit_limit else 0  # credit cards start at full available limit
            cur2 = _run(conn, """
                INSERT INTO accounts(bank_name,nickname,display_name,account_type,balance,is_default,is_own,owner_name,credit_limit)
                VALUES(%s,%s,%s,'credit_card',%s,FALSE,%s,%s,%s) RETURNING id
            """, (bank_name, cc_nick, cc_display, 0, is_own, owner_name, credit_limit or None))
            cc_account_id = cur2.fetchone()["id"]
            _run(conn, """
                INSERT INTO payment_instruments(account_id, type, identifier, label, is_primary)
                VALUES(%s, 'credit_card', %s, %s, TRUE)
                ON CONFLICT(account_id, identifier) DO NOTHING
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

        # Suggest next steps if no instruments added
        if not instruments_added:
            result["setup_incomplete"] = True
            result["next_steps"] = [
                f"Add UPI: call add_payment_instrument(account_id={acc_id}, type='upi', identifier='yourname@bank', label='GPay')",
                f"Add Debit Card: call add_payment_instrument(account_id={acc_id}, type='debit_card', identifier='4242', label='Visa Debit')",
                "Or call setup_bank_account() again with upi_id_1 and/or debit_card_last4_1 filled in."
            ]

        return result


@mcp.tool
def add_payment_instrument(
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
    with get_db() as conn:
        acc = _resolve_account(conn, account_hint)
        if not acc:
            return {"error": f"Account '{account_hint}' not found. Use list_accounts() to see available accounts."}

        if type == "debit_card" and not (identifier.isdigit() and len(identifier) == 4):
            return {"error": "For debit_card, identifier must be exactly the last 4 digits e.g. '4242'"}

        if is_primary:
            _run(conn, "UPDATE payment_instruments SET is_primary=FALSE WHERE account_id=%s AND type=%s", (acc["id"], type))

        _run(conn, """
            INSERT INTO payment_instruments(account_id, type, identifier, label, is_primary)
            VALUES(%s, %s, %s, %s, %s)
            ON CONFLICT(account_id, identifier) DO UPDATE SET label=EXCLUDED.label, is_primary=EXCLUDED.is_primary
        """, (acc["id"], type, identifier.strip().lower(), label or identifier, is_primary))

        return {
            "success": True,
            "account": acc["display_name"],
            "instrument_added": f"{type}: {identifier} ({label or identifier})",
            "message": f"✅ {type.upper()} '{identifier}' linked to '{acc['display_name']}'"
        }


@mcp.tool
def list_payment_instruments(account_hint: str = "") -> list[dict]:
    """
    List all payment instruments (UPI IDs, cards) across all or a specific account.
    """
    with get_db() as conn:
        if account_hint:
            acc = _resolve_account(conn, account_hint)
            if not acc: return [{"error": f"Account '{account_hint}' not found."}]
            rows = _all(conn, """
                SELECT pi.*, a.nickname, a.display_name, a.bank_name, a.owner_name
                FROM payment_instruments pi JOIN accounts a ON pi.account_id=a.id
                WHERE pi.account_id=%s ORDER BY pi.is_primary DESC, pi.type
            """, (acc["id"],))
        else:
            rows = _all(conn, """
                SELECT pi.*, a.nickname, a.display_name, a.bank_name, a.owner_name
                FROM payment_instruments pi JOIN accounts a ON pi.account_id=a.id
                ORDER BY a.owner_name, a.nickname, pi.is_primary DESC, pi.type
            """)
        return _rows(rows)


# ══════════════════════════════════════════════════════════════════════════════
# TOOLS: ACCOUNTS
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool
def check_setup() -> dict:
    """Check if initial account setup is complete. Call this first."""
    with get_db() as conn:
        accounts = _all(conn, "SELECT * FROM accounts WHERE account_type != 'cash'")
        total = _one(conn, "SELECT COUNT(*) as c FROM accounts")["c"]
        instruments = _all(conn, "SELECT COUNT(*) as c FROM payment_instruments")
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
            instruments_for = _get_account_instruments(conn, a["id"])
            accs_out.append({
                "nickname": a["nickname"],
                "display": a["display_name"],
                "owner": a.get("owner_name", "Self"),
                "type": a["account_type"],
                "balance": float(a["balance"]),
                "is_default": a["is_default"],
                "instruments": instruments_for
            })
        return {
            "setup_complete": True,
            "total_accounts": total,
            "total_instruments": instruments[0]["c"] if instruments else 0,
            "accounts": accs_out
        }


@mcp.tool
def list_accounts() -> list[dict]:
    """List all accounts with balances, nicknames, owners, and linked instruments."""
    with get_db() as conn:
        accounts = _all(conn, """
            SELECT id,bank_name,nickname,display_name,account_type,balance,currency,
                   is_default,is_own,owner_name,credit_limit
            FROM accounts ORDER BY is_default DESC, owner_name, nickname
        """)
        result = []
        for a in accounts:
            instr = _get_account_instruments(conn, a["id"])
            result.append({**dict(a), "payment_instruments": instr})
        return result


@mcp.tool
def set_default_account(account_hint: str) -> dict:
    """Set an account as the default for transactions."""
    with get_db() as conn:
        acc = _resolve_account(conn, account_hint)
        if not acc: return {"error": f"Account '{account_hint}' not found."}
        _run(conn, "UPDATE accounts SET is_default=FALSE")
        _run(conn, "UPDATE accounts SET is_default=TRUE WHERE id=%s", (acc["id"],))
        return {"success": True, "message": f"✅ '{acc['display_name']}' is now the default account."}


@mcp.tool
def update_account_balance(account_hint: str, new_balance: float) -> dict:
    """Manually correct an account balance after bank reconciliation."""
    with get_db() as conn:
        acc = _resolve_account(conn, account_hint)
        if not acc: return {"error": f"Account '{account_hint}' not found."}
        old_bal = float(acc["balance"])
        _run(conn, "UPDATE accounts SET balance=%s WHERE id=%s", (new_balance, acc["id"]))
        return {
            "success": True,
            "account": acc["display_name"],
            "old_balance": old_bal,
            "new_balance": new_balance,
            "difference": round(new_balance - old_bal, 2)
        }


@mcp.tool
def rename_account(account_hint: str, new_nickname: str, new_owner: str = "") -> dict:
    """Rename an account nickname or update owner name."""
    with get_db() as conn:
        acc = _resolve_account(conn, account_hint)
        if not acc: return {"error": f"Account '{account_hint}' not found."}
        new_display = f"{new_nickname} ({acc['bank_name']})"
        params = [new_nickname, new_display]
        sql = "UPDATE accounts SET nickname=%s, display_name=%s"
        if new_owner:
            sql += ", owner_name=%s, is_own=%s"
            params += [new_owner, new_owner.lower() in ("self","me","mine","myself","")]
        sql += " WHERE id=%s"
        params.append(acc["id"])
        _run(conn, sql, params)
        return {"success": True, "old_nickname": acc["nickname"], "new_nickname": new_nickname,
                "message": f"✅ Renamed to '{new_nickname}'"}


@mcp.tool
def net_worth() -> dict:
    """Calculate total net worth across all accounts."""
    with get_db() as conn:
        rows = _all(conn, "SELECT account_type, owner_name, SUM(balance) as total FROM accounts GROUP BY account_type, owner_name")
        by_type = {}
        by_owner = {}
        for r in rows:
            by_type[r["account_type"]] = by_type.get(r["account_type"], 0) + float(r["total"])
            owner = r["owner_name"] or "Self"
            by_owner[owner] = by_owner.get(owner, 0) + float(r["total"])
        total = round(sum(by_type.values()), 2)
        pending = float(_one(conn, "SELECT COALESCE(SUM(total_lent-total_returned),0) as p FROM lendings")["p"])
        return {
            "net_worth": total, "by_account_type": by_type, "by_owner": by_owner,
            "pending_recoveries": pending, "actual_net_worth": round(total + pending, 2),
            "currency": "INR"
        }


# ══════════════════════════════════════════════════════════════════════════════
# TOOLS: SMART TRANSACTION ENTRY
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool
def add_expense(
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
    with get_db() as conn:
        acc = None
        instrument_id = None
        inferred_method = payment_method

        # ── Resolution priority 1: UPI ID ──────────────────────────────────
        if upi_id.strip():
            row = _resolve_by_instrument(conn, upi_id.strip())
            if row:
                acc = row
                instrument_id = row.get("instrument_id")
                if not inferred_method: inferred_method = "upi"
            else:
                return {
                    "error": f"UPI ID '{upi_id}' not linked to any account.",
                    "fix": f"Call add_payment_instrument() to link '{upi_id}' to an account first."
                }

        # ── Resolution priority 2: Card last-4 ─────────────────────────────
        elif card_last4.strip():
            row = _resolve_by_instrument(conn, card_last4.strip())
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

        # ── Resolution priority 3: Explicit account name ────────────────────
        elif account.strip():
            acc = _resolve_account(conn, account.strip())
            if not acc:
                return {"error": f"Account '{account}' not found.", "tip": "Use list_accounts() to see nicknames."}

        # ── Resolution priority 4: Ambiguity check ──────────────────────────
        else:
            real_accounts = _list_real_accounts(conn)
            if len(real_accounts) > 1:
                # Multiple accounts → MUST ask user
                return _ambiguity_response(real_accounts)
            elif len(real_accounts) == 1:
                acc = real_accounts[0]
            else:
                acc = _default_account(conn)

        if not acc:
            return {"error": "No account found. Call setup_bank_account() first."}

        # ── Infer payment method from account type ──────────────────────────
        if not inferred_method:
            type_map = {"cash": "cash", "credit_card": "credit_card", "upi": "upi"}
            inferred_method = type_map.get(acc["account_type"], "debit_card")

        cat_id = _get_or_create_category(conn, category)
        tx_date = date or _today()

        cur = _run(conn, """
            INSERT INTO transactions(type,amount,category_id,account_id,payment_method,
                                     instrument_id,description,note,date,is_recurring,recurring_freq,tags)
            VALUES('expense',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id
        """, (amount, cat_id, acc["id"], inferred_method, instrument_id,
              description, note, tx_date, is_recurring, recurring_freq or None, tags or None))
        tx_id = cur.fetchone()["id"]

        _run(conn, "UPDATE accounts SET balance=balance-%s WHERE id=%s", (amount, acc["id"]))
        new_bal = float(_one(conn, "SELECT balance FROM accounts WHERE id=%s", (acc["id"],))["balance"])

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
def add_income(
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
    with get_db() as conn:
        if not account.strip():
            real_accounts = _list_real_accounts(conn)
            if len(real_accounts) > 1:
                resp = _ambiguity_response(real_accounts)
                resp["question"] = "Which account did this income go into?"
                return resp

        acc = _resolve_account(conn, account) if account.strip() else _default_account(conn)
        if not acc: return {"error": "No account found. Call setup_bank_account() first."}

        cat_id = _get_or_create_category(conn, category)
        tx_date = date or _today()
        cur = _run(conn, """
            INSERT INTO transactions(type,amount,category_id,account_id,payment_method,description,note,date)
            VALUES('income',%s,%s,%s,%s,%s,%s,%s) RETURNING id
        """, (amount, cat_id, acc["id"], payment_method, description, note, tx_date))
        tx_id = cur.fetchone()["id"]
        _run(conn, "UPDATE accounts SET balance=balance+%s WHERE id=%s", (amount, acc["id"]))
        new_bal = float(_one(conn, "SELECT balance FROM accounts WHERE id=%s", (acc["id"],))["balance"])
        return {
            "success": True, "transaction_id": tx_id,
            "message": f"✅ Rs{amount} income — {description}",
            "account": acc["display_name"], "new_balance": new_bal
        }


@mcp.tool
def transfer_funds(amount: float, from_account: str, to_account: str, note: str = "") -> dict:
    """Transfer money between two accounts (bank-to-bank, bank-to-wallet, etc.)."""
    with get_db() as conn:
        src = _resolve_account(conn, from_account)
        dst = _resolve_account(conn, to_account)
        if not src: return {"error": f"Source account '{from_account}' not found."}
        if not dst: return {"error": f"Destination account '{to_account}' not found."}
        if src["id"] == dst["id"]: return {"error": "Source and destination accounts are the same."}
        if float(src["balance"]) < amount:
            return {"error": f"Insufficient balance in '{src['display_name']}' (Rs{src['balance']:.2f} available)."}
        _run(conn, """
            INSERT INTO transactions(type,amount,account_id,to_account_id,description,note,date,payment_method)
            VALUES('transfer',%s,%s,%s,%s,%s,%s,'other')
        """, (amount, src["id"], dst["id"], f"Transfer → {dst['display_name']}", note, _today()))
        _run(conn, "UPDATE accounts SET balance=balance-%s WHERE id=%s", (amount, src["id"]))
        _run(conn, "UPDATE accounts SET balance=balance+%s WHERE id=%s", (amount, dst["id"]))
        src_bal = float(_one(conn, "SELECT balance FROM accounts WHERE id=%s", (src["id"],))["balance"])
        dst_bal = float(_one(conn, "SELECT balance FROM accounts WHERE id=%s", (dst["id"],))["balance"])
        return {
            "success": True,
            "message": f"✅ Rs{amount} transferred: '{src['display_name']}' → '{dst['display_name']}'",
            "from_new_balance": src_bal,
            "to_new_balance": dst_bal
        }


@mcp.tool
def pay_credit_card_bill(credit_card_hint: str, amount: float, from_account: str, note: str = "") -> dict:
    """
    Pay a credit card bill — transfers from bank account to credit card account,
    reducing the outstanding credit card balance.

    Args:
        credit_card_hint: Nickname of credit card account e.g. 'My BOB CC'
        amount: Bill payment amount
        from_account: Bank account to pay from e.g. 'My BOB'
    """
    with get_db() as conn:
        cc = _resolve_account(conn, credit_card_hint)
        bank = _resolve_account(conn, from_account)
        if not cc: return {"error": f"Credit card account '{credit_card_hint}' not found."}
        if cc["account_type"] != "credit_card": return {"error": f"'{cc['display_name']}' is not a credit card account."}
        if not bank: return {"error": f"Bank account '{from_account}' not found."}
        if float(bank["balance"]) < amount:
            return {"error": f"Insufficient balance in '{bank['display_name']}' (Rs{bank['balance']:.2f})."}

        _run(conn, "UPDATE accounts SET balance=balance-%s WHERE id=%s", (amount, bank["id"]))
        _run(conn, "UPDATE accounts SET balance=balance-%s WHERE id=%s", (amount, cc["id"]))  # reduces outstanding

        _run(conn, """
            INSERT INTO transactions(type,amount,account_id,to_account_id,description,note,date,payment_method)
            VALUES('transfer',%s,%s,%s,%s,%s,%s,'net_banking')
        """, (amount, bank["id"], cc["id"], f"CC Bill Payment → {cc['display_name']}", note, _today()))

        cc_bal = float(_one(conn, "SELECT balance FROM accounts WHERE id=%s", (cc["id"],))["balance"])
        return {
            "success": True,
            "message": f"✅ Rs{amount} CC bill paid from '{bank['display_name']}'",
            "credit_card_outstanding": cc_bal,
            "note": "Outstanding balance reduced. If negative, it shows credit available."
        }


@mcp.tool
def edit_transaction(
    transaction_id: int,
    amount: Optional[float] = None,
    description: Optional[str] = None,
    category: Optional[str] = None,
    payment_method: Optional[str] = None,
    note: Optional[str] = None,
    date: Optional[str] = None
) -> dict:
    """Edit an existing transaction by ID."""
    with get_db() as conn:
        tx = _one(conn, "SELECT * FROM transactions WHERE id=%s", (transaction_id,))
        if not tx: return {"error": f"Transaction #{transaction_id} not found."}
        updates = {}
        if amount is not None:
            diff = amount - float(tx["amount"])
            if tx["type"] == "expense":
                _run(conn, "UPDATE accounts SET balance=balance-%s WHERE id=%s", (diff, tx["account_id"]))
            elif tx["type"] == "income":
                _run(conn, "UPDATE accounts SET balance=balance+%s WHERE id=%s", (diff, tx["account_id"]))
            updates["amount"] = amount
        if description is not None:    updates["description"] = description
        if note is not None:           updates["note"] = note
        if date is not None:           updates["date"] = date
        if payment_method is not None: updates["payment_method"] = payment_method
        if category is not None:       updates["category_id"] = _get_or_create_category(conn, category)
        if not updates: return {"message": "Nothing to update."}
        set_clause = ", ".join(f"{k}=%s" for k in updates)
        _run(conn, f"UPDATE transactions SET {set_clause} WHERE id=%s", (*updates.values(), transaction_id))
        return {"success": True, "message": f"✅ Transaction #{transaction_id} updated.", "updated_fields": list(updates.keys())}


@mcp.tool
def delete_transaction(transaction_id: int, confirmed: bool = False) -> dict:
    """Delete a transaction and reverse its balance effect. Requires confirmed=True."""
    if not confirmed:
        with get_db() as conn:
            tx = _one(conn, """
                SELECT t.*, c.name as category, a.display_name as account
                FROM transactions t
                LEFT JOIN categories c ON t.category_id=c.id
                LEFT JOIN accounts a ON t.account_id=a.id
                WHERE t.id=%s
            """, (transaction_id,))
            if not tx: return {"error": f"Transaction #{transaction_id} not found."}
            return {
                "needs_confirmation": True,
                "transaction": dict(tx),
                "warning": f"This will delete the Rs{tx['amount']} '{tx['description']}' transaction and reverse the balance change.",
                "confirm": f"Call delete_transaction(transaction_id={transaction_id}, confirmed=True) to proceed."
            }
    with get_db() as conn:
        tx = _one(conn, "SELECT * FROM transactions WHERE id=%s", (transaction_id,))
        if not tx: return {"error": f"Transaction #{transaction_id} not found."}
        if tx["type"] == "expense":
            _run(conn, "UPDATE accounts SET balance=balance+%s WHERE id=%s", (tx["amount"], tx["account_id"]))
        elif tx["type"] == "income":
            _run(conn, "UPDATE accounts SET balance=balance-%s WHERE id=%s", (tx["amount"], tx["account_id"]))
        _run(conn, "DELETE FROM transactions WHERE id=%s", (transaction_id,))
        return {"success": True, "message": f"✅ Transaction #{transaction_id} deleted and balance reversed."}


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
    max_amount: float = 0
) -> list[dict]:
    """Fetch and filter transactions with full detail."""
    with get_db() as conn:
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
        if type:           q += " AND t.type=%s";           params.append(type)
        if category:       q += " AND c.name ILIKE %s";     params.append(f"%{category}%")
        if payment_method: q += " AND t.payment_method=%s"; params.append(payment_method)
        if account:
            acc = _resolve_account(conn, account)
            if acc:        q += " AND t.account_id=%s";     params.append(acc["id"])
        if start_date:     q += " AND t.date>=%s";          params.append(start_date)
        if end_date:       q += " AND t.date<=%s";          params.append(end_date)
        if min_amount:     q += " AND t.amount>=%s";        params.append(min_amount)
        if max_amount:     q += " AND t.amount<=%s";        params.append(max_amount)
        q += " ORDER BY t.date DESC, t.id DESC LIMIT %s"
        params.append(limit)
        return _rows(_all(conn, q, params))


# ══════════════════════════════════════════════════════════════════════════════
# TOOLS: CATEGORIES
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool
def get_or_create_category(name: str, parent_category: str = "", icon: str = "📦") -> dict:
    """Get a category by name, or auto-create it if not found."""
    with get_db() as conn:
        ex = _one(conn, "SELECT id,name FROM categories WHERE lower(name) LIKE lower(%s)", (f"%{name}%",))
        if ex: return {"found": True, "id": ex["id"], "name": ex["name"]}
        parent_id = None
        if parent_category:
            p = _one(conn, "SELECT id FROM categories WHERE lower(name) LIKE lower(%s)", (f"%{parent_category}%",))
            parent_id = p["id"] if p else None
        cur = _run(conn, "INSERT INTO categories(name,parent_id,icon) VALUES(%s,%s,%s) RETURNING id", (name, parent_id, icon))
        return {"found": False, "created": True, "id": cur.fetchone()["id"], "name": name}


@mcp.tool
def list_categories() -> list[dict]:
    """List all categories and sub-categories."""
    with get_db() as conn:
        return _rows(_all(conn, """
            SELECT c.id, c.name, c.icon, p.name as parent
            FROM categories c LEFT JOIN categories p ON c.parent_id=p.id
            ORDER BY p.name NULLS FIRST, c.name
        """))


@mcp.tool
def add_category(name: str, icon: str = "📦", parent_category: str = "") -> dict:
    """Explicitly add a custom category or sub-category."""
    return get_or_create_category(name, parent_category, icon)


# ══════════════════════════════════════════════════════════════════════════════
# TOOLS: LENDINGS
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool
def lend_money(person_name: str, amount: float, account: str = "", note: str = "", date: str = "") -> dict:
    """
    Record money given to a friend/family. Deducts from your account.

    Args:
        person_name: Friend's name e.g. 'Rahul'
        amount: Amount given
        account: Your account nickname to deduct from (asks if ambiguous)
        note: Reason e.g. 'for movie tickets', 'emergency'
    """
    with get_db() as conn:
        if not account.strip():
            real_accounts = _list_real_accounts(conn)
            if len(real_accounts) > 1:
                resp = _ambiguity_response(real_accounts)
                resp["question"] = f"Which account did you give money to {person_name} from?"
                return resp

        acc = _resolve_account(conn, account) if account.strip() else _default_account(conn)
        if not acc: return {"error": "No account found."}
        if float(acc["balance"]) < amount:
            return {"error": f"Insufficient balance in '{acc['display_name']}' (Rs{acc['balance']:.2f})."}

        ex = _one(conn, "SELECT id FROM lendings WHERE lower(person_name)=lower(%s)", (person_name,))
        if ex:
            _run(conn, "UPDATE lendings SET total_lent=total_lent+%s WHERE id=%s", (amount, ex["id"]))
            lending_id = ex["id"]
        else:
            cur = _run(conn, "INSERT INTO lendings(person_name,total_lent,note) VALUES(%s,%s,%s) RETURNING id",
                       (person_name, amount, note))
            lending_id = cur.fetchone()["id"]

        _run(conn, "INSERT INTO lending_transactions(lending_id,type,amount,account_id,note,date) VALUES(%s,'lent',%s,%s,%s,%s)",
             (lending_id, amount, acc["id"], note, date or _today()))
        _run(conn, "UPDATE accounts SET balance=balance-%s WHERE id=%s", (amount, acc["id"]))
        new_bal = float(_one(conn, "SELECT balance FROM accounts WHERE id=%s", (acc["id"],))["balance"])
        pending = float(_one(conn, "SELECT total_lent-total_returned as p FROM lendings WHERE id=%s", (lending_id,))["p"])
        return {
            "success": True,
            "message": f"✅ Rs{amount} lent to {person_name}",
            "account": acc["display_name"],
            "new_balance": new_bal,
            "total_pending_from": person_name,
            "pending_amount": pending
        }


@mcp.tool
def record_repayment(person_name: str, amount: float, account: str = "", note: str = "", date: str = "") -> dict:
    """Record when a friend returns money. Adds back to your account."""
    with get_db() as conn:
        lending = _one(conn, "SELECT * FROM lendings WHERE lower(person_name)=lower(%s)", (person_name,))
        if not lending: return {"error": f"No lending record for '{person_name}'."}
        pending = float(lending["total_lent"]) - float(lending["total_returned"])
        if amount > pending + 0.01:
            return {"error": f"{person_name} only owes Rs{pending:.2f}, but you entered Rs{amount}."}

        if not account.strip():
            real_accounts = _list_real_accounts(conn)
            if len(real_accounts) > 1:
                resp = _ambiguity_response(real_accounts)
                resp["question"] = f"Which account did {person_name} return the money to?"
                return resp

        acc = _resolve_account(conn, account) if account.strip() else _default_account(conn)
        if not acc: return {"error": "No account found."}

        _run(conn, "UPDATE lendings SET total_returned=total_returned+%s WHERE id=%s", (amount, lending["id"]))
        _run(conn, "INSERT INTO lending_transactions(lending_id,type,amount,account_id,note,date) VALUES(%s,'returned',%s,%s,%s,%s)",
             (lending["id"], amount, acc["id"], note, date or _today()))
        _run(conn, "UPDATE accounts SET balance=balance+%s WHERE id=%s", (amount, acc["id"]))
        new_bal = float(_one(conn, "SELECT balance FROM accounts WHERE id=%s", (acc["id"],))["balance"])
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
def list_lendings(include_settled: bool = False) -> list[dict]:
    """List all people you've lent money to with pending amounts."""
    with get_db() as conn:
        q = "SELECT id,person_name,total_lent,total_returned,(total_lent-total_returned) as pending,note,created_at FROM lendings"
        if not include_settled: q += " WHERE (total_lent-total_returned)>0"
        q += " ORDER BY pending DESC"
        return [{**dict(r), "status": "✅ Settled" if float(r["pending"]) <= 0 else f"Rs{float(r['pending']):.2f} pending"} for r in _all(conn, q)]


@mcp.tool
def lending_history(person_name: str) -> dict:
    """Full lending/repayment history for a specific person."""
    with get_db() as conn:
        lending = _one(conn, "SELECT * FROM lendings WHERE lower(person_name)=lower(%s)", (person_name,))
        if not lending: return {"error": f"No record for '{person_name}'."}
        txns = _all(conn, """
            SELECT lt.type,lt.amount,lt.date,lt.note,a.display_name as account,a.nickname
            FROM lending_transactions lt LEFT JOIN accounts a ON lt.account_id=a.id
            WHERE lt.lending_id=%s ORDER BY lt.date DESC
        """, (lending["id"],))
        return {
            "person": person_name,
            "total_lent": float(lending["total_lent"]),
            "total_returned": float(lending["total_returned"]),
            "pending": float(lending["total_lent"]) - float(lending["total_returned"]),
            "transactions": _rows(txns)
        }


# ══════════════════════════════════════════════════════════════════════════════
# TOOLS: UPI
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool
def generate_upi_link(upi_id: str, amount: float, name: str = "", note: str = "") -> dict:
    """
    Generate a UPI deep link — opens PhonePe / GPay / Paytm with pre-filled details.
    User must approve the payment manually in their UPI app.
    """
    link = f"upi://pay?pa={upi_id}&am={amount}&cu=INR"
    if name: link += f"&pn={name.replace(' ', '%20')}"
    if note: link += f"&tn={note.replace(' ', '%20')}"
    return {
        "upi_link": link, "upi_id": upi_id, "amount": amount,
        "note": "Tap to open in PhonePe/GPay/Paytm. Approve payment manually.",
        "next_step": f"After paying, call add_expense(amount={amount}, upi_id='{upi_id}') to log it."
    }


# ══════════════════════════════════════════════════════════════════════════════
# TOOLS: ANALYTICS
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool
def monthly_summary(year: int = 0, month: int = 0) -> dict:
    """Income, expense, savings summary for a month (defaults to current month)."""
    now = dt.datetime.now()
    y, m = year or now.year, month or now.month
    start, end = f"{y}-{m:02d}-01", f"{y}-{m:02d}-31"
    with get_db() as conn:
        income  = float(_one(conn, "SELECT COALESCE(SUM(amount),0) as t FROM transactions WHERE type='income'  AND date BETWEEN %s AND %s", (start, end))["t"])
        expense = float(_one(conn, "SELECT COALESCE(SUM(amount),0) as t FROM transactions WHERE type='expense' AND date BETWEEN %s AND %s", (start, end))["t"])
        top_cats = _all(conn, """
            SELECT c.name,c.icon,SUM(t.amount) as total,COUNT(*) as count
            FROM transactions t JOIN categories c ON t.category_id=c.id
            WHERE t.type='expense' AND t.date BETWEEN %s AND %s
            GROUP BY c.id,c.name,c.icon ORDER BY total DESC LIMIT 5
        """, (start, end))
        by_method = _all(conn, """
            SELECT payment_method,SUM(amount) as total,COUNT(*) as count
            FROM transactions WHERE type='expense' AND date BETWEEN %s AND %s
            GROUP BY payment_method ORDER BY total DESC
        """, (start, end))
        by_account = _all(conn, """
            SELECT a.nickname, a.display_name, a.owner_name, SUM(t.amount) as spent, COUNT(*) as count
            FROM transactions t JOIN accounts a ON t.account_id=a.id
            WHERE t.type='expense' AND t.date BETWEEN %s AND %s
            GROUP BY a.id, a.nickname, a.display_name, a.owner_name ORDER BY spent DESC
        """, (start, end))
        pending_lent = float(_one(conn, "SELECT COALESCE(SUM(total_lent-total_returned),0) as t FROM lendings")["t"])
        return {
            "period": f"{y}-{m:02d}",
            "total_income": round(income, 2),
            "total_expense": round(expense, 2),
            "net_savings": round(income - expense, 2),
            "savings_rate": f"{(income-expense)/income*100:.1f}%" if income else "N/A",
            "top_categories": _rows(top_cats),
            "by_payment_method": _rows(by_method),
            "by_account": _rows(by_account),
            "pending_recoveries": round(pending_lent, 2)
        }


@mcp.tool
def category_breakdown(period: str = "month", year: int = 0, month: int = 0) -> list[dict]:
    """Spending breakdown by category for month / week / year."""
    now = dt.datetime.now()
    y, m = year or now.year, month or now.month
    if period == "month":   start, end = f"{y}-{m:02d}-01", f"{y}-{m:02d}-31"
    elif period == "week":
        today = dt.date.today()
        start = (today - dt.timedelta(days=today.weekday())).isoformat(); end = today.isoformat()
    else:                   start, end = f"{y}-01-01", f"{y}-12-31"
    with get_db() as conn:
        total = float(_one(conn, "SELECT COALESCE(SUM(amount),0) as t FROM transactions WHERE type='expense' AND date BETWEEN %s AND %s", (start, end))["t"])
        rows = _all(conn, """
            SELECT c.name,c.icon,SUM(t.amount) as total,COUNT(*) as tx_count
            FROM transactions t JOIN categories c ON t.category_id=c.id
            WHERE t.type='expense' AND t.date BETWEEN %s AND %s
            GROUP BY c.id,c.name,c.icon ORDER BY total DESC
        """, (start, end))
        return [{**dict(r), "percentage": f"{float(r['total'])/total*100:.1f}%" if total else "0%"} for r in rows]


@mcp.tool
def spending_anomalies() -> list[dict]:
    """Detect categories where this month's spending is 30%+ above your historical average."""
    with get_db() as conn:
        now = dt.datetime.now()
        cm = f"{now.year}-{now.month:02d}"
        rows = _all(conn, """
            SELECT c.name, c.icon,
                   SUM(CASE WHEN TO_CHAR(t.date,'YYYY-MM')=%s THEN t.amount ELSE 0 END) as current_spend,
                   AVG(mt.total) as avg_past
            FROM transactions t JOIN categories c ON t.category_id=c.id
            JOIN (SELECT category_id, TO_CHAR(date,'YYYY-MM') as ym, SUM(amount) as total
                  FROM transactions WHERE type='expense' GROUP BY category_id,ym) mt
                ON mt.category_id=t.category_id AND mt.ym!=%s
            WHERE t.type='expense' GROUP BY c.id,c.name,c.icon
            HAVING SUM(CASE WHEN TO_CHAR(t.date,'YYYY-MM')=%s THEN t.amount ELSE 0 END)>0 AND AVG(mt.total)>0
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
def financial_health_score() -> dict:
    """Calculate a 0-100 financial health score with breakdown."""
    now = dt.datetime.now()
    start, end = f"{now.year}-{now.month:02d}-01", f"{now.year}-{now.month:02d}-31"
    with get_db() as conn:
        income  = float(_one(conn, "SELECT COALESCE(SUM(amount),0) as t FROM transactions WHERE type='income'  AND date BETWEEN %s AND %s", (start, end))["t"])
        expense = float(_one(conn, "SELECT COALESCE(SUM(amount),0) as t FROM transactions WHERE type='expense' AND date BETWEEN %s AND %s", (start, end))["t"])
        budgets = _all(conn, """
            SELECT b.amount as budget, COALESCE(SUM(t.amount),0) as spent FROM budgets b
            LEFT JOIN transactions t ON t.category_id=b.category_id AND t.date BETWEEN %s AND %s AND t.type='expense'
            WHERE b.period='monthly' GROUP BY b.id,b.amount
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
def predict_monthly_expense(category: str = "") -> dict:
    """Predict next month's expense based on 3-month rolling average."""
    with get_db() as conn:
        if category:
            cat = _one(conn, "SELECT id FROM categories WHERE lower(name) LIKE lower(%s)", (f"%{category}%",))
            if not cat: return {"error": f"Category '{category}' not found."}
            rows = _all(conn, "SELECT TO_CHAR(date,'YYYY-MM') as month, SUM(amount) as total FROM transactions WHERE type='expense' AND category_id=%s GROUP BY month ORDER BY month DESC LIMIT 3", (cat["id"],))
        else:
            rows = _all(conn, "SELECT TO_CHAR(date,'YYYY-MM') as month, SUM(amount) as total FROM transactions WHERE type='expense' GROUP BY month ORDER BY month DESC LIMIT 3")
        if not rows: return {"error": "Not enough data to predict."}
        totals = [float(r["total"]) for r in rows]
        avg = sum(totals) / len(totals)
        trend = totals[0] - totals[-1] if len(totals) > 1 else 0
        return {
            "category": category or "All",
            "prediction": round(avg + trend * 0.2, 2),
            "based_on_months": len(totals),
            "history": _rows(rows),
            "trend": "📈 increasing" if trend > 0 else "📉 decreasing" if trend < 0 else "➡️ stable"
        }


# ══════════════════════════════════════════════════════════════════════════════
# TOOLS: BUDGETS
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool
def set_budget(category: str, amount: float, period: str = "monthly") -> dict:
    """Set a spending budget for a category."""
    with get_db() as conn:
        cat_id = _get_or_create_category(conn, category)
        _run(conn, "DELETE FROM budgets WHERE category_id=%s AND period=%s", (cat_id, period))
        _run(conn, "INSERT INTO budgets(category_id,amount,period,start_date) VALUES(%s,%s,%s,%s)", (cat_id, amount, period, _today()))
        return {"success": True, "message": f"✅ Budget Rs{amount}/{period} set for '{category}'."}


@mcp.tool
def check_budgets() -> list[dict]:
    """Check all budgets vs actual spending this month."""
    now = dt.datetime.now()
    start, end = f"{now.year}-{now.month:02d}-01", f"{now.year}-{now.month:02d}-31"
    with get_db() as conn:
        rows = _all(conn, """
            SELECT c.name,c.icon,b.amount as budget,COALESCE(SUM(t.amount),0) as spent
            FROM budgets b JOIN categories c ON b.category_id=c.id
            LEFT JOIN transactions t ON t.category_id=b.category_id
                AND t.date BETWEEN %s AND %s AND t.type='expense'
            WHERE b.period='monthly' GROUP BY b.id,b.amount,c.name,c.icon
            ORDER BY (COALESCE(SUM(t.amount),0)/b.amount) DESC
        """, (start, end))
        return [{
            **dict(r),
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
def add_savings_goal(name: str, target: float, deadline: str = "", note: str = "") -> dict:
    """Create a savings goal (e.g. 'New Bike', 'Emergency Fund')."""
    with get_db() as conn:
        cur = _run(conn, "INSERT INTO savings_goals(name,target_amount,deadline,note) VALUES(%s,%s,%s,%s) RETURNING id",
                   (name, target, deadline or None, note))
        return {"success": True, "goal_id": cur.fetchone()["id"], "message": f"✅ Goal '{name}' → Rs{target}"}


@mcp.tool
def update_savings_goal(goal_id: int, add_amount: float) -> dict:
    """Add money saved toward a goal."""
    with get_db() as conn:
        goal = _one(conn, "SELECT * FROM savings_goals WHERE id=%s", (goal_id,))
        if not goal: return {"error": f"Goal #{goal_id} not found."}
        new_saved = float(goal["saved_amount"]) + add_amount
        _run(conn, "UPDATE savings_goals SET saved_amount=%s WHERE id=%s", (new_saved, goal_id))
        return {
            "success": True, "goal": goal["name"],
            "saved": round(new_saved, 2), "target": float(goal["target_amount"]),
            "progress": f"{new_saved/float(goal['target_amount'])*100:.1f}%",
            "remaining": round(float(goal["target_amount"]) - new_saved, 2),
            "achieved": new_saved >= float(goal["target_amount"])
        }


@mcp.tool
def list_savings_goals() -> list[dict]:
    """List all savings goals with progress."""
    with get_db() as conn:
        rows = _all(conn, "SELECT * FROM savings_goals ORDER BY created_at DESC")
        return [{
            **dict(r),
            "progress_pct": f"{float(r['saved_amount'])/float(r['target_amount'])*100:.1f}%",
            "remaining": round(float(r["target_amount"]) - float(r["saved_amount"]), 2),
            "status": "🎉 Achieved!" if float(r["saved_amount"]) >= float(r["target_amount"]) else "⏳ In Progress"
        } for r in rows]


# ══════════════════════════════════════════════════════════════════════════════
# TOOLS: LOANS & SUBSCRIPTIONS
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool
def add_loan(name: str, principal: float, interest_rate: float = 0, emi_amount: float = 0,
             due_day: int = 1, lender: str = "", note: str = "") -> dict:
    """Track a loan or EMI."""
    with get_db() as conn:
        cur = _run(conn, "INSERT INTO loans(name,principal,remaining,interest_rate,emi_amount,due_day,lender,note) VALUES(%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                   (name, principal, principal, interest_rate, emi_amount, due_day, lender, note))
        return {"success": True, "loan_id": cur.fetchone()["id"], "message": f"✅ Loan '{name}' Rs{principal} tracked."}


@mcp.tool
def pay_emi(loan_id: int, amount: float = 0, account: str = "") -> dict:
    """Record an EMI payment and deduct from account."""
    with get_db() as conn:
        loan = _one(conn, "SELECT * FROM loans WHERE id=%s", (loan_id,))
        if not loan: return {"error": f"Loan #{loan_id} not found."}
        payment = amount or float(loan["emi_amount"])

        if not account.strip():
            real_accounts = _list_real_accounts(conn)
            if len(real_accounts) > 1:
                resp = _ambiguity_response(real_accounts)
                resp["question"] = f"Which account did you pay EMI for '{loan['name']}' from?"
                return resp

        acc = _resolve_account(conn, account) if account.strip() else _default_account(conn)
        if acc and float(acc["balance"]) >= payment:
            _run(conn, "UPDATE accounts SET balance=balance-%s WHERE id=%s", (payment, acc["id"]))

        new_remaining = max(0, float(loan["remaining"]) - payment)
        _run(conn, "UPDATE loans SET remaining=%s WHERE id=%s", (new_remaining, loan_id))
        return {
            "success": True, "loan": loan["name"], "paid": payment,
            "remaining": round(new_remaining, 2), "cleared": new_remaining == 0,
            "account_debited": acc["display_name"] if acc else "Unknown"
        }


@mcp.tool
def add_subscription(name: str, amount: float, billing_cycle: str, next_due: str,
                     category: str = "Entertainment", note: str = "") -> dict:
    """Track a recurring subscription (Netflix, Spotify, etc.)."""
    with get_db() as conn:
        cat_id = _get_or_create_category(conn, category)
        cur = _run(conn, "INSERT INTO subscriptions(name,amount,billing_cycle,next_due,category_id,note) VALUES(%s,%s,%s,%s,%s,%s) RETURNING id",
                   (name, amount, billing_cycle, next_due, cat_id, note))
        return {"success": True, "sub_id": cur.fetchone()["id"], "message": f"✅ '{name}' Rs{amount}/{billing_cycle} tracked."}


@mcp.tool
def upcoming_bills(days_ahead: int = 7) -> list[dict]:
    """Get subscriptions and EMIs due in the next N days."""
    today = dt.date.today()
    future = (today + dt.timedelta(days=days_ahead)).isoformat()
    with get_db() as conn:
        subs  = _all(conn, "SELECT name,amount,billing_cycle,next_due,'subscription' as type FROM subscriptions WHERE next_due BETWEEN %s AND %s ORDER BY next_due", (today.isoformat(), future))
        loans = _all(conn, "SELECT name,emi_amount as amount,'monthly' as billing_cycle, DATE_TRUNC('month',CURRENT_DATE)+(due_day-1)*INTERVAL '1 day' as next_due,'loan_emi' as type FROM loans WHERE remaining>0")
        return _rows(list(subs) + list(loans))


# ══════════════════════════════════════════════════════════════════════════════
# TOOLS: EXPORT
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool
def export_to_csv(start_date: str = "", end_date: str = "", filepath: str = "") -> dict:
    """Export all transactions to a CSV file."""
    out = filepath or f"/tmp/expenses_{dt.datetime.now().strftime('%Y%m%d_%H%M')}.csv"
    with get_db() as conn:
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
        if start_date: q += " AND t.date>=%s"; params.append(start_date)
        if end_date:   q += " AND t.date<=%s"; params.append(end_date)
        q += " ORDER BY t.date DESC"
        rows = _all(conn, q, params)
    with open(out, "w", newline="") as f:
        fieldnames = ["id","date","type","amount","payment_method","description","note",
                      "category","account","nickname","bank_name","owner_name","instrument","instrument_label","tags"]
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader(); w.writerows(_rows(rows))
    return {"success": True, "file": out, "rows_exported": len(rows)}


# ══════════════════════════════════════════════════════════════════════════════
# RESOURCES
# ══════════════════════════════════════════════════════════════════════════════

@mcp.resource("config://accounts")
def resource_accounts() -> list[dict]:
    """All accounts with linked instruments — load before transactions."""
    return list_accounts()

@mcp.resource("config://categories")
def resource_categories() -> list[dict]:
    """All categories and sub-categories."""
    return list_categories()

@mcp.resource("config://instruments")
def resource_instruments() -> list[dict]:
    """All linked payment instruments (UPI IDs, cards) across all accounts."""
    return list_payment_instruments()

@mcp.resource("dashboard://summary")
def resource_dashboard() -> dict:
    """Full dashboard snapshot."""
    return {
        "monthly": monthly_summary(), "net_worth": net_worth(),
        "budgets": check_budgets(), "goals": list_savings_goals(),
        "lendings": list_lendings()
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

init_db()  # always runs on import — safe (IF NOT EXISTS)

if __name__ == "__main__":
    mcp.run()