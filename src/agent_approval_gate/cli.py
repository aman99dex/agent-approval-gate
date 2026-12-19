"""`gate`: one entry point for runs, approvals, recovery, audit and the Slack listener."""

import argparse
import json
import os
import sys

from . import db, runner, slack_app
from .model import default_script, use_live


def _report(out: runner.Outcome) -> None:
    print(f"thread_id: {out.thread_id}")
    print(f"status:    {out.status}")
    if out.status == "paused":
        print(f"waiting:   {out.pending['summary']}")
        print(f"answer:    gate approve {out.thread_id} --by NAME"
              f"  |  gate reject {out.thread_id} --by NAME --reason TEXT")
        if os.environ.get("SLACK_BOT_TOKEN") and os.environ.get("SLACK_CHANNEL_ID"):
            from slack_sdk import WebClient

            slack_app.post_request(WebClient(os.environ["SLACK_BOT_TOKEN"]),
                                   os.environ["SLACK_CHANNEL_ID"], out.thread_id, out.pending)
            print("slack:     approval request posted")
    else:
        print(f"output:    {out.output}")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="gate", description=__doc__)
    p.add_argument("--db", default=os.environ.get("GATE_DB", "gate.db"))
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="start a run; it pauses at the first risky action")
    r.add_argument("--invoice", required=True)
    r.add_argument("--thread-id")
    r.add_argument("--script", help="JSON file with a model_script (default: built-in demo)")
    sub.add_parser("pending", help="list approvals waiting for a human")
    a = sub.add_parser("approve")
    a.add_argument("thread_id")
    a.add_argument("--by", required=True)
    j = sub.add_parser("reject")
    j.add_argument("thread_id")
    j.add_argument("--by", required=True)
    j.add_argument("--reason", required=True)
    rs = sub.add_parser("resume", help="finish a run whose process died mid-way")
    rs.add_argument("thread_id")
    sub.add_parser("serve", help="Slack Socket Mode listener for the buttons")
    au = sub.add_parser("audit")
    au.add_argument("thread_id")
    au.add_argument("--verify", action="store_true")
    sub.add_parser("outbox", help="show emails the agent has 'sent'")
    args = p.parse_args(argv)

    db.init(args.db)
    try:
        if args.cmd == "run":
            if use_live():
                script = None
            elif args.script:
                with open(args.script, encoding="utf-8") as f:
                    script = json.load(f)
            else:
                script = default_script(args.invoice)
            _report(runner.start_run(args.db, args.invoice, script, args.thread_id))
        elif args.cmd == "pending":
            for row in runner.pending(args.db):
                print(f"{row['thread_id']}  {row['requested_at']}  {row['summary']}")
        elif args.cmd == "approve":
            _report(runner.decide(args.db, args.thread_id, "approve", args.by))
        elif args.cmd == "reject":
            _report(runner.decide(args.db, args.thread_id, "reject", args.by, args.reason))
        elif args.cmd == "resume":
            _report(runner.resume(args.db, args.thread_id))
        elif args.cmd == "serve":
            slack_app.serve(args.db)
        elif args.cmd == "audit":
            with db.connect(args.db) as conn:
                for r in conn.execute("SELECT * FROM audit WHERE thread_id = ? ORDER BY id",
                                      (args.thread_id,)):
                    print(f"{r['id']:>3} {r['ts']} {r['event']:<24} {r['actor']:<8} {r['data']}")
                if args.verify:
                    ok, bad = db.verify_audit(conn)
                    print("chain: OK" if ok else f"chain: BROKEN at row {bad}")
                    return 0 if ok else 1
        elif args.cmd == "outbox":
            with db.connect(args.db) as conn:
                for r in conn.execute("SELECT * FROM outbox ORDER BY id"):
                    print(f"{r['created_at']}  to={r['to_email']}  key={r['idempotency_key']}")
                    print(f"  subject: {r['subject']}\n  body:    {r['body']}")
    except runner.GateError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
