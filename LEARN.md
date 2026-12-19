# LEARN: the approval gate from zero

This file teaches the whole project to someone who has never built an agent. Each
section is one idea, and each climbs the same ladder:

1. **Analogy**: an everyday picture
2. **Plain words**: what it is, no jargon
3. **In this repo**: where you can see it happen
4. **Deeper**: the technical detail
5. **Code**: the real code, with what each important line does
6. **Why this way**: and what was rejected
7. **Interview**: a likely question and a good answer

Read it top to bottom once. Then run `bash scripts/demo.sh` and open `demo.db` in any
SQLite viewer while you re-read sections 5, 6, 9 and 12. All rows shown below are real
rows from one demo run on the build machine; timestamps, checkpoint ids and hashes will
be different on yours, the shape will not.

Contents:

1. What an agent loop is
2. Tools and tool messages
3. State machines and graphs
4. The approval policy
5. Checkpoints
6. Interrupts and resume
7. Why the node re-runs on resume
8. SQLite transactions (the boring part everything depends on)
9. Idempotency: exactly one email
10. Two clicks at once: compare-and-set
11. Crash recovery
12. Re-checking the invoice when the action runs
13. The audit hash chain
14. Slack Socket Mode
15. The scripted model
16. Trajectories and evals
17. How to explain the whole project in two minutes

---

## 1. What an agent loop is

**Analogy.** A new hire with a phone and a to-do list. They read the task, decide to
call someone, hear the answer, decide what to do next, and repeat until they think the
job is done.

**Plain words.** A language model cannot do anything by itself; it only writes text.
An agent loop wraps it: send the model the conversation, see if it asked to use a tool,
run the tool, add the result to the conversation, ask the model again. Stop when the
model answers without asking for a tool.

**In this repo.** The model is told "Work overdue invoice INV-1001." It asks for
`lookup_invoice`, then `get_payment_history`, then `send_dunning_email`, then says
"Finished working INV-1001." Four model turns, three tools.

**Deeper.** The "conversation" is a list of messages: a system message (instructions),
a human message (the task), AI messages (what the model said, plus any tool calls it
made), and tool messages (results). Each loop adds one AI message and, if it asked for
tools, one tool message per tool call. The model sees the whole list every time; it has
no other memory.

**Code.** There is no loop in our code. The brief said "no `while True`", and none is
needed: the graph's edges form the loop (section 3). The model call itself is one line in
`src/agent_approval_gate/graph.py`:

```python
def agent(state: State):
    script = state.get("script")
    model = ScriptedModel(script=script) if script is not None else live_model()
    return {"messages": [model.invoke([SystemMessage(SYSTEM), *state["messages"]])]}
```

- `state["messages"]` is the conversation so far, loaded from the checkpoint.
- `SystemMessage(SYSTEM)` is added on every call and never stored, so changing the prompt
  does not require migrating old runs.
- The return value is not the new state. It is an update: "append this one message".
  LangGraph merges it (section 3).

**Why this way.** A hand-written loop has to remember where it was if the process dies.
A graph with a checkpointer gets that for free (section 5).

**Interview.** *"What makes something an agent rather than a chatbot?"* The model
chooses actions (tool calls) and sees their results, in a loop, until it decides it is
done. The program decides which actions exist and what happens when one is chosen. In
this project the program also decides which actions need a human first, and the model
cannot change that.

---

## 2. Tools and tool messages

**Analogy.** A restaurant order slip. The waiter (model) writes "table 4: soup". The
kitchen (our code) makes it and sends back a plate with the same slip number on it.

**Plain words.** A tool call is the model saying "please run function X with these
arguments". Each call has an id. Our code runs it and replies with a tool message
carrying the same id and the result as text.

**In this repo.** Four tools in `src/agent_approval_gate/tools.py`: two reads
(`lookup_invoice`, `get_payment_history`) and two risky ones (`send_dunning_email`,
`apply_credit`).

**Deeper.** The model only sees a JSON schema per tool (name, description, input
fields). The schemas are plain dicts in `tools.SCHEMAS` (`name`, `description`,
`input_schema`), passed unchanged to `bind_tools`. Every tool call must get a tool message back,
even when we refuse to run it; real model APIs reject a conversation where a tool call
has no result. That is why a rejected email still produces a tool message ("rejected by
bob: ...").

Two safety details:

- The model never chooses the email recipient. `send_dunning_email` takes `invoice_id`,
  `subject` and `body`; the address comes from the `customers` table. A confused or
  manipulated model cannot email someone else.
- Money is stored as integer cents (`amount_cents`), never floats. `to_cents()` converts
  the model's dollars once, at the edge, and returns `None` for anything that is not a
  number (including `True`, which Python would otherwise treat as 1).

**Code.** `tools.py`, `execute()`:

```python
def execute(conn, call: dict, thread_id: str) -> str:
    fn = IMPLS.get(call["name"])
    if fn is None:
        return f"error: unknown tool {call['name']!r}"
    with db.tx(conn):
        db.audit(conn, thread_id, "tool_called", "agent",
                 {"tool_call_id": call["id"], "tool": call["name"], "args": call["args"]})
    # The idempotency key: same run + same tool call = same action.
    return fn(conn, call["args"], f"{thread_id}:{call['id']}", thread_id)
```

- `IMPLS.get(...)`: the model's text picks the function by name. Unknown names return an
  error message instead of crashing; the model reads it and can recover.
- The `tool_called` audit row is written before the tool runs, so a crash mid-tool still
  leaves a trace that it was attempted.
- `f"{thread_id}:{call['id']}"` is the idempotency key (section 9).

**Why this way.** Plain dict schemas instead of `@tool` decorators: our tool functions
need a database connection and a key that the model must not see. With dicts, what the
model sees and what the function receives are visibly separate.

**Interview.** *"The model returned a tool call with arguments you did not expect. What
happens?"* The arguments are untrusted input. Each tool validates what it uses (unknown
invoice returns an error string, non-numeric credit amounts are refused), the recipient
is looked up rather than taken from the model, and anything risky goes through the gate
regardless of what the model claims.

