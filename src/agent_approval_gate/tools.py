"""The agent's tools, the approval policy, and exactly-once execution of side effects."""

import json

from . import db

READ_ONLY = {"lookup_invoice", "get_payment_history"}
CREDIT_APPROVAL_THRESHOLD_CENTS = 100_00  # credits above $100 need a human

# What the model sees: name, description, JSON schema of the input. Passed to bind_tools as-is.
SCHEMAS = [
    {
        "name": "lookup_invoice",
        "description": "Get an invoice: amount, balance, due date, status and the customer.",
        "input_schema": {
            "type": "object",
            "properties": {"invoice_id": {"type": "string"}},
            "required": ["invoice_id"],
        },
    },
    {
        "name": "get_payment_history",
        "description": "List payments received against an invoice.",
        "input_schema": {
            "type": "object",
            "properties": {"invoice_id": {"type": "string"}},
            "required": ["invoice_id"],
        },
    },
    {
        "name": "send_dunning_email",
        "description": "Email the customer on file a payment reminder for an open invoice. "
        "Needs human approval.",
        "input_schema": {
            "type": "object",
            "properties": {
                "invoice_id": {"type": "string"},
                "subject": {"type": "string"},
                "body": {"type": "string"},
            },
            "required": ["invoice_id", "subject", "body"],
        },
    },
    {
        "name": "apply_credit",
        "description": "Apply a credit (in dollars) to an open invoice, reducing its balance. "
        f"Credits above ${CREDIT_APPROVAL_THRESHOLD_CENTS // 100} need human approval.",
        "input_schema": {
            "type": "object",
            "properties": {
                "invoice_id": {"type": "string"},
                "amount": {"type": "number"},
                "reason": {"type": "string"},
            },
            "required": ["invoice_id", "amount", "reason"],
        },
    },
]


def to_cents(amount) -> int | None:
    if isinstance(amount, bool) or not isinstance(amount, (int, float)):
        return None
    return round(amount * 100)


def needs_approval(tool_name: str, args: dict) -> bool:
    """Reads never; emails always; credits above the threshold. Anything unknown: yes."""
    if tool_name in READ_ONLY or tool_name == "send_dunning_email":
        return False
    if tool_name == "apply_credit":
        cents = to_cents(args.get("amount"))
        return cents is None or cents > CREDIT_APPROVAL_THRESHOLD_CENTS
    return True


def describe(conn, tool_name: str, args: dict) -> str:
    """One line a human approver can read."""
    inv = _invoice(conn, args.get("invoice_id"))
    who = f"{inv['name']} <{inv['email']}>" if inv else "unknown customer"
    if tool_name == "send_dunning_email":
        return f"Email {who} about {args.get('invoice_id')}: \"{args.get('subject')}\""
    if tool_name == "apply_credit":
        return f"Credit ${args.get('amount')} to {args.get('invoice_id')} ({who}): {args.get('reason')}"
    return f"{tool_name}({json.dumps(args)})"


def _invoice(conn, invoice_id):
    return conn.execute(
        "SELECT i.*, c.name, c.email FROM invoices i JOIN customers c ON c.id = i.customer_id"
        " WHERE i.id = ?",
        (invoice_id,),
    ).fetchone()


# ---------- read tools ----------

def lookup_invoice(conn, args, key, thread_id):
    inv = _invoice(conn, args.get("invoice_id"))
    if not inv:
        return f"error: no invoice {args.get('invoice_id')!r}"
    return json.dumps({
        "invoice_id": inv["id"], "customer": inv["name"], "email": inv["email"],
        "amount": inv["amount_cents"] / 100, "balance": inv["balance_cents"] / 100,
        "due_date": inv["due_date"], "status": inv["status"],
    })


def get_payment_history(conn, args, key, thread_id):
    if not _invoice(conn, args.get("invoice_id")):
        return f"error: no invoice {args.get('invoice_id')!r}"
    rows = conn.execute(
        "SELECT amount_cents, paid_at FROM payments WHERE invoice_id = ? ORDER BY id",
        (args["invoice_id"],),
    ).fetchall()
    return json.dumps([{"amount": r["amount_cents"] / 100, "paid_at": r["paid_at"]} for r in rows])


