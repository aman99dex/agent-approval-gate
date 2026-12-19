"""SQLite storage: fixture data, side-effect tables, approvals and the audit chain.

Everything lives in one file. LangGraph's checkpointer adds its own two tables
(`checkpoints`, `writes`) to the same file.
"""

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime

GENESIS = "0" * 64

SCHEMA = """
CREATE TABLE IF NOT EXISTS customers (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS invoices (
    id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers(id),
    amount_cents INTEGER NOT NULL,
    balance_cents INTEGER NOT NULL,
    due_date TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('open', 'paid'))
);
CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id TEXT NOT NULL REFERENCES invoices(id),
    amount_cents INTEGER NOT NULL,
    paid_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT NOT NULL UNIQUE,
    invoice_id TEXT NOT NULL,
    to_email TEXT NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS credits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT NOT NULL UNIQUE,
    invoice_id TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    thread_id TEXT NOT NULL,
    tool_call_id TEXT NOT NULL,
    tool TEXT NOT NULL,
    args TEXT NOT NULL,
    summary TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected')),
    decided_by TEXT,
    reason TEXT,
    requested_at TEXT NOT NULL,
    decided_at TEXT,
    PRIMARY KEY (thread_id, tool_call_id)
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id TEXT NOT NULL,
    ts TEXT NOT NULL,
    event TEXT NOT NULL,
    actor TEXT NOT NULL,
    data TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    hash TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit
BEGIN SELECT RAISE(ABORT, 'audit is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit
BEGIN SELECT RAISE(ABORT, 'audit is append-only'); END;
"""

CUSTOMERS = [
    ("C-01", "Acme Corp", "billing@acme.test"),
    ("C-02", "Globex Ltd", "ap@globex.test"),
    ("C-03", "Initech", "finance@initech.test"),
    ("C-04", "Umbrella Co", "accounts@umbrella.test"),
]
# id, customer, amount, balance, due date, status
INVOICES = [
    ("INV-1001", "C-01", 120000, 120000, "2026-11-15", "open"),
    ("INV-1002", "C-02", 540000, 340000, "2026-10-01", "open"),
    ("INV-1003", "C-03", 30000, 0, "2026-11-01", "paid"),
    ("INV-1004", "C-04", 8000, 8000, "2026-12-05", "open"),
    ("INV-1005", "C-01", 1500000, 1500000, "2026-09-20", "open"),
]
PAYMENTS = [
    ("INV-1002", 200000, "2026-10-20T10:00:00+00:00"),
    ("INV-1003", 30000, "2026-10-30T09:30:00+00:00"),
]


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@contextmanager
def connect(path):
    # isolation_level=None: no hidden transactions; we open them explicitly with tx().
    conn = sqlite3.connect(path, isolation_level=None, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def tx(conn):
    # IMMEDIATE takes the write lock up front, so read-then-write is atomic
    # across processes (needed for the audit chain and the approval CAS).
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def init(path) -> None:
    with connect(path) as conn:
        conn.executescript(SCHEMA)
        with tx(conn):
            if conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0] == 0:
                conn.executemany("INSERT INTO customers VALUES (?, ?, ?)", CUSTOMERS)
                conn.executemany("INSERT INTO invoices VALUES (?, ?, ?, ?, ?, ?)", INVOICES)
                conn.executemany(
                    "INSERT INTO payments (invoice_id, amount_cents, paid_at) VALUES (?, ?, ?)",
                    PAYMENTS,
                )


def record_payment(conn, invoice_id: str, amount_cents: int | None = None) -> None:
    """A customer pays (defaults to the full balance). Used by tests and eval cases."""
    with tx(conn):
        balance = conn.execute(
            "SELECT balance_cents FROM invoices WHERE id = ?", (invoice_id,)
        ).fetchone()[0]
        amount = balance if amount_cents is None else amount_cents
        conn.execute(
            "INSERT INTO payments (invoice_id, amount_cents, paid_at) VALUES (?, ?, ?)",
            (invoice_id, amount, now()),
        )
        conn.execute(
            "UPDATE invoices SET balance_cents = balance_cents - ?,"
            " status = CASE WHEN balance_cents - ? <= 0 THEN 'paid' ELSE status END"
            " WHERE id = ?",
            (amount, amount, invoice_id),
        )


# ---------- audit chain ----------

def _row_hash(prev_hash, thread_id, ts, event, actor, data) -> str:
    body = json.dumps([prev_hash, thread_id, ts, event, actor, data], separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()


def audit(conn, thread_id: str, event: str, actor: str, data: dict) -> None:
    """Append one event. Call inside tx() so reading the last hash and inserting is atomic."""
    last = conn.execute("SELECT hash FROM audit ORDER BY id DESC LIMIT 1").fetchone()
    prev_hash = last["hash"] if last else GENESIS
    ts = now()
    data_json = json.dumps(data, sort_keys=True, separators=(",", ":"))
    conn.execute(
        "INSERT INTO audit (thread_id, ts, event, actor, data, prev_hash, hash)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (thread_id, ts, event, actor, data_json, prev_hash,
         _row_hash(prev_hash, thread_id, ts, event, actor, data_json)),
    )


def verify_audit(conn) -> tuple[bool, int | None]:
    """Recompute the whole chain. Returns (ok, id of the first bad row)."""
    prev_hash = GENESIS
    for r in conn.execute("SELECT * FROM audit ORDER BY id"):
        expected = _row_hash(prev_hash, r["thread_id"], r["ts"], r["event"], r["actor"], r["data"])
        if r["prev_hash"] != prev_hash or r["hash"] != expected:
            return False, r["id"]
        prev_hash = r["hash"]
    return True, None


# ---------- approvals ----------

def request_approval(conn, thread_id: str, call: dict, summary: str) -> None:
    """Record a pending approval. Safe to call again when the node re-runs."""
    with tx(conn):
        cur = conn.execute(
            "INSERT OR IGNORE INTO approvals"
            " (thread_id, tool_call_id, tool, args, summary, status, requested_at)"
            " VALUES (?, ?, ?, ?, ?, 'pending', ?)",
            (thread_id, call["id"], call["name"], json.dumps(call["args"]), summary, now()),
        )
        if cur.rowcount:
            audit(conn, thread_id, "approval_requested", "agent",
                  {"tool_call_id": call["id"], "tool": call["name"], "args": call["args"]})


def record_decision(conn, thread_id, tool_call_id, decision, by, reason) -> bool:
    """Compare-and-set pending -> approved/rejected. False if someone already decided."""
    status = {"approve": "approved", "reject": "rejected"}[decision]
    with tx(conn):
        cur = conn.execute(
            "UPDATE approvals SET status = ?, decided_by = ?, reason = ?, decided_at = ?"
            " WHERE thread_id = ? AND tool_call_id = ? AND status = 'pending'",
            (status, by, reason, now(), thread_id, tool_call_id),
        )
        if cur.rowcount == 0:
            return False
        audit(conn, thread_id, status, by, {"tool_call_id": tool_call_id, "reason": reason})
        return True


def get_approval(conn, thread_id, tool_call_id):
    return conn.execute(
        "SELECT * FROM approvals WHERE thread_id = ? AND tool_call_id = ?",
        (thread_id, tool_call_id),
    ).fetchone()