---

## 3. State machines and graphs

**Analogy.** A board game. Squares are steps, arrows say where you may move next, and
your piece's position plus your cards are the "state". You can stop the game, write the
state on paper, and resume next week.

**Plain words.** A state machine is a set of steps (nodes) and rules for moving between
them (edges), plus a shared record (state) that steps read and update. LangGraph is a
library for building these where some nodes call a model.

**In this repo.** Three nodes: `agent`, `approval`, `tools`. Edges:

```
START -> agent
agent -> approval   if any tool call needs a human
agent -> tools      if there are tool calls but none need a human
agent -> END        if there are no tool calls
approval -> tools
tools -> agent
```

The `tools -> agent` edge is the loop.

**Deeper.** The state is a typed dict. Each key can have a *reducer*: a function that
says how a node's update combines with the old value. Without a reducer, the update
replaces the value. `add_messages` appends messages (and replaces one with the same id).
Our `merge` reducer combines decision dicts.

**Code.** `graph.py`:

```python
class State(TypedDict):
    messages: Annotated[list[AnyMessage], add_messages]
    script: list[dict] | None  # None means the live model
    decisions: Annotated[dict, merge]  # tool_call_id -> {"decision", "by", "reason"}
```

- `Annotated[list, add_messages]`: nodes return `{"messages": [one_new_message]}` and it is
  appended.
- `script` has no reducer: set once at the start, then read.
- `decisions` collects human answers keyed by tool call id; the tools node reads it.

```python
def route(state: State):
    calls = state["messages"][-1].tool_calls
    if not calls:
        return END
    if any(tools.needs_approval(c["name"], c["args"]) for c in calls):
        return "approval"
    return "tools"
```

- Looks only at the newest AI message. No tool calls means the model is done.
- If any call in this turn is risky, the whole turn waits for approval. Reads in the same
  turn wait too (simpler, and the delay is harmless).

```python
g.add_conditional_edges("agent", route, ["approval", "tools", END])
g.add_edge("approval", "tools")
g.add_edge("tools", "agent")
```

**Why this way.** The graph makes the control flow visible in ten lines, and every edge
is a point where state is saved. A hidden loop inside one function would be one big step
that has to start over after a crash.

**Interview.** *"Why a graph instead of a loop?"* Because a graph's steps are the unit of
persistence. After each node, LangGraph saves the state. If the process dies, you lose at
most the node that was running, and you know exactly which node that was.

---

## 4. The approval policy

**Analogy.** A company card with rules: coffee needs no sign-off, anything over $100
needs a manager, and wiring money always needs a manager.

**Plain words.** A small function decides, for each tool call, whether a human must
approve it. The model does not get a vote.

**In this repo.** Reads: never. Emails: always. Credits: only above $100. Anything else
(a tool someone adds later and forgets to classify): always.

**Deeper.** The policy runs in two places: `route()` (should we go to the approval node?)
and the tools node (is there an approving decision for this call?). The second check is
"fail closed": a risky call with no decision, or with anything other than "approve", is
not executed.

**Code.** `tools.py`:

```python
READ_ONLY = {"lookup_invoice", "get_payment_history"}
CREDIT_APPROVAL_THRESHOLD_CENTS = 100_00  # credits above $100 need a human

def needs_approval(tool_name: str, args: dict) -> bool:
    if tool_name in READ_ONLY:
        return False
    if tool_name == "apply_credit":
        cents = to_cents(args.get("amount"))
        return cents is None or cents > CREDIT_APPROVAL_THRESHOLD_CENTS
    return True
```

- An allow-list of safe tools, not a deny-list of risky ones. New tools are risky until
  someone says otherwise.
- `cents is None`: if the amount is not a number, ask a human rather than guess.
- `>` not `>=`: exactly $100 does not need approval (`credit-at-threshold-no-approval`
  eval case, and `test_policy`).

And the fail-closed check in `graph.py`, `run_tools`:

```python
if tools.needs_approval(call["name"], call["args"]) and (
    d is None or d["decision"] != "approve"  # fail closed
):
```

**Why this way.** Keeping the policy in one pure function makes it testable without a
model, a database or Slack (`test_policy` has seven asserts and runs in milliseconds).
A rules engine or config file would add a format to learn for four rules.

**Interview.** *"How would you let the model request approval itself?"* I would not let
it decide whether approval is needed; that defeats the point. It can explain why it wants
to act (the email body and credit reason are shown to the approver), but the policy is
code the model cannot see or change.

---

## 5. Checkpoints

**Analogy.** Saving a video game. If the power goes out you lose only what happened
since the last save, and you can load the save on a different console.

**Plain words.** After every step, LangGraph writes the whole state to the database,
under the run's `thread_id`. Any process that opens the same database and asks for that
thread id gets the state back and can continue.

**In this repo.** One SQLite file holds everything. LangGraph's `SqliteSaver` adds two
tables to it: `checkpoints` and `writes`. The demo run made 10 checkpoints (steps -1 to 8).

**Deeper.** A real `checkpoints` row from `demo.db`, the one saved when the run paused:

| field | value | meaning |
|---|---|---|
| thread_id | `demo-1` | which run |
| checkpoint_ns | `''` | namespace; empty for the top-level graph (subgraphs get their own) |
| checkpoint_id | `1f1fbaca-1cec-66a6-8005-89e0282a22e8` | time-ordered id; sorting by it gives history order |
| parent_checkpoint_id | `1f1fbaca-1ce3-6d7b-8004-11932ef23e29` | the checkpoint before this one; history is a linked list |
| type | `msgpack` | how the blob is serialized |
| checkpoint | 3,166 bytes | the state: `messages`, `script`, which branch to take next, version counters |
| metadata | `{"source": "loop", "step": 5, "parents": {}}` | step number in the run |

