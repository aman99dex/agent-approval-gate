#!/usr/bin/env bash
# Pause in one process, approve from another, prove one email and an intact audit chain.
set -euo pipefail
cd "$(dirname "$0")/.."
DB=demo.db
rm -f "$DB" "$DB-wal" "$DB-shm"
gate() { uv run -q gate --db "$DB" "$@"; }

echo "== 1. process A starts a run; it stops at the risky step and exits"
gate run --invoice INV-1001 --thread-id demo-1
echo
echo "== 2. nothing is running now. What is waiting for a human?"
gate pending
echo
echo "== 3. outbox before approval (empty)"
gate outbox
echo
echo "== 4. process B approves; the graph resumes from the checkpoint"
gate approve demo-1 --by alice
echo
echo "== 5. a second approval is refused"
gate approve demo-1 --by bob || echo "(exit code $?)"
echo
echo "== 6. outbox after approval"
gate outbox
echo
echo "== 7. audit trail and hash-chain check"
gate audit demo-1 --verify
