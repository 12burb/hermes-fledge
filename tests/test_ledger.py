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



def test_a_write_registered_by_another_process_first_becomes_a_new_generation(tmp_path, monkeypatch):
    """Gateway and CLI can share a profile. If the other process records the skill after this one looked for
    it, this write must become the next generation, not a failed duplicate insert."""
    db = tmp_path / "data.db"
    ours, theirs = _file_ledger(db), _file_ledger(db)
    write = {"origin": "review", "agent_created": True, "session_id": "s", "turn_id": "t", "birth_level": "clean",
             "birth_reasons": [], "agent_hash": "h"}
    ours.ensure_skill("bootstrap")  # the schema exists before the race
    real_exec = ours._exec

    def lose_the_race(sql, params=()):
        if "INTO skills" in sql and "lights" in params and not theirs.get_skill("lights"):
            theirs.register_write("lights", **write)  # the other process inserts just before we do
        return real_exec(sql, params)
    monkeypatch.setattr(ours, "_exec", lose_the_race)
    record = ours.register_write("lights", **{**write, "agent_hash": "h2"})
    assert record["generation"] == 2 and record["agent_hash"] == "h2" and record["state"] == "fledgling"
    ours.close()
    theirs.close()