Decoded, the blob's `channel_values` holds `messages`, `script` and
`branch:to:approval`: "the next node to run is approval". The `writes` table holds
*pending writes*: outputs of a step that has started but whose checkpoint is not written
yet. That is where the interrupt and the human's answer live (section 6).

Each checkpoint stores the full message list, so blobs grow: 865 bytes at the first
checkpoint of the first demo run, 4,276 at the last.

**Code.** `graph.py`:

```python
@contextmanager
def open_graph(db_path):
    conn = sqlite3.connect(db_path, check_same_thread=False, timeout=30)
    try:
        yield build(db_path).compile(checkpointer=SqliteSaver(conn))
    finally:
        conn.close()
```

- `check_same_thread=False`: LangGraph may run nodes on worker threads; `SqliteSaver`
  guards the connection with its own lock (read in its source, `self.lock`).
- `compile(checkpointer=...)` is the only line that makes the graph durable.
- A fresh graph per operation, closed afterwards. Slack clicks arrive on different
  threads (section 14); none of them share a connection.

And the thread id goes in the config on every call (`runner.py`):

```python
def _cfg(thread_id):
    return {"configurable": {"thread_id": thread_id}}
```

**Why this way.** SQLite because it needs no server and the tests need nothing installed
(ADR 0001). Same file as the app data so there is one path to pass around.

**Interview.** *"What exactly is saved, and when?"* After every super-step (one round of
nodes), the channel values (the state), their version numbers, and metadata, keyed by
thread id and a time-ordered checkpoint id that links to its parent. Outputs of a step
still in progress, including interrupts and resume values, are saved as pending writes.
Resuming means loading the latest checkpoint for the thread and applying its pending
writes.

---

## 6. Interrupts and resume

**Analogy.** A form that needs a manager's signature. The clerk fills it in, puts it in
the manager's tray, and goes home. Days later the manager signs it, and any clerk on
shift can pick it up and carry on.

**Plain words.** Inside a node, `interrupt(payload)` stops the graph and saves
everything. The caller gets the payload back ("please approve this email"). Later,
someone calls the graph again with `Command(resume=answer)` and the same thread id; the
graph continues and `interrupt()` returns `answer`.

**In this repo.** The `approval` node calls `interrupt()` once per risky tool call.
`gate run` prints the payload and exits. `gate approve` (or a Slack click) resumes.

**Deeper.** The two real `writes` rows saved at the paused checkpoint, decoded:

| field | `__interrupt__` row | `__resume__` row |
|---|---|---|
| thread_id | `demo-1` | `demo-1` |
| checkpoint_id | `1f1fbaca-1cec-...` | same |
| task_id | `57062ca5-0694-4fa2-4ed4-cc621b587e6c` | same task |
| task_path | `~__pregel_pull, approval` | same |
| idx | -3 | -4 |
| channel | `__interrupt__` | `__resume__` |
| value | `Interrupt(value={'tool_call_id': 'call_2_0', 'tool': 'send_dunning_email', 'args': {...}, 'summary': 'Email Acme Corp <billing@acme.test> about INV-1001: ...'}, id='c234d66d32552677c77121ad5c40ec18')` | `[{'decision': 'approve', 'by': 'alice', 'reason': None}]` |

The interrupt row was written by process A. The resume row was written by process B,
25 seconds later. Negative `idx` values mark these special channels. The same task id on
both is how LangGraph knows which answer belongs to which paused node.

Each interrupt gets an `id`. We resume with `Command(resume={id: value})` rather than a
bare value, so the answer goes to exactly that interrupt even when a node has asked
twice (two risky calls in one turn).

**Code.** The node, `graph.py`:

```python
def approval(state: State, config):
    thread_id = config["configurable"]["thread_id"]
    decisions = {}
    for call in state["messages"][-1].tool_calls:
        if not tools.needs_approval(call["name"], call["args"]):
            continue
        with db.connect(db_path) as conn:
            summary = tools.describe(conn, call["name"], call["args"])
            db.request_approval(conn, thread_id, call, summary)
        decisions[call["id"]] = interrupt({
            "tool_call_id": call["id"], "tool": call["name"],
            "args": call["args"], "summary": summary,
        })
    return {"decisions": decisions}
```

- `config["configurable"]["thread_id"]`: LangGraph passes the run config into nodes that
  ask for it.
- `db.request_approval`: records the request in our own `approvals` table (for `gate
  pending`, Slack and the double-click check). Safe to repeat (section 7).
- `interrupt({...})`: first time, raises a special exception that stops the graph. On
  resume, returns the human's answer.
- The payload has everything an approver needs: what tool, exact arguments, a readable
  summary with the real recipient.

The resume side, `runner.py`, `decide()`:

```python
value = {"decision": decision, "by": by, "reason": reason}
return _drive(graph, db_path, thread_id,
              Command(resume={waiting[tool_call_id].id: value}), steps)
```

- `waiting` maps tool call id to the pending `Interrupt` object, read from
  `graph.get_state(...).interrupts`.

**Why this way.** Rejected: Temporal (needs a server and a worker; ADR 0002) and a
status column with a polling loop (hand-built state machine). `interrupt()` keeps the
pause inside the graph, at the exact line it happens.

**Interview.** *"How does the second process know where to continue?"* It does not need
to know. It loads the latest checkpoint for the thread id: the state says the next node
is `approval`, and the pending writes hold the interrupt. Passing `Command(resume=...)`
adds the answer, LangGraph re-runs `approval`, and `interrupt()` returns the answer this
time.

---

## 7. Why the node re-runs on resume

**Analogy.** A recipe card you follow from the top every time you come back to the
kitchen. If step 1 is "crack two eggs into the bowl", the second time through you will
have four eggs, unless step 1 says "make sure there are two eggs in the bowl".

**Plain words.** LangGraph does not freeze a running Python function. On resume it
calls the node function again from its first line. When it reaches `interrupt()`, which
now has an answer, it returns the answer instead of stopping. Everything above the
`interrupt()` line runs again.

