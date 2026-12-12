"""Scratch-database tests for the Migration feature.

The source database is a miniature OpenCode database with an old Windows
profile path and no event counter - the two things a copied database loses.
Nothing here touches the live database.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest

from dashboard.config import Settings
from dashboard.db import Database
from dashboard.maintenance import OperationError
from dashboard.migration import Migration, PathRewriter

pytestmark = pytest.mark.scratch

TARGET = "C:/Users/newuser"


def _schema(con: sqlite3.Connection) -> None:
    con.executescript(
        """
        PRAGMA foreign_keys=ON;
        CREATE TABLE project (
          id TEXT PRIMARY KEY, worktree TEXT NOT NULL, vcs TEXT, name TEXT,
          time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL,
          time_initialized INTEGER, sandboxes TEXT NOT NULL, commands TEXT,
          icon_url TEXT, icon_color TEXT, icon_url_override TEXT,
          time_active INTEGER NOT NULL, time_archived INTEGER);
        CREATE TABLE session_v2 (
          id TEXT PRIMARY KEY, project_id TEXT NOT NULL, directory TEXT NOT NULL,
          title TEXT, slug TEXT, agent TEXT, model TEXT, parent_id TEXT,
          fork_session_id TEXT, time_created INTEGER NOT NULL,
          time_updated INTEGER NOT NULL, time_busy INTEGER, time_idle INTEGER,
          time_archived INTEGER, time_compacting INTEGER, time_suspended INTEGER,
          FOREIGN KEY (project_id) REFERENCES project(id) ON DELETE CASCADE);
        CREATE TABLE session_message (
          id TEXT PRIMARY KEY, session_id TEXT NOT NULL, type TEXT NOT NULL,
          seq INTEGER NOT NULL, time_created INTEGER NOT NULL,
          time_updated INTEGER NOT NULL, data TEXT NOT NULL,
          UNIQUE (session_id, seq),
          FOREIGN KEY (session_id) REFERENCES session_v2(id) ON DELETE CASCADE);
        CREATE TABLE session_part (
          message_id TEXT NOT NULL, session_id TEXT NOT NULL,
          ordinal INTEGER NOT NULL, type TEXT, call_id TEXT,
          time_created INTEGER, time_updated INTEGER, data TEXT NOT NULL,
          PRIMARY KEY (message_id, ordinal),
          FOREIGN KEY (session_id) REFERENCES session_v2(id) ON DELETE CASCADE);
        CREATE TABLE project_directory (
          project_id TEXT NOT NULL, directory TEXT NOT NULL, type TEXT,
          strategy TEXT, time_created INTEGER NOT NULL,
          PRIMARY KEY (project_id, directory),
          FOREIGN KEY (project_id) REFERENCES project(id) ON DELETE CASCADE);
        CREATE TABLE worktree (
          project_id TEXT NOT NULL, worktree TEXT NOT NULL,
          time_created INTEGER NOT NULL, PRIMARY KEY (project_id, worktree),
          FOREIGN KEY (project_id) REFERENCES project(id) ON DELETE CASCADE);
        CREATE TABLE instruction_blob (hash TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE instruction_state (
          session_id TEXT PRIMARY KEY, epoch_start INTEGER, through_seq INTEGER,
          initial_values TEXT, current_values TEXT);
        CREATE TABLE event_sequence (
          aggregate_id TEXT PRIMARY KEY, seq INTEGER NOT NULL, owner_id TEXT);
        """
    )


def _insert_project(con: sqlite3.Connection, pid: str, worktree: str) -> None:
    con.execute(
        "INSERT INTO project VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (pid, worktree, "git", pid, 10, 10, None, "[]", None, None, None, None,
         10, None))


def _insert_session(con: sqlite3.Connection, sid: str, project_id: str,
                    directory: str, title: str) -> None:
    con.execute(
        "INSERT INTO session_v2 (id, project_id, directory, title, time_created, "
        "time_updated) VALUES (?,?,?,?,?,?)",
        (sid, project_id, directory, title, 100, 200))


def _insert_message(con: sqlite3.Connection, mid: str, sid: str, seq: int,
                    data: dict) -> None:
    con.execute(
        "INSERT INTO session_message VALUES (?,?,?,?,?,?,?)",
        (mid, sid, "user", seq, 100 + seq, 100 + seq, json.dumps(data)))


@pytest.fixture
def migration(scratch_db):
    settings = Settings(db_path=scratch_db,
                        data_dir=scratch_db.parent / "data",
                        opencode_dir=scratch_db.parent / "opencode")
    settings.ensure_dirs()
    with sqlite3.connect(scratch_db) as con:
        con.executescript(
            """
            CREATE TABLE session_part (
              message_id TEXT NOT NULL, session_id TEXT NOT NULL,
              ordinal INTEGER NOT NULL, type TEXT, call_id TEXT,
              time_created INTEGER, time_updated INTEGER, data TEXT NOT NULL,
              PRIMARY KEY (message_id, ordinal));
            CREATE TABLE instruction_blob (hash TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE instruction_state (
              session_id TEXT PRIMARY KEY, epoch_start INTEGER, through_seq INTEGER,
              initial_values TEXT, current_values TEXT);
            """
        )
    return Migration(settings, Database(scratch_db))


@pytest.fixture
def source_db(tmp_path):
    path = tmp_path / "source.db"
    con = sqlite3.connect(path)
    _schema(con)
    _insert_project(con, "p_old", "C:/Users/Damianos/projects/alpha")
    _insert_project(con, "p_live", "C:/tmp/one")
    _insert_session(con, "s_new", "p_old", "C:/Users/Damianos/projects/alpha", "alpha")
    _insert_session(con, "s1", "p_live", "C:/tmp/one", "one (old copy)")
    _insert_message(con, "snm1", "s_new", 1,
                    {"text": "edit C:\\Users\\Damianos\\projects\\alpha\\file.py",
                     "path": "/c/Users/Damianos/projects/alpha"})
    _insert_message(con, "snm2", "s_new", 2,
                    {"text": "cmake C_/Users/Damianos/projects/alpha"})
    for seq, mid in enumerate(("sm1", "sm2", "sm3"), start=1):
        _insert_message(con, mid, "s1", seq,
                        {"text": "old history %d C:\\Users\\Damianos\\x" % seq})
    con.execute(
        "INSERT INTO session_part VALUES (?,?,?,?,?,?,?,?)",
        ("snm1", "s_new", 1, "text", None, 1, 1,
         json.dumps({"path": "C:\\Users\\Damianos\\projects\\alpha"})))
    for mid in ("sm1", "sm2", "sm3"):
        con.execute(
            "INSERT INTO session_part VALUES (?,?,?,?,?,?,?,?)",
            (mid, "s1", 1, "text", None, 1, 1,
             json.dumps({"text": "old part C:\\Users\\Damianos\\x"})))
    con.execute(
        "INSERT INTO project_directory VALUES (?,?,?,?,?)",
        ("p_old", "C:/Users/Damianos/projects/alpha", "worktree", None, 10))
    con.execute("INSERT INTO worktree VALUES (?,?,?)",
                ("p_old", "C:/Users/Damianos/projects/alpha", 10))
    con.execute("INSERT INTO instruction_blob VALUES (?,?)",
                ("h1", json.dumps({"dir": "C:\\Users\\Damianos"})))
    con.execute("INSERT INTO instruction_state VALUES (?,?,?,?,?)",
                ("s_new", 0, 2, "{}", json.dumps({"dir": "C:\\Users\\Damianos"})))
    con.execute("INSERT INTO event_sequence VALUES (?,?,NULL)", ("s1", 3))
    con.commit()
    con.close()
    return path


def test_rewrite_path_variants():
    rewriter = PathRewriter(["Damianos"], TARGET)
    assert rewriter.rewrite("C:/Users/Damianos/a") == "C:/Users/newuser/a"
    assert rewriter.rewrite("C:\\Users\\Damianos\\a") == "C:\\Users\\newuser\\a"
    assert rewriter.rewrite("C:\\\\Users\\\\Damianos\\\\a") == "C:\\\\Users\\\\newuser\\\\a"
    assert rewriter.rewrite("/c/Users/Damianos/a") == "/c/Users/newuser/a"
    assert rewriter.rewrite("C_/Users/Damianos/a") == "C_/Users/newuser/a"
    for untouched in ("C:/Users/damianoshar/a", "/home/Damianos/a",
                      "F:/damianos/mous", "C:/Users/Public/a"):
        assert rewriter.rewrite(untouched) == untouched


def test_analyze_previews_without_writing(migration, source_db, scratch_db):
    before = scratch_db.read_bytes()
    analysis = migration.analyze(str(source_db), target=TARGET)
    assert scratch_db.read_bytes() == before
    assert analysis["sessions"]["new"] == 1
    assert analysis["sessions"]["existing"] == 1
    assert analysis["can_import"] is True
    assert analysis["counters"]["will_create"] == 1
    roots = {entry["root"] for entry in analysis["paths"]["roots"]}
    assert "C:/Users/Damianos" in roots
    assert analysis["truncated"][0]["id"] == "s1"
    assert analysis["truncated"][0]["missing"] == 2


def test_import_merges_rewrites_and_creates_counters(migration, source_db, scratch_db):
    con = sqlite3.connect(scratch_db)
    con.execute("UPDATE session_v2 SET directory='F:/damianos/mous' WHERE id='s1'")
    con.commit()
    con.close()

    result = migration.import_sessions(str(source_db), rewrite_payloads=True,
                                       target=TARGET, confirm=True)
    assert result.ok is True, result.to_dict()

    con = sqlite3.connect(scratch_db)
    con.row_factory = sqlite3.Row
    session = con.execute(
        "SELECT directory, project_id FROM session_v2 WHERE id='s_new'").fetchone()
    assert session["directory"] == "C:/Users/newuser/projects/alpha"
    assert session["project_id"] == "p_old"

    project = con.execute("SELECT worktree FROM project WHERE id='p_old'").fetchone()
    assert project["worktree"] == "C:/Users/newuser/projects/alpha"
    directory = con.execute(
        "SELECT directory FROM project_directory WHERE project_id='p_old'").fetchone()
    assert directory["directory"] == "C:/Users/newuser/projects/alpha"

    message = con.execute(
        "SELECT data FROM session_message WHERE id='snm1'").fetchone()["data"]
    assert "newuser" in message
    assert "Damianos" not in message
    part = con.execute(
        "SELECT data FROM session_part WHERE message_id='snm1'").fetchone()["data"]
    assert "newuser" in part
    assert "Damianos" not in part

    counter = con.execute(
        "SELECT seq FROM event_sequence WHERE aggregate_id='s_new'").fetchone()["seq"]
    assert counter == 2
    assert con.execute(
        "SELECT COUNT(*) FROM session_message WHERE session_id='s_new'").fetchone()[0] == 2
    assert con.execute(
        "SELECT COUNT(*) FROM session_message WHERE session_id='s1'").fetchone()[0] == 1
    assert con.execute(
        "SELECT directory FROM session_v2 WHERE id='s1'").fetchone()["directory"] \
        == "F:/damianos/mous"
    assert con.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    assert con.execute("PRAGMA foreign_key_check").fetchall() == []
    con.close()

    backups = list((scratch_db.parent / "data" / "backups").glob("opencode.db.backup-*"))
    assert backups, "the import did not write a pre-import backup"
    audit = (scratch_db.parent / "data" / "audit.log").read_text(encoding="utf-8")
    assert "import_sessions" in audit


def test_import_requires_confirmation(migration, source_db):
    with pytest.raises(OperationError, match="confirm"):
        migration.import_sessions(str(source_db), target=TARGET, confirm=False)


def test_analyze_refuses_the_live_database(migration, scratch_db):
    with pytest.raises(OperationError, match="same file"):
        migration.analyze(str(scratch_db))


def test_health_finds_counters_busy_and_foreign_paths(migration, scratch_db):
    now = int(time.time() * 1000)
    con = sqlite3.connect(scratch_db)
    con.execute("DELETE FROM event_sequence WHERE aggregate_id='s1'")
    con.execute("UPDATE session_v2 SET time_busy=?, time_idle=0 WHERE id='s1'",
                (now - 3_600_000,))
    con.execute("UPDATE session_v2 SET directory='C:/Users/Damianos/old' WHERE id='s2'")
    con.execute("UPDATE project SET worktree='C:/Users/Damianos/old' WHERE id='p2'")
    con.commit()
    con.close()

    health = migration.health(stale_minutes=30)
    assert health["sequence"]["total"] == 1
    assert health["sequence"]["problems"][0]["id"] == "s1"
    assert health["busy"]["total"] == 1
    assert health["busy"]["stale"][0]["id"] == "s1"
    assert health["path_drift"]["rows"] >= 2
    roots = {entry["root"] for entry in health["path_drift"]["items"]}
    assert "C:/Users/Damianos" in roots
    assert any("counter" in line for line in health["diagnosis"])
    assert any("busy" in line for line in health["diagnosis"])
    assert any("profile" in line for line in health["diagnosis"])


def test_health_marks_log_lines_historical_when_the_counter_is_clean(migration, scratch_db):
    con = sqlite3.connect(scratch_db)
    con.execute(
        "INSERT INTO session_v2 VALUES ('ses_log','p1','C:/tmp/one','log','slug-log',"
        "'build',NULL,NULL,NULL,1,1,NULL,NULL,NULL,NULL,NULL)")
    con.execute(
        "INSERT INTO session_message VALUES ('lm1','ses_log','user',1,1,1,'{}')")
    con.execute("INSERT INTO event_sequence VALUES ('ses_log', 1, NULL)")
    con.commit()
    con.close()

    log_dir = scratch_db.parent / "opencode" / "log"
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "opencode.log").write_text(
        "ERROR UNIQUE constraint failed: session_message.session_id, session_message.seq\n"
        "  session_id: ses_log\n", encoding="utf-8")

    health = migration.health()
    assert health["logs"]["hits"] >= 1
    assert health["logs"]["historical"] is True
    assert health["logs"]["active"] is False
    assert "ses_log" in health["logs"]["historical_sessions"]
    assert not any("sequence-collision" in line for line in health["diagnosis"])

    con = sqlite3.connect(scratch_db)
    con.execute("DELETE FROM event_sequence WHERE aggregate_id='ses_log'")
    con.commit()
    con.close()

    health = migration.health()
    assert health["logs"]["historical"] is False
    assert health["logs"]["active"] is True
    assert "ses_log" in health["logs"]["active_sessions"]
    assert any("sequence-collision" in line for line in health["diagnosis"])


def test_clear_stale_busy(migration, scratch_db):
    con = sqlite3.connect(scratch_db)
    con.execute("UPDATE session_v2 SET time_busy=?, time_idle=0, time_suspended=? "
                "WHERE id='s1'", (int(time.time() * 1000) - 3_600_000,
                                  int(time.time() * 1000) - 3_600_000))
    con.commit()
    con.close()

    result = migration.clear_stale_busy(confirm=True, stale_minutes=30)
    assert result.ok is True
    con = sqlite3.connect(scratch_db)
    row = con.execute(
        "SELECT time_busy, time_suspended FROM session_v2 WHERE id='s1'").fetchone()
    con.close()
    assert row == (None, None)


def test_rewrite_paths_in_place_keeps_unrelated_paths(migration, scratch_db):
    con = sqlite3.connect(scratch_db)
    con.execute("UPDATE session_v2 SET directory='C:/Users/Damianos/old' WHERE id='s1'")
    con.execute("UPDATE session_v2 SET directory='F:/damianos/mous' WHERE id='s2'")
    con.execute("UPDATE project SET worktree='C:/Users/Damianos/old' WHERE id='p2'")
    con.execute("UPDATE session_message SET data=? WHERE id='m1'",
                (json.dumps({"path": "C:\\Users\\Damianos\\old"}),))
    con.commit()
    con.close()

    result = migration.rewrite_paths(users=["Damianos"], payloads=True,
                                     target=TARGET, confirm=True)
    assert result.ok is True
    con = sqlite3.connect(scratch_db)
    assert con.execute(
        "SELECT directory FROM session_v2 WHERE id='s1'").fetchone()[0] \
        == "C:/Users/newuser/old"
    assert con.execute(
        "SELECT directory FROM session_v2 WHERE id='s2'").fetchone()[0] \
        == "F:/damianos/mous"
    assert con.execute(
        "SELECT worktree FROM project WHERE id='p2'").fetchone()[0] \
        == "C:/Users/newuser/old"
    data = con.execute("SELECT data FROM session_message WHERE id='m1'").fetchone()[0]
    con.close()
    assert json.loads(data)["path"] == "C:\\Users\\newuser\\old"


def test_repair_history_restores_source_and_keeps_live_messages(migration, source_db,
                                                               scratch_db):
    con = sqlite3.connect(scratch_db)
    con.execute("INSERT INTO session_part VALUES (?,?,?,?,?,?,?,?)",
                ("m1", "s1", 1, "text", None, 1, 1, "{}"))
    con.commit()
    con.close()

    result = migration.repair_history(str(source_db), ["s1"], rewrite_payloads=True,
                                      target=TARGET, confirm=True)
    assert result.ok is True, result.to_dict()

    con = sqlite3.connect(scratch_db)
    rows = con.execute(
        "SELECT id, seq, data FROM session_message WHERE session_id='s1' "
        "ORDER BY seq").fetchall()
    assert [row[0] for row in rows] == ["sm1", "sm2", "sm3", "m1"]
    assert [row[1] for row in rows] == [1, 2, 3, 4]
    assert "newuser" in rows[0][2]
    assert "Damianos" not in rows[0][2]
    assert con.execute(
        "SELECT seq FROM event_sequence WHERE aggregate_id='s1'").fetchone()[0] == 4
    assert con.execute(
        "SELECT COUNT(*) FROM session_part WHERE session_id='s1'").fetchone()[0] == 4
    assert con.execute("PRAGMA foreign_key_check").fetchall() == []
    con.close()
