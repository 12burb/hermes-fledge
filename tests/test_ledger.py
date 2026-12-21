"""Ledger storage behaviour that the engine flows don't reach: failed statements and schema setup."""

import sqlite3

import pytest
from fledge.ledger import Ledger


def _file_ledger(path):
    return Ledger(lambda: sqlite3.connect(path, timeout=0.1, check_same_thread=False))


def test_a_failed_write_does_not_keep_the_database_locked(tmp_path):
    """A statement that fails mid-transaction must not leave the shared connection holding the write lock,
    or every other Hermes process (gateway, CLI) sharing the profile gets 'database is locked'."""
    db = tmp_path / "data.db"
    ledger = _file_ledger(db)
    ledger.ensure_skill("lights")
    with pytest.raises(sqlite3.IntegrityError):
        ledger._exec("INSERT INTO skills (name, state, created_at, updated_at) VALUES ('lights', 'x', 0, 0)")
    assert not ledger.conn.in_transaction
    other = sqlite3.connect(db, timeout=0.1)
    other.execute("UPDATE skills SET note = 'from another process' WHERE name = 'lights'")
    other.commit()
    other.close()
    assert ledger.get_skill("lights")["note"] == "from another process"
    ledger.close()


def test_schema_setup_failure_closes_the_connection_and_retries(tmp_path):
    opened = []

    class Flaky(sqlite3.Connection):
        fail = True

        def executescript(self, script):
            if Flaky.fail:
                Flaky.fail = False
                raise sqlite3.OperationalError("database is locked")
            return super().executescript(script)

    def connect():
        conn = sqlite3.connect(tmp_path / "data.db", factory=Flaky, check_same_thread=False)
        opened.append(conn)
        return conn

    ledger = Ledger(connect)
    with pytest.raises(sqlite3.OperationalError):
        ledger.ensure_skill("lights")
    with pytest.raises(sqlite3.ProgrammingError):
        opened[0].execute("SELECT 1")  # the half-set-up handle was closed, not leaked
    assert ledger.ensure_skill("lights")["state"] == "veteran"  # the next call sets up a fresh one
    assert len(opened) == 2
    ledger.close()