**In this repo.** The trajectories show it: `node approval, interrupt, resume, node
approval`. With two risky calls in one turn, the approval node ran three times
(`two-risky-calls-same-turn-both-approved`). A throwaway test before writing any code
confirmed it: a node with two interrupts printed "run a" three times.

**Deeper.** How does `interrupt()` know it has an answer? In the installed
`langgraph/types.py`, it counts interrupts within the task
(`scratchpad.interrupt_counter()`) and looks up resume values by that index. First
`interrupt()` call gets resume value 0, second gets 1. That is why the order of
`interrupt()` calls inside a node must be the same on every run: no randomness, no
reading a clock to decide whether to interrupt.

So the rule is: **code before `interrupt()` must be safe to run many times.**

**Code.** `db.py`, `request_approval()`:

```python
cur = conn.execute(
    "INSERT OR IGNORE INTO approvals"
    " (thread_id, tool_call_id, tool, args, summary, status, requested_at)"
    " VALUES (?, ?, ?, ?, ?, 'pending', ?)", ...)
if cur.rowcount:
    audit(conn, thread_id, "approval_requested", "agent", {...})
```

- `approvals` has `PRIMARY KEY (thread_id, tool_call_id)`. The second time, `INSERT OR
  IGNORE` inserts nothing and `rowcount` is 0.
- The audit row is written only when the insert happened. The demo's audit trail has
  one `approval_requested` even though the node ran twice.

If this had been a plain `INSERT` plus an unconditional audit append, every resume would
have added a duplicate request and a duplicate audit event. If it had posted to Slack
here, every resume would post another message; that is why Slack posting happens in the
caller, after the graph returns, not inside the node.

**Why this way.** Not a LangGraph quirk to work around; it is the contract. A
checkpointing system cannot save a half-run Python stack frame, so it saves the inputs and
replays the function.

**Interview.** *"You put a `send_email()` call just before `interrupt()`. What goes
wrong?"* The email is sent every time the node runs: once when it first pauses, again on
each resume. Anything before `interrupt()` must be idempotent, or move the side effect
into a node after the approval.

---

## 8. SQLite transactions

**Analogy.** A bathroom with a lock. Checking that it is free and walking in has to be
one action; if you check, then someone else slips in, then you walk in, you have a
problem.

**Plain words.** A transaction groups several database statements so they all happen or
none do, and so other connections cannot change things in between.

**In this repo.** Every "read, then write based on what I read" runs inside `db.tx()`:
appending to the audit chain (read the last hash, insert the next row), recording a
decision, executing a risky tool.

**Deeper.** Python's `sqlite3` by default opens transactions for you, but only right
before an `INSERT`/`UPDATE`/`DELETE`, not before a `SELECT`. So "SELECT then INSERT"
is not atomic by default. We turn that off (`isolation_level=None`) and open transactions
ourselves with `BEGIN IMMEDIATE`, which takes SQLite's write lock at the start. Another
connection that tries the same waits (up to `timeout=30` seconds) instead of reading
stale data. SQLite allows one writer at a time for the whole file; that is the cost
(ADR 0001).

**Code.** `db.py`:

```python
@contextmanager
def connect(path):
    conn = sqlite3.connect(path, isolation_level=None, timeout=30)
    conn.row_factory = sqlite3.Row
    ...

@contextmanager
def tx(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
```

- `isolation_level=None`: no hidden transactions.
- `row_factory = sqlite3.Row`: rows can be read by column name (`row["status"]`).
- `BEGIN IMMEDIATE`: lock first, then read.
- `BaseException`, not `Exception`: also rolls back on `KeyboardInterrupt`/`SystemExit`.
- A `return` inside `with db.tx(conn):` leaves the block normally, so it commits. The
  refusal path relies on that to keep its audit row.

**Why this way.** Without `IMMEDIATE`, two processes could both read the same last
audit hash and both link to it, forking the chain. Or both could see "no email with this
key yet" and both send.

**Interview.** *"What is the difference between BEGIN, BEGIN IMMEDIATE and BEGIN
EXCLUSIVE in SQLite?"* `BEGIN` (deferred) takes no lock until the first read or write,
and upgrading from read to write can fail with "database is locked". `IMMEDIATE` takes
the write lock up front; readers can still read. `EXCLUSIVE` also blocks readers (in WAL
mode it behaves like `IMMEDIATE`). For read-then-write, use `IMMEDIATE`.

---

## 9. Idempotency: exactly one email

**Analogy.** A cheque number. If the bank sees cheque #1042 twice, it pays it once.

**Plain words.** Give every side effect a name that stays the same if you try it again.
Before doing it, check whether that name has been done. The database refuses a second
row with the same name.

**In this repo.** The key is `thread_id:tool_call_id`, e.g. `demo-1:call_2_0`. Real
`outbox` row from the demo:

| field | value | meaning |
|---|---|---|
| id | 1 | row number |
| idempotency_key | `demo-1:call_2_0` | run `demo-1`, tool call `call_2_0`; UNIQUE |
| invoice_id | `INV-1001` | |
| to_email | `billing@acme.test` | from the `customers` table, not from the model |
| subject | `Reminder: invoice INV-1001 is past due` | from the model |
| body | `Hello, our records show invoice INV-1001 is past due. Please arrange payment or reply if you think this is a mistake.` | from the model |
| created_at | `2026-12-19T13:04:14+00:00` | when it was "sent" |

**Deeper.** Two different things can cause a second attempt:

1. **Replay after a crash.** The email row is committed, then the process dies before
   LangGraph saves the checkpoint after the tools node. On recovery LangGraph re-runs the
   tools node (section 7 again: whole node from the top). The tool call id comes from the
   AI message, which is in the checkpoint, so the key is identical.
2. **A second click.** Handled one step earlier, in section 10.