# ---------- risky tools ----------
# Each one runs in a single IMMEDIATE transaction (one writer at a time) that:
#   1. looks up the idempotency key; if it exists, this is a replay: do nothing,
#   2. re-checks the invoice (it may have been paid while we waited for a human),
#   3. inserts the side effect row (the UNIQUE key is the last line of defence),
#   4. appends to the audit chain.

def _replayed(conn, table, key, thread_id) -> bool:
    if conn.execute(f"SELECT 1 FROM {table} WHERE idempotency_key = ?", (key,)).fetchone():
        db.audit(conn, thread_id, "side_effect_deduplicated", "system", {"key": key})
        return True
    return False


def _refuse(conn, inv, key, thread_id, what) -> str:
    db.audit(conn, thread_id, "side_effect_refused", "system",
             {"key": key, "status": inv["status"], "balance_cents": inv["balance_cents"]})
    return (f"refused: {inv['id']} is now {inv['status']} with balance "
            f"${inv['balance_cents'] / 100:.2f}, so {what}. Nothing was done.")


def send_dunning_email(conn, args, key, thread_id):
    with db.tx(conn):
        if _replayed(conn, "outbox", key, thread_id):
            return f"already sent: this reminder went out earlier (key {key})."
        inv = _invoice(conn, args.get("invoice_id"))
        if not inv:
            return f"error: no invoice {args.get('invoice_id')!r}"
        if inv["status"] != "open" or inv["balance_cents"] <= 0:
            return _refuse(conn, inv, key, thread_id, "a payment reminder is no longer needed")
        conn.execute(
            "INSERT INTO outbox (idempotency_key, invoice_id, to_email, subject, body, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (key, inv["id"], inv["email"], args.get("subject", ""), args.get("body", ""), db.now()),
        )
        db.audit(conn, thread_id, "side_effect_executed", "system",
                 {"key": key, "tool": "send_dunning_email", "to": inv["email"]})
    return f"sent: reminder for {inv['id']} to {inv['email']}."


def apply_credit(conn, args, key, thread_id):
    cents = to_cents(args.get("amount"))
    if cents is None or cents <= 0:
        return f"error: amount must be a positive number, got {args.get('amount')!r}"
    with db.tx(conn):
        if _replayed(conn, "credits", key, thread_id):
            return f"already applied: this credit was applied earlier (key {key})."
        inv = _invoice(conn, args.get("invoice_id"))
        if not inv:
            return f"error: no invoice {args.get('invoice_id')!r}"
        if inv["status"] != "open" or cents > inv["balance_cents"]:
            return _refuse(conn, inv, key, thread_id, f"a ${cents / 100:.2f} credit does not fit")
        conn.execute(
            "INSERT INTO credits (idempotency_key, invoice_id, amount_cents, reason, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (key, inv["id"], cents, args.get("reason", ""), db.now()),
        )
        conn.execute(
            "UPDATE invoices SET balance_cents = balance_cents - ?,"
            " status = CASE WHEN balance_cents - ? <= 0 THEN 'paid' ELSE status END WHERE id = ?",
            (cents, cents, inv["id"]),
        )
        db.audit(conn, thread_id, "side_effect_executed", "system",
                 {"key": key, "tool": "apply_credit", "amount_cents": cents})
    return f"applied: ${cents / 100:.2f} credit on {inv['id']}."


IMPLS = {
    "lookup_invoice": lookup_invoice,
    "get_payment_history": get_payment_history,
    "send_dunning_email": send_dunning_email,
    "apply_credit": apply_credit,
}


def execute(conn, call: dict, thread_id: str) -> str:
    fn = IMPLS.get(call["name"])
    if fn is None:
        return f"error: unknown tool {call['name']!r}"
    with db.tx(conn):
        db.audit(conn, thread_id, "tool_called", "agent",
                 {"tool_call_id": call["id"], "tool": call["name"], "args": call["args"]})
    # The idempotency key: same run + same tool call = same action.
    return fn(conn, call["args"], f"{thread_id}:{call['id']}", thread_id)
