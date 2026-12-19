import sqlite3

import pytest

from agent_approval_gate import db, runner

from conftest import email_script


def test_chain_verifies_then_breaks_on_edit(db_path):
    runner.start_run(db_path, "INV-1001", email_script(), thread_id="t1")
    runner.decide(db_path, "t1", "approve", by="alice")
    with db.connect(db_path) as conn:
        assert db.verify_audit(conn) == (True, None)

        # The table refuses edits outright...
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE audit SET actor = 'mallory' WHERE event = 'approved'")

        # ...and if someone with file access drops the guard, the chain still catches it.
        conn.execute("DROP TRIGGER audit_no_update")
        conn.execute("UPDATE audit SET actor = 'mallory' WHERE event = 'approved'")
        bad_id = conn.execute("SELECT id FROM audit WHERE event = 'approved'").fetchone()[0]
        assert db.verify_audit(conn) == (False, bad_id)


def test_chain_links_rows(db_path):
    runner.start_run(db_path, "INV-1001", email_script(), thread_id="t1")
    with db.connect(db_path) as conn:
        r = conn.execute("SELECT prev_hash, hash FROM audit ORDER BY id").fetchall()
    assert r[0]["prev_hash"] == db.GENESIS
    assert all(r[i]["prev_hash"] == r[i - 1]["hash"] for i in range(1, len(r)))