Why `thread_id` + `tool_call_id` and not a hash of the arguments? Two runs that send the
same reminder text on different days are two real emails. Why not a random id? A new
random id on retry is a new email.

**Code.** `tools.py`:

```python
def send_dunning_email(conn, args, key, thread_id):
    with db.tx(conn):
        if _replayed(conn, "outbox", key, thread_id):
            return f"already sent: this reminder went out earlier (key {key})."
        inv = _invoice(conn, args.get("invoice_id"))
        if not inv:
            return f"error: no invoice {args.get('invoice_id')!r}"
        if inv["status"] != "open" or inv["balance_cents"] <= 0:
            return _refuse(conn, inv, key, thread_id, "a payment reminder is no longer needed")
        conn.execute("INSERT INTO outbox (idempotency_key, ...) VALUES (?, ...)", (key, ...))
        db.audit(conn, thread_id, "side_effect_executed", "system", {...})
    return f"sent: reminder for {inv['id']} to {inv['email']}."
```

- One `BEGIN IMMEDIATE` transaction around all of it: the check and the insert cannot be
  split by another writer.
- `_replayed` first: if the key exists, report the earlier result and write a
  `side_effect_deduplicated` audit row. This order matters (WHAT_BROKE.md #3: an earlier
  version checked the invoice first and lied after a crash-then-payment).
- `idempotency_key TEXT NOT NULL UNIQUE` in the schema is the last line of defence. If
  some future code path skips the check, the insert raises and the transaction rolls back.
- The audit row is in the same transaction as the email row: both or neither.

Real audit rows from a crash test (process killed with `os._exit(9)` right after the
insert, then `gate resume`):

```
 7 side_effect_executed     system   {"key":"c1:call_2_0","to":"billing@acme.test",...}
 8 tool_called              agent    {... "tool":"send_dunning_email","tool_call_id":"call_2_0"}
 9 side_effect_deduplicated system   {"key":"c1:call_2_0"}
```

**Why this way.** The database is the only thing both attempts share. A Python-side
`if already_sent:` flag dies with the process.

**Interview.** *"Is this exactly-once delivery?"* Exactly-once into our outbox table,
yes. For a real email provider, no: if we called the provider and crashed before
recording it, we could call again. The fix is to pass the same key to a provider that
supports idempotency keys, or to have a separate worker send each outbox row and mark it
sent (the transactional outbox pattern). Truly exactly-once delivery across two systems
needs the other system's cooperation.

---

## 10. Two clicks at once: compare-and-set

**Analogy.** Two people grab the last concert ticket at the same moment. The ticket
system sells it to whoever's request hits the database first and tells the other one
"sold out".

**Plain words.** Recording a decision is a conditional update: "set status to approved,
but only if it is still pending". The database tells us how many rows changed. One means
we won; zero means someone else already decided.

**In this repo.** `approvals` table, real row after the demo:

| field | value |
|---|---|
| thread_id | `demo-1` |
| tool_call_id | `call_2_0` |
| tool | `send_dunning_email` |
| args | `{"invoice_id": "INV-1001", "subject": "Reminder: invoice INV-1001 is past due", "body": "..."}` |
| summary | `Email Acme Corp <billing@acme.test> about INV-1001: "Reminder: invoice INV-1001 is past due"` |
| status | `approved` (was `pending`) |
| decided_by | `alice` |
| reason | NULL |
| requested_at | `2026-12-19T13:03:49+00:00` |
| decided_at | `2026-12-19T13:04:14+00:00` |

**Deeper.** Only the winner resumes the graph. The loser never touches the graph, so the
graph is never resumed twice for one interrupt. Measured: 40 rounds of three threads
calling `decide()` at the same instant; every round had one winner, two "already
decided", one email.

**Code.** `db.py`:

```python
def record_decision(conn, thread_id, tool_call_id, decision, by, reason) -> bool:
    status = {"approve": "approved", "reject": "rejected"}[decision]
    with tx(conn):
        cur = conn.execute(
            "UPDATE approvals SET status = ?, decided_by = ?, reason = ?, decided_at = ?"
            " WHERE thread_id = ? AND tool_call_id = ? AND status = 'pending'", ...)
        if cur.rowcount == 0:
            return False
        audit(conn, thread_id, status, by, {"tool_call_id": tool_call_id, "reason": reason})
        return True
```

- `AND status = 'pending'` is the "compare"; `SET status = ?` is the "set". One statement,
  so no gap.
- `rowcount == 0`: lost the race, or it was decided long ago. Either way, nothing to do.
- The `approved` audit row is written by the winner only, with the decider as actor.

`runner.decide()` raises `AlreadyDecided("already approved by alice at ...")` for the
loser; the CLI prints it, Slack shows it privately to the clicker.

**Why this way.** A lock in Python only works inside one process. The CLI and the Slack
listener are different processes. The database is shared, so the lock lives there.

**Interview.** *"Why not check the status first, then update?"* Two requests can both
read "pending" before either writes. Putting the condition in the `WHERE` makes the check
and the write one atomic statement.

---

## 11. Crash recovery

**Analogy.** A courier's delivery log. If the van breaks down, the next courier reads
the log, sees what was signed for and what was not, and finishes the route.

**Plain words.** `gate resume <thread_id>` finishes a run whose process died. It
handles two cases.

**In this repo.**

1. **Died after the decision was saved, before the graph moved.** The approvals row says
   `approved`; the graph is still paused on the interrupt. Clicking again would only say
   "already approved". `resume` reads the stored decision and resumes with it.
   (`test_crash_after_decision_before_resume`)
2. **Died in the middle of a node** (say, right after the email insert). The graph has no
   interrupt, but `get_state(...).next` is `("tools",)`: the tools node never finished.
   `resume` calls the graph with no input, which re-runs that node from the last
   checkpoint. The idempotency key stops the second email.
   (`test_crash_between_send_and_checkpoint`, separate OS processes)

**Code.** `runner.py`:

```python
def resume(db_path, thread_id) -> Outcome:
    with open_graph(db_path) as graph:
        snap = graph.get_state(_cfg(thread_id))
        if snap.interrupts:
            intr = snap.interrupts[0]
            ...row = db.get_approval(conn, thread_id, intr.value["tool_call_id"])
            if row["status"] == "pending":
                raise GateError(f"thread {thread_id} is still waiting for a human")
            value = {"decision": "approve" if row["status"] == "approved" else "reject",
                     "by": row["decided_by"], "reason": row["reason"]}
            return _drive(graph, db_path, thread_id, Command(resume={intr.id: value}))
        if snap.next:  # died mid-node: re-run it from the last checkpoint
            return _drive(graph, db_path, thread_id, None)
        raise GateError(f"thread {thread_id} has nothing to resume")
```

- `snap.interrupts`: interrupts still waiting for an answer.
- `snap.next`: nodes scheduled to run next. Empty means the run finished.
- `graph.stream(None, config)`: "continue from where you are"; no new input.

**Why this way.** Recovery is an explicit command, not automatic. Automatic retry needs
a supervisor that knows a process died, which is what Temporal provides (ADR 0002). For a
gate that waits on humans anyway, an operator command is enough. Running `resume` twice
at the same moment is not guarded; side effects would still be exactly-once (section 9),
but the graph could be stepped twice.

**Interview.** *"How do you test a crash?"* Really crash. The durability test starts a
second Python process that wraps the email tool so it calls `os._exit(9)` right after the
insert commits. `os._exit` skips `finally` blocks and exit handlers, like a power cut.
Then a third process runs `gate resume` and the test counts outbox rows and audit events.

---

## 12. Re-checking the invoice when the action runs

**Analogy.** Your manager approved a refund on Monday. On Wednesday you notice the
customer already got a refund from someone else. You do not issue a second refund just
because Monday's approval says so.

**Plain words.** An approval means "yes, given what I was shown". Days may pass. The
tool checks the facts again at the moment it acts, and refuses if they changed.

**In this repo.** `test_paid_while_waiting_is_refused`: the run pauses, the customer
pays, alice approves. The tool returns "refused: INV-1001 is now paid with balance $0.00,
so a payment reminder is no longer needed. Nothing was done." and writes
`side_effect_refused` to the audit chain. The model gets that message as the tool result
and can report it. Eval cases `paid-before-*` cover it for credits too. Credits are also
refused if they no longer fit the balance (`credit-exceeds-balance-refused`).

A real `invoices` row, field by field (INV-1001, before any payment):

| field | value | meaning |
|---|---|---|
| id | `INV-1001` | |
| customer_id | `C-01` | Acme Corp, `billing@acme.test` |
| amount_cents | 120000 | $1,200.00 invoiced |
| balance_cents | 120000 | $1,200.00 still owed |
| due_date | `2026-11-15` | |
| status | `open` | becomes `paid` when the balance reaches 0 |

**Deeper.** The check runs inside the same `BEGIN IMMEDIATE` transaction as the insert
(section 9), so a payment cannot land between "still open?" and "send". A check at
approval time would leave a gap; a check at request time would miss everything that
happens while the request waits, which is the whole point.

**Code.** `tools.py`, inside `send_dunning_email` (shown in full in section 9):

```python
if inv["status"] != "open" or inv["balance_cents"] <= 0:
    return _refuse(conn, inv, key, thread_id, "a payment reminder is no longer needed")
```

and in `apply_credit`:

```python
if inv["status"] != "open" or cents > inv["balance_cents"]:
    return _refuse(conn, inv, key, thread_id, f"a ${cents / 100:.2f} credit does not fit")
```

**Why this way.** See ADR 0007. The replay check comes first so a real past send is
never reported as refused.

**Interview.** *"Approved actions can go stale. Where do you check?"* At execution, in
the same transaction as the write. Tell the model and the audit log why it refused.

---

## 13. The audit hash chain

**Analogy.** A paper ledger where each page carries a wax seal pressed with a summary of
the previous page. Tear out or alter a page and the seals after it no longer match.

**Plain words.** Every audit row stores a fingerprint (SHA-256 hash) of its own content
plus the previous row's fingerprint. Change any old row and its fingerprint no longer
matches what the next row recorded.

**In this repo.** Two real rows from `demo.db`:

| field | row 4 | row 5 |
|---|---|---|
| id | 4 | 5 |
| thread_id | `demo-1` | `demo-1` |
| ts | `2026-12-19T13:03:49+00:00` | `2026-12-19T13:04:14+00:00` |
| event | `approval_requested` | `approved` |
| actor | `agent` | `alice` |
| data | `{"args":{...},"tool":"send_dunning_email","tool_call_id":"call_2_0"}` | `{"reason":null,"tool_call_id":"call_2_0"}` |
| prev_hash | `aa51a8c4...cf2f143e` | `51564a98...cbe5ba23` |
| hash | `51564a98...cbe5ba23` | `d112bacc...0cee561` |

Row 5's `prev_hash` equals row 4's `hash`. Row 1's `prev_hash` is 64 zeros.

Events recorded: `run_started`, `tool_called`, `approval_requested`, `approved` /
`rejected` (actor = the human), `side_effect_executed`, `side_effect_deduplicated`,
`side_effect_refused`, `run_finished`.

**Deeper.**

- `hash = sha256(json([prev_hash, thread_id, ts, event, actor, data]))`. The data column
  is stored as the exact JSON string that was hashed, so verification never depends on
  re-serializing a dict the same way.
- One chain for the whole table, not one per run. Deleting a whole run's rows would leave
  per-run chains valid; a global chain breaks.
- Two triggers abort any `UPDATE` or `DELETE` on the table. The chain is the second line:
  the test drops a trigger, edits the `approved` row's actor to `mallory`, and
  `verify_audit` returns `(False, id_of_that_row)`.
- Limits: deleting the newest rows is not detected (the shorter chain is valid), and
  someone with write access can recompute every hash. Fix both by publishing the latest
  hash somewhere else. Not built (ADR 0005).

**Code.** `db.py`:

```python
def audit(conn, thread_id: str, event: str, actor: str, data: dict) -> None:
    last = conn.execute("SELECT hash FROM audit ORDER BY id DESC LIMIT 1").fetchone()
    prev_hash = last["hash"] if last else GENESIS
    ts = now()
    data_json = json.dumps(data, sort_keys=True, separators=(",", ":"))
    conn.execute("INSERT INTO audit (...) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (thread_id, ts, event, actor, data_json, prev_hash,
         _row_hash(prev_hash, thread_id, ts, event, actor, data_json)))

def verify_audit(conn) -> tuple[bool, int | None]:
    prev_hash = GENESIS
    for r in conn.execute("SELECT * FROM audit ORDER BY id"):
        expected = _row_hash(prev_hash, r["thread_id"], r["ts"], r["event"], r["actor"], r["data"])
        if r["prev_hash"] != prev_hash or r["hash"] != expected:
            return False, r["id"]
        prev_hash = r["hash"]
    return True, None
```

- `audit()` must be called inside `tx()`: reading the last hash and inserting the next
  row is one atomic step, so two writers cannot fork the chain.
- `sort_keys=True`: the same dict always gives the same string.
- `verify_audit` checks both that each row links to the previous one and that each row's
  own hash matches its content.

Try it: `uv run gate --db demo.db audit demo-1 --verify`.

**Why this way.** Cheap, no network, and the property is easy to state: any edit to a
past row is detectable. A signing service or external ledger is stronger and a dependency.

**Interview.** *"Is a hash chain tamper-proof?"* Tamper-evident, not tamper-proof. It
proves the log is internally consistent. Anyone who can rewrite the whole table can
recompute it. To prove it is the original log, anchor the newest hash outside the
system (a Slack message, an email to auditors, a transparency log) at regular intervals.

---

## 14. Slack Socket Mode

**Analogy.** Instead of giving Slack your home address so it can post letters to you
(a public URL), you phone Slack and keep the line open; it tells you about clicks over
that call.

**Plain words.** The bot opens an outgoing websocket to Slack. Button clicks arrive over
it. No public web server needed.

**In this repo.** `gate run` posts a message with the summary, the exact arguments and
Approve/Reject buttons. `gate serve` listens. On a click, the handler checks the clicker
is on the allow-list, records the decision, resumes the graph, and edits the message to
"Approved by @alice". A second click gets a private "Nothing changed: already approved
by ..." reply. If the agent then asks for another risky action, a new message is posted.

**Deeper.**

- Slack needs an acknowledgement within 3 seconds. The listener calls `ack()` first.
  In Bolt (`slack_bolt/listener/thread_runner.py`), with the default
  `process_before_response=False`, the listener runs on a worker thread and the
  acknowledgement goes back as soon as `ack()` is called, so the slow graph resume after
  it does not delay the ack.
- The Socket Mode client hands events to a pool of 10 threads (`concurrency=10` in
  `slack_sdk/socket_mode/builtin/client.py`). Two clicks really can be processed at the
  same time, which is why section 10 exists.
- The button `value` carries `{"thread_id", "tool_call_id"}`, so each button names the
  exact request it belongs to. An old button for an already-decided request gets
  "already decided", not a decision on whatever is pending now.
- Reject from Slack records the reason "rejected in Slack". A typed reason would need a
  modal. The CLI takes `--reason`.

**Code.** `slack_app.py`:

```python
def handle_action(db_path, approvers: set[str], channel: str, body: dict, client) -> None:
    user = body["user"]["id"]
    action = body["actions"][0]
    ref = json.loads(action["value"])
    decision = "approve" if action["action_id"] == APPROVE else "reject"
    where = {"channel": body["channel"]["id"]}

    if user not in approvers:
        client.chat_postEphemeral(**where, user=user, text="You are not on the approver list for this gate.")
        return
    ...
    try:
        outcome = runner.decide(db_path, ref["thread_id"], decision, by=user, reason=reason,
                                tool_call_id=ref["tool_call_id"])
    except runner.GateError as e:  # includes AlreadyDecided
        client.chat_postEphemeral(**where, user=user, text=f"Nothing changed: {e}.")
        return
    client.chat_update(**where, ts=body["message"]["ts"], text=f"{verb} by <@{user}>", blocks=[...])
    if outcome.status == "paused":
        post_request(client, channel, outcome.thread_id, outcome.pending)
```

- `user not in approvers`: authorization is ours. Anyone in the channel can click; only
  the allow-list counts. An empty allow-list means nobody can approve (fail closed).
- `chat_postEphemeral`: only the clicker sees it.
- `chat_update` with the original message `ts`: replaces the buttons with who decided, so
  nobody else is tempted to click.
- No Bolt import in this function, so tests pass a fake client that records calls
  (`tests/test_slack.py`).

```python
@app.action(APPROVE)
@app.action(REJECT)
def on_click(ack, body, client):
    ack()
    handle_action(db_path, approvers, channel, body, client)
```

**Why this way.** No public URL, no tunnel, no request signing for a laptop demo (ADR
0004). Keeping the logic out of the Bolt callback keeps it testable.

**Interview.** *"How do you make sure only finance can approve?"* Check the Slack user id
of the clicker against an allow-list on the server, every click. Never trust anything in
the message itself. Record the id in the audit chain as the actor.

---

## 15. The scripted model

**Analogy.** A rehearsal with an understudy who reads lines from a script. Same lines
every time, so you can test the lighting and the stage, not the acting.

**Plain words.** A fake model that returns pre-written replies (including tool calls)
in order. Tests, the demo, CI and the eval cases use it. No key, no cost, same result
every run.

**In this repo.** `model.py`, `ScriptedModel`. The CLI's default script looks up the
invoice, reads its payments, asks to send one reminder, then finishes.

**Deeper.** The scripted model must work across processes. langchain-core ships
`FakeMessagesListChatModel`, but it keeps an internal counter `i` (read in its source),
so process B would start again at reply 0. `ScriptedModel` has no counter: it counts the
AI messages already in the conversation. The conversation comes from the checkpoint, so
any process picks the right turn. The script itself is stored in the graph state, so it
travels with the checkpoint too.

**Code.**

```python
class ScriptedModel(BaseChatModel):
    script: list[dict]

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        turn = sum(isinstance(m, AIMessage) for m in messages)
        if turn >= len(self.script):
            raise ScriptExhausted(...)
        step = self.script[turn]
        calls = [
            {"name": c["name"], "args": c.get("args", {}), "id": c.get("id", f"call_{turn}_{i}")}
            for i, c in enumerate(step.get("tool_calls", []))
        ]
        message = AIMessage(content=step.get("content", ""), tool_calls=calls)
        return ChatResult(generations=[ChatGeneration(message=message)])
```

- Subclassing `BaseChatModel` means `.invoke()` works exactly like a real chat model.
- `turn = sum(...)`: the stateless trick.
- Default ids `call_<turn>_<index>` are deterministic, so idempotency keys are too
  (`demo-1:call_2_0`).
- Running out of script raises, which the eval adapter reports as `failed`.

Live mode, opt-in:

```python
def live_model():
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise RuntimeError("AGENT_MODEL=live needs ANTHROPIC_API_KEY")
    from langchain_anthropic import ChatAnthropic
    return ChatAnthropic(model=LIVE_MODEL).bind_tools(SCHEMAS)
```

- The import is inside the function, so the package is only needed with
  `uv sync --extra live`.

**Why this way.** ADR 0006. The tests are about the gate, the checkpoints and the side
effect rules; none of those depend on what a real model would say.

**Interview.** *"Your tests use a fake model. What do they not prove?"* They do not
prove a real model makes good choices: picks the right tool, writes a sensible email,
stops after a rejection. That is what the trajectory evals are for, run against the live
model, with costs measured from the token counts.

---

## 16. Trajectories and evals

**Analogy.** Grading a maths exam on the working, not just the final number.

**Plain words.** A trajectory is the ordered list of what the agent did: which nodes ran,
which tools ran with which arguments, where it paused and how the human answered. An eval
harness can compare a new trajectory with a known-good one and flag changes, for example
"it used to look up the invoice before emailing; now it does not".

**In this repo.** `evals/adapter.py` turns a case file into a trajectory.
`evals/cases/` has 28 cases. `uv run python -m evals.run` runs them all. A real
trajectory, case `reminder-approved-credit-rejected`, shortened to type:name:

```
node:agent, node:tools, tool_call:lookup_invoice, node:agent,
node:approval, interrupt:approval, resume:approve, node:approval, node:tools,
tool_call:send_dunning_email, node:agent,
node:approval, interrupt:approval, resume:reject, node:approval, node:tools, node:agent
final.status = rejected
```

The second `node:tools` has no `tool_call`: the credit was rejected, so it never ran.

**Deeper.**

- Steps come from `graph.stream(..., stream_mode=["tasks", "custom"])`. A `tasks` event
  with an `input` key is a node starting. The tools node emits a `custom` event with
  `get_stream_writer()` each time a tool actually runs.
- Interrupt and resume steps are added by the adapter, which is the one answering.
- The interrupt payload in the trajectory is only `{"tool", "args"}`. A live model's tool
  call ids are random; including them would make every comparison fail.
- `usage` sums the token counts the model reported on each AI message. The scripted model
  reports none, so zeros.

**Code.** `runner.py`, `_drive()`:

```python
for mode, chunk in graph.stream(inp, _cfg(thread_id), stream_mode=["tasks", "custom"]):
    if steps is None:
        continue
    if mode == "tasks" and "input" in chunk:  # a task-start event
        steps.append({"type": "node", "name": chunk["name"]})
    elif mode == "custom":
        steps.append(chunk)
```

and in `graph.py`, `run_tools`:

```python
write({"type": "tool_call", "name": call["name"], "args": call["args"]})
text = tools.execute(conn, call, thread_id)
```

**Why this way.** The trajectory is produced by the same code path as production runs
(`start_run`, `decide`), not a separate simulator, so what is graded is what runs.

**Interview.** *"Why grade trajectories rather than final answers?"* Two agents can both
end with "Sent a reminder" while one checked the payment history first and the other
skipped it, or one asked for approval and the other found a path around it. The final
text hides the difference; the sequence of tool calls and pauses shows it.

---

## 17. How to explain the whole project in two minutes

"It is an approval gate for an AI agent that does accounts-receivable work. The agent
runs as a LangGraph state machine with a SQLite checkpointer. Read-only tools run freely.
A policy function decides which tool calls need a human: emails always, credits over
$100. Those go through an approval node that calls `interrupt()`, which saves the run and
stops. A human approves from Slack or the CLI, possibly days later, from a different
process, and the graph resumes from the checkpoint.

The interesting part is making that safe. LangGraph re-runs the interrupted node from the
top on resume, so everything before `interrupt()` is idempotent. Side effects carry an
idempotency key, thread id plus tool call id, enforced by a UNIQUE constraint inside an
immediate transaction, so a crash-and-replay sends one email. Decisions are a
compare-and-set on the approvals row, so two clicks give one decision. When the approved
action finally runs, it re-checks the invoice in the same transaction, so if the customer
paid in the meantime it refuses and says why. Every step goes into an append-only,
hash-chained audit table.

It is tested without any network: a scripted model, a fake Slack client, and real
separate processes for the durability tests, including one that kills itself with
`os._exit` right after sending to prove recovery does not send twice. The 28 eval cases
produce trajectories that an external harness can diff."

Then be ready for: what does not work yet (README, Known limits), what broke while
building it (docs/WHAT_BROKE.md), and why each choice was made (docs/adr/).
