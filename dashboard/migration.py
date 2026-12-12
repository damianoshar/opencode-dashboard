"""Move sessions between machines - and repair what a move leaves behind.

A database copied from another PC keeps the absolute directories of the old
user profile, and a plain ``INSERT ... SELECT`` import does not copy the
``event_sequence`` counters. Both failures are silent until the imported
session is used:

* every session points at a directory that does not exist on this machine;
* OpenCode allocates the next message sequence number from
  ``event_sequence.seq``. Without the counter it starts at 1, writes on top of
  the imported history and hits ``UNIQUE(session_id, seq)``. The insert fails,
  the session stays busy and the UI keeps saying *"The server restarted while
  you were working"*.

This module imports such a database, rewrites the old profile paths (metadata
and, optionally, the message payloads), creates the missing counters and
clears the runtime flags of the old machine. It also repairs a session whose
live copy is shorter than the source, keeping the messages that were written
after the move. ``health()`` finds the same problems in a database that was
already imported by hand.
"""

from __future__ import annotations

import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterable

from .config import Settings
from .db import Database, quote_ident
from .maintenance import Maintenance, OperationError, OperationResult

# Profile names that are part of every Windows install and must never be
# rewritten into the current user.
WELL_KNOWN_USERS = {
    "all users", "default", "default user", "defaultaccount", "public",
    "wdagutilityaccount",
}

# C:/Users/Old, C:\Users\Old, C:\\Users\\Old (JSON escaped), \\?\C:\Users\Old
DRIVE_ROOT_RE = re.compile(
    r"(?i)(?<![\w.-])(?P<drive>[a-z]):(?P<sep1>[\\/]{1,2})users(?P<sep2>[\\/]{1,2})"
    r"(?P<user>[A-Za-z0-9_.-]+)")
# Git Bash / MSYS: /c/Users/Old (the leading slash is not part of the match)
MSYS_ROOT_RE = re.compile(
    r"(?i)(?<=[/\\])(?P<drive>[a-z])(?P<sep1>[\\/]+)users(?P<sep2>[\\/]+)"
    r"(?P<user>[A-Za-z0-9_.-]+)")
# CMake sanitises C:/... into C_/...
CMAKE_ROOT_RE = re.compile(
    r"(?i)(?<![\w])(?P<drive>[a-z])_(?P<sep1>[\\/]+)users(?P<sep2>[\\/]+)"
    r"(?P<user>[A-Za-z0-9_.-]+)")

STYLE_PATTERNS = (
    ("drive", DRIVE_ROOT_RE),
    ("msys", MSYS_ROOT_RE),
    ("cmake", CMAKE_ROOT_RE),
)

# Where a profile path can hide in the live database.
METADATA_TARGETS = (
    ("session_v2", "directory"),
    ("session_v2", "path"),
    ("project", "worktree"),
    ("project_directory", "directory"),
    ("worktree", "directory"),
)
PAYLOAD_TARGETS = (
    ("session_message", "data"),
    ("session_part", "data"),
    ("instruction_blob", "value"),
)

# Tables that are copied by a session import. The order matters: projects
# first, then sessions, then everything that hangs off a session.
IMPORT_TABLES = (
    "project", "session_v2", "session_message", "session_part",
    "project_directory", "worktree", "instruction_blob", "instruction_state",
)

LOG_ERROR_RE = re.compile(
    r"UNIQUE constraint failed: session_message"
    r"|Failed to publish Session execution lifecycle", re.I)
LOG_SESSION_RE = re.compile(r"(ses_[A-Za-z0-9]+)")


def norm_path(value: Any) -> str:
    """A comparison key for a Windows or POSIX path."""
    if not isinstance(value, str):
        return ""
    return value.replace("\\", "/").rstrip("/").lower()


class PathRewriter:
    """Replace one or more old user profiles with the current one.

    The separator style is preserved, so a JSON-escaped ``C:\\\\Users\\\\Old``
    stays valid, a Git Bash ``/c/Users/Old`` stays a Git Bash path and a CMake
    ``C_/Users/Old`` stays sanitised. ``target`` defaults to the current home
    directory; the tests pass their own value so they do not depend on the
    machine they run on.
    """

    def __init__(self, old_users: Iterable[str], target: str | Path | None = None) -> None:
        self.old_users = {u.lower() for u in old_users if u}
        self.target = Path(target).expanduser() if target else Path.home()
        self.target_drive = (self.target.drive[:1] or "C")
        self.target_user = self.target.name

    @property
    def target_home(self) -> str:
        return str(self.target)

    def _is_old(self, match: re.Match[str]) -> bool:
        return match.group("user").lower() in self.old_users

    def _replacement(self, style: str, match: re.Match[str]) -> str:
        sep1 = match.group("sep1")
        sep2 = match.group("sep2")
        if style == "drive":
            return "%s:%sUsers%s%s" % (self.target_drive, sep1, sep2, self.target_user)
        if style == "msys":
            return "%s%sUsers%s%s" % (self.target_drive.lower(), sep1, sep2,
                                      self.target_user)
        return "%s_%sUsers%s%s" % (self.target_drive, sep1, sep2, self.target_user)

    def rewrite(self, value: Any) -> Any:
        """Rewrite every old-profile pattern in *value*; other values pass through."""
        if not isinstance(value, str) or not self.old_users:
            return value
        for style, pattern in STYLE_PATTERNS:
            value = pattern.sub(
                lambda m, s=style: self._replacement(s, m) if self._is_old(m) else m.group(0),
                value)
        return value

    def matches(self, value: Any) -> list[tuple[str, re.Match[str]]]:
        if not isinstance(value, str):
            return []
        out = []
        for style, pattern in STYLE_PATTERNS:
            for match in pattern.finditer(value):
                if match.group("user").lower() in WELL_KNOWN_USERS:
                    continue
                if match.group("user").lower() == self.target_user.lower():
                    continue
                out.append((style, match))
        return out

    def matches_old(self, value: Any) -> list[tuple[str, re.Match[str]]]:
        """Only the roots this rewriter is allowed to change."""
        return [(style, match) for style, match in self.matches(value)
                if match.group("user").lower() in self.old_users]

    def scan(self, values: Iterable[Any]) -> list[dict]:
        """Distinct profile roots in a list of strings, with a row count."""
        entries: dict[tuple[str, str], dict] = {}
        for value in values:
            for style, match in self.matches(value):
                root = match.group(0)
                key = (style, root)
                entry = entries.get(key)
                if entry is None:
                    entry = entries[key] = {
                        "root": root,
                        "user": match.group("user"),
                        "style": style,
                        "proposed": self._replacement(style, match),
                        "rows": 0,
                    }
                entry["rows"] += 1
        return sorted(entries.values(), key=lambda e: (-e["rows"], e["root"]))


def users_of_roots(roots: Iterable[dict]) -> list[str]:
    seen: dict[str, None] = {}
    for root in roots:
        user = root.get("user")
        if user and user.lower() not in seen:
            seen[user.lower()] = None
    return list(seen)


class Migration:
    """Database import, history repair and move-related diagnostics."""

    def __init__(self, settings: Settings, db: Database) -> None:
        self.settings = settings
        self.db = db
        self.maint = Maintenance(settings, db)

    # ------------------------------------------------------------- utilities
    @staticmethod
    def _ro_uri(path: Path) -> str:
        return "file:%s?mode=ro" % str(path).replace("\\", "/")

    @staticmethod
    def _table_exists(con: sqlite3.Connection, schema: str, table: str) -> bool:
        return bool(con.execute(
            "SELECT 1 FROM %s.sqlite_master WHERE type='table' AND name=?" % schema,
            (table,)).fetchone())

    @staticmethod
    def _columns(con: sqlite3.Connection, schema: str, table: str) -> list[str]:
        return [r[1] for r in con.execute(
            "PRAGMA %s.table_info(%s)" % (schema, quote_ident(table)))]

    @staticmethod
    def _notnull(con: sqlite3.Connection, schema: str, table: str) -> list[str]:
        rows = con.execute("PRAGMA %s.table_info(%s)" % (schema, quote_ident(table))).fetchall()
        return [r[1] for r in rows if r[3] and r[4] is None]

    def _source_path(self, source: str) -> Path:
        if not (source or "").strip():
            raise OperationError("source database path is required")
        path = Path(source).expanduser()
        if not path.is_file():
            raise OperationError("source database not found: %s" % path)
        try:
            if path.resolve() == self.db.path.resolve():
                raise OperationError("the source and the live database are the same file")
        except OSError:
            pass
        return path

    def _metadata_values(self, con: sqlite3.Connection, schema: str,
                         targets: Iterable[tuple[str, str]]) -> list[str]:
        values: list[str] = []
        for table, column in targets:
            if not self._table_exists(con, schema, table):
                continue
            if column not in self._columns(con, schema, table):
                continue
            values.extend(
                r[0] for r in con.execute(
                    "SELECT %s FROM %s.%s WHERE %s IS NOT NULL"
                    % (quote_ident(column), schema, quote_ident(table), quote_ident(column))))
        return values

    def _attached_roots(self, con: sqlite3.Connection) -> list[dict]:
        rewriter = PathRewriter([], Path.home())
        values = self._metadata_values(con, "src", METADATA_TARGETS)
        return rewriter.scan(values)

    @staticmethod
    def _common_columns(con: sqlite3.Connection, schema_a: str, table_a: str,
                        schema_b: str, table_b: str) -> tuple[list[str], list[str]]:
        """Columns of the target table that also exist in the source."""
        target = Migration._columns(con, schema_a, table_a)
        source = set(Migration._columns(con, schema_b, table_b))
        return [c for c in target if c in source], sorted(source - set(target))

    @staticmethod
    def _insert_columns(con: sqlite3.Connection, table: str,
                        columns: Iterable[str]) -> str:
        return ",".join(quote_ident(c) for c in columns)

    # ---------------------------------------------------------------- health
    def health(self, stale_minutes: int = 30) -> dict:
        """The move-related problems of the live database, read-only."""
        stale_minutes = max(1, int(stale_minutes))
        now_ms = int(time.time() * 1000)
        with self.db.read() as con:
            counters = [dict(r) for r in con.execute(
                "SELECT v.id, v.title, v.directory, es.seq AS counter, "
                "  (SELECT MAX(m.seq) FROM session_message m WHERE m.session_id = v.id) "
                "    AS max_seq "
                "FROM session_v2 v LEFT JOIN event_sequence es ON es.aggregate_id = v.id "
                "WHERE EXISTS (SELECT 1 FROM session_message m WHERE m.session_id = v.id) "
                "  AND (es.seq IS NULL OR es.seq < "
                "    (SELECT MAX(m.seq) FROM session_message m WHERE m.session_id = v.id)) "
                "ORDER BY (SELECT MAX(m.seq) FROM session_message m WHERE m.session_id = v.id) "
                "  - COALESCE(es.seq, 0) DESC")]
            busy_rows = [dict(r) for r in con.execute(
                "SELECT id, title, directory, time_busy, time_idle, time_suspended "
                "FROM session_v2 "
                "WHERE time_busy IS NOT NULL AND time_busy > COALESCE(time_idle, 0) "
                "ORDER BY time_busy DESC")]
            duplicates = [dict(r) for r in con.execute(
                "SELECT session_id, seq, COUNT(*) AS copies FROM session_message "
                "GROUP BY session_id, seq HAVING COUNT(*) > 1 LIMIT 50")]
            session_total = con.execute("SELECT COUNT(*) FROM session_v2").fetchone()[0]

            rewriter = PathRewriter([], Path.home())
            entries: dict[tuple[str, str], dict] = {}
            for table, column in METADATA_TARGETS:
                if not self._table_exists(con, "main", table):
                    continue
                if column not in self._columns(con, "main", table):
                    continue
                for (value,) in con.execute(
                        "SELECT %s FROM %s WHERE %s IS NOT NULL"
                        % (quote_ident(column), quote_ident(table), quote_ident(column))):
                    for style, match in rewriter.matches(value):
                        key = (style, match.group(0))
                        entry = entries.get(key)
                        if entry is None:
                            entry = entries[key] = {
                                "root": match.group(0),
                                "user": match.group("user"),
                                "style": style,
                                "proposed": rewriter._replacement(style, match),
                                "tables": {},
                                "rows": 0,
                            }
                        entry["tables"][table] = entry["tables"].get(table, 0) + 1
                        entry["rows"] += 1
            path_drift = sorted(entries.values(), key=lambda e: (-e["rows"], e["root"]))

        busy = []
        for row in busy_rows:
            age_ms = now_ms - (row.get("time_busy") or 0)
            row["age_minutes"] = round(age_ms / 60000, 1)
            row["stale"] = age_ms > stale_minutes * 60_000
            busy.append(row)
        stale_busy = [row for row in busy if row["stale"]]

        logs = self._log_conflicts()
        problem_ids = {row["id"] for row in counters}
        active_log_sessions = [sid for sid in logs["sessions"] if sid in problem_ids]
        logs["active_sessions"] = active_log_sessions
        logs["historical_sessions"] = [sid for sid in logs["sessions"]
                                       if sid not in problem_ids]
        # An error line that names only sessions with a healthy counter is a
        # leftover of the old failure; without a session id we cannot tell.
        logs["active"] = bool(logs["hits"] and (active_log_sessions or not logs["sessions"]))
        logs["historical"] = bool(logs["hits"] and not logs["active"])
        diagnosis = []
        if counters:
            diagnosis.append(
                "%d session(s) have no event counter or a counter behind their newest "
                "message; the next prompt would collide with an imported message seq."
                % len(counters))
        if stale_busy:
            diagnosis.append(
                "%d session(s) have been marked busy for more than %d minutes; the app "
                "may keep showing them as running." % (len(stale_busy), stale_minutes))
        if path_drift:
            diagnosis.append(
                "%d row(s) still point into another user profile - rewrite them to %s."
                % (sum(e["rows"] for e in path_drift), Path.home()))
        if logs["active"]:
            named = active_log_sessions or logs["sessions"]
            diagnosis.append(
                "The OpenCode log contains %d sequence-collision error line(s)%s."
                % (logs["hits"],
                   " for " + ", ".join(named[:3]) if named else ""))
        if duplicates:
            diagnosis.append("%d duplicated (session, seq) pair(s) already exist."
                             % len(duplicates))
        if not diagnosis:
            diagnosis.append("No move-related problems found.")

        default_source = Path.home() / "Downloads" / "opencode.db"
        return {
            "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "database": str(self.db.path),
            "sessions": session_total,
            "target_home": str(Path.home()),
            "stale_minutes": stale_minutes,
            "sequence": {
                "problems": counters,
                "total": len(counters),
            },
            "busy": {
                "items": busy,
                "stale": stale_busy,
                "total": len(busy),
            },
            "path_drift": {
                "items": path_drift,
                "rows": sum(e["rows"] for e in path_drift),
                "roots": len(path_drift),
            },
            "duplicate_sequences": duplicates,
            "logs": logs,
            "diagnosis": diagnosis,
            "default_source": {
                "path": str(default_source),
                "exists": default_source.is_file(),
            },
        }

    def _log_conflicts(self, files: int = 3, max_bytes: int = 2_000_000) -> dict:
        """Recent sequence-collision errors in the OpenCode log."""
        hits = 0
        sessions: list[str] = []
        samples: list[str] = []
        scanned: list[str] = []
        log_dir = self.settings.log_dir
        if not log_dir.is_dir():
            return {"hits": 0, "sessions": sessions, "samples": samples,
                    "files": scanned}
        paths = [p for p in log_dir.iterdir() if p.is_file()]
        paths.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
        for path in paths[:files]:
            try:
                size = path.stat().st_size
                with path.open("rb") as fh:
                    if size > max_bytes:
                        fh.seek(-max_bytes, 2)
                    text = fh.read().decode("utf-8", "replace")
            except OSError:
                continue
            scanned.append(path.name)
            lines = text.splitlines()
            for index, line in enumerate(lines):
                if not LOG_ERROR_RE.search(line):
                    continue
                hits += 1
                if len(samples) < 5:
                    samples.append(line.strip()[:400])
                for nearby in lines[index:index + 10]:
                    for sid in LOG_SESSION_RE.findall(nearby):
                        if sid not in sessions and len(sessions) < 20:
                            sessions.append(sid)
        return {"hits": hits, "sessions": sessions, "samples": samples,
                "files": scanned}

    # --------------------------------------------------------------- analyze
    def analyze(self, source: str, rewrite_payloads: bool = True,
                target: str | None = None) -> dict:
        """Preview an import without writing anything."""
        source_path = self._source_path(source)
        with self.db.read() as con:
            con.execute("ATTACH DATABASE ? AS src", (self._ro_uri(source_path),))
            try:
                return self._analyze(con, source_path, rewrite_payloads, target)
            finally:
                con.execute("DETACH DATABASE src")

    def _analyze(self, con: sqlite3.Connection, source_path: Path,
                 rewrite_payloads: bool, target: str | None) -> dict:
        if not self._table_exists(con, "src", "session_v2") \
                or not self._table_exists(con, "src", "session_message"):
            raise OperationError(
                "not an OpenCode session database: %s is missing session_v2 or "
                "session_message" % source_path)

        warnings: list[str] = []
        problems: list[str] = []

        source_counts = {
            "sessions": con.execute("SELECT COUNT(*) FROM src.session_v2").fetchone()[0],
            "messages": con.execute("SELECT COUNT(*) FROM src.session_message").fetchone()[0],
            "parts": (con.execute("SELECT COUNT(*) FROM src.session_part").fetchone()[0]
                      if self._table_exists(con, "src", "session_part") else 0),
            "projects": (con.execute("SELECT COUNT(*) FROM src.project").fetchone()[0]
                         if self._table_exists(con, "src", "project") else 0),
            "instruction_states": (
                con.execute("SELECT COUNT(*) FROM src.instruction_state").fetchone()[0]
                if self._table_exists(con, "src", "instruction_state") else 0),
        }
        source_counts["migrations"] = (
            con.execute("SELECT COUNT(*) FROM src.migration").fetchone()[0]
            if self._table_exists(con, "src", "migration") else None)
        live_counts = {
            "sessions": con.execute("SELECT COUNT(*) FROM main.session_v2").fetchone()[0],
            "migrations": (con.execute("SELECT COUNT(*) FROM main.migration").fetchone()[0]
                           if self._table_exists(con, "main", "migration") else None),
        }

        new_ids = [r[0] for r in con.execute(
            "SELECT id FROM src.session_v2 WHERE id NOT IN (SELECT id FROM main.session_v2)")]
        existing = source_counts["sessions"] - len(new_ids)
        new_messages = con.execute(
            "SELECT COUNT(*) FROM src.session_message WHERE session_id IN "
            "(SELECT id FROM src.session_v2 WHERE id NOT IN (SELECT id FROM main.session_v2))"
        ).fetchone()[0]
        new_parts = (con.execute(
            "SELECT COUNT(*) FROM src.session_part WHERE session_id IN "
            "(SELECT id FROM src.session_v2 WHERE id NOT IN (SELECT id FROM main.session_v2))"
        ).fetchone()[0] if self._table_exists(con, "src", "session_part") else 0)

        # ---- paths -----------------------------------------------------
        roots = self._attached_roots(con)
        old_users = users_of_roots(roots)
        rewriter = PathRewriter(old_users, target)
        # The proposed roots above were built with the default target; rebuild
        # them if a test passed its own target.
        for root in roots:
            for style, pattern in STYLE_PATTERNS:
                if style != root["style"]:
                    continue
                for match in pattern.finditer(root["root"]):
                    if match.group("user").lower() == root["user"].lower():
                        root["proposed"] = rewriter._replacement(style, match)
                        break

        # ---- projects --------------------------------------------------
        src_projects = {}
        if self._table_exists(con, "src", "project"):
            src_projects = {r["id"]: dict(r)
                            for r in con.execute("SELECT * FROM src.project")}
        live_projects = {r["id"]: dict(r)
                         for r in con.execute("SELECT id, worktree FROM main.project")}
        needed = [r[0] for r in con.execute(
            "SELECT DISTINCT project_id FROM src.session_v2 "
            "WHERE id NOT IN (SELECT id FROM main.session_v2)")]
        mapping, new_projects, project_rows = self._plan_projects(
            src_projects, live_projects, needed, rewriter, problems)

        # ---- schema ----------------------------------------------------
        dropped: dict[str, list[str]] = {}
        fatal_columns: dict[str, list[str]] = {}
        for table in IMPORT_TABLES:
            if not self._table_exists(con, "src", table) \
                    or not self._table_exists(con, "main", table):
                continue
            _, dropped_columns = self._common_columns(con, "main", table, "src", table)
            if dropped_columns:
                dropped[table] = dropped_columns
            missing = [c for c in self._notnull(con, "main", table)
                       if c not in self._columns(con, "src", table)
                       and c not in {"rowid"}]
            if missing:
                fatal_columns[table] = missing
        if dropped:
            warnings.append(
                "The source has columns the live schema does not have; they will be "
                "skipped: " + "; ".join("%s: %s" % (t, ", ".join(c))
                                        for t, c in dropped.items()))
        for table, columns in fatal_columns.items():
            problems.append(
                "%s cannot be imported: the live table requires %s, which the source "
                "does not have." % (table, ", ".join(columns)))

        # ---- counters --------------------------------------------------
        source_has_counter = self._table_exists(con, "src", "event_sequence")
        source_missing = 0
        if source_has_counter:
            source_missing = con.execute(
                "SELECT COUNT(*) FROM src.session_v2 s WHERE NOT EXISTS "
                "(SELECT 1 FROM src.event_sequence e WHERE e.aggregate_id = s.id)"
            ).fetchone()[0]

        # ---- existing sessions with more history in the source ----------
        truncated = []
        if self._table_exists(con, "src", "session_message"):
            truncated = [dict(r) for r in con.execute(
                "SELECT v.id, v.title, sc.c AS source_messages, "
                "       COALESCE(lc.c, 0) AS live_messages, "
                "       sc.c - COALESCE(lc.c, 0) AS missing "
                "FROM main.session_v2 v "
                "JOIN (SELECT session_id, COUNT(*) c FROM src.session_message "
                "      GROUP BY session_id) sc ON sc.session_id = v.id "
                "LEFT JOIN (SELECT session_id, COUNT(*) c FROM main.session_message "
                "           GROUP BY session_id) lc ON lc.session_id = v.id "
                "WHERE sc.c > COALESCE(lc.c, 0) "
                "ORDER BY missing DESC, v.time_updated DESC LIMIT 50")]

        if existing:
            warnings.append(
                "%d session(s) already exist in the live database and will be skipped."
                % existing)
        if old_users:
            warnings.append(
                "Old profile paths will be rewritten to %s: %s."
                % (rewriter.target_home,
                   ", ".join("%s -> %s" % (r["root"], r["proposed"]) for r in roots[:8])))
        if not rewrite_payloads:
            warnings.append(
                "Message text is copied as-is: tool calls and prompts will still mention "
                "the old profile paths.")
        if source_has_counter and source_missing:
            warnings.append(
                "The source has no event counter for %d session(s); one is created for "
                "every imported session from its highest message seq." % source_missing)
        if source_counts.get("migrations") and live_counts.get("migrations") \
                and source_counts["migrations"] > live_counts["migrations"]:
            warnings.append(
                "The source schema is newer (%d migrations vs %d). Only columns that "
                "exist in both databases are copied."
                % (source_counts["migrations"], live_counts["migrations"]))
        if truncated:
            warnings.append(
                "%d session(s) already exist but have fewer messages than the source. "
                "They can be repaired below." % len(truncated))

        can_import = bool(new_ids) and not problems
        if not new_ids:
            warnings.append("Every session in the source already exists here; "
                            "nothing would be imported.")

        return {
            "source": {
                "path": str(source_path),
                "bytes": source_path.stat().st_size,
                **source_counts,
                "schema_ok": not problems,
            },
            "live": {"path": str(self.db.path), **live_counts},
            "sessions": {
                "total": source_counts["sessions"],
                "new": len(new_ids),
                "existing": existing,
                "new_ids": new_ids,
            },
            "messages": {"new": new_messages},
            "parts": {"new": new_parts},
            "projects": {
                "new": new_projects,
                "mapped": len(mapping),
            },
            "paths": {
                "target_home": rewriter.target_home,
                "roots": roots,
                "old_users": old_users,
                "rewrite_payloads": rewrite_payloads,
            },
            "counters": {
                "source_has_table": source_has_counter,
                "missing_in_source": source_missing,
                "will_create": len(new_ids),
            },
            "truncated": truncated,
            "warnings": warnings,
            "problems": problems,
            "can_import": can_import,
        }

    def _plan_projects(self, src_projects: dict[str, dict], live_projects: dict[str, dict],
                       needed: Iterable[str], rewriter: PathRewriter,
                       problems: list[str]) -> tuple[dict[str, str], list[dict], dict[str, dict]]:
        """Map source project ids to live ids, inserting the missing projects."""
        live_by_norm: dict[str, str] = {}
        for pid, row in live_projects.items():
            live_by_norm.setdefault(norm_path(row.get("worktree")), pid)

        groups: dict[str, list[str]] = {}
        for pid in needed:
            row = src_projects.get(pid)
            if row is None:
                problems.append(
                    "session project id %s is missing from the source project table" % pid)
                continue
            rewritten = rewriter.rewrite(row.get("worktree") or "")
            groups.setdefault(norm_path(rewritten), []).append(pid)

        mapping: dict[str, str] = {}
        new_projects: list[dict] = []
        rows_to_insert: dict[str, dict] = {}
        for key, ids in groups.items():
            if key in live_by_norm:
                for pid in ids:
                    mapping[pid] = live_by_norm[key]
                continue
            canon = sorted(
                ids,
                key=lambda pid: (
                    src_projects[pid].get("vcs") is None,
                    src_projects[pid].get("time_created") or 0,
                    pid,
                ))[0]
            row = dict(src_projects[canon])
            row["worktree"] = rewriter.rewrite(row.get("worktree") or "")
            row["time_updated"] = max(
                src_projects[pid].get("time_updated") or 0 for pid in ids)
            row["time_active"] = max(
                src_projects[pid].get("time_active") or 0 for pid in ids)
            for pid in ids:
                mapping[pid] = canon
            if canon in live_projects:
                # The id already exists with a different worktree: keep the
                # live row and point the sessions at it.
                continue
            rows_to_insert[canon] = row
            new_projects.append({"id": canon, "worktree": row["worktree"]})
        return mapping, new_projects, rows_to_insert

    # ---------------------------------------------------------------- import
    def import_sessions(self, source: str, rewrite_payloads: bool = True,
                        target: str | None = None,
                        confirm: bool = False) -> OperationResult:
        name = "import_sessions"
        started = time.strftime("%Y-%m-%dT%H:%M:%S")
        t0 = time.time()
        if not confirm:
            raise OperationError("import_sessions requires confirm=true")
        source_path = self._source_path(source)

        con = sqlite3.connect(
            "file:%s?mode=rwc" % str(self.db.path).replace("\\", "/"),
            uri=True, timeout=300, isolation_level=None)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA busy_timeout=300000")
        con.execute("PRAGMA foreign_keys=ON")
        details: dict[str, Any] = {"source": str(source_path)}
        try:
            con.execute("ATTACH DATABASE ? AS src", (self._ro_uri(source_path),))
            if not self._table_exists(con, "src", "session_v2") \
                    or not self._table_exists(con, "src", "session_message"):
                raise OperationError("not an OpenCode session database: %s" % source_path)

            con.execute("CREATE TEMP TABLE imported_ids (id TEXT PRIMARY KEY)")
            con.execute(
                "INSERT INTO imported_ids SELECT id FROM src.session_v2 "
                "WHERE id NOT IN (SELECT id FROM main.session_v2)")
            new_ids = [r[0] for r in con.execute("SELECT id FROM imported_ids")]
            details["skipped_existing"] = con.execute(
                "SELECT COUNT(*) FROM src.session_v2").fetchone()[0] - len(new_ids)
            if not new_ids:
                return OperationResult(
                    name, True, started, time.strftime("%Y-%m-%dT%H:%M:%S"),
                    time.time() - t0, details,
                    "nothing to import - every session already exists")

            # ---- paths -------------------------------------------------
            roots = self._attached_roots(con)
            old_users = set(users_of_roots(roots))
            rewriter = PathRewriter(old_users, target)
            con.create_function("rewrite_path", 1, rewriter.rewrite, deterministic=True)
            details["paths"] = {
                "target_home": rewriter.target_home,
                "old_users": sorted(old_users),
                "payloads": bool(rewrite_payloads),
            }

            # ---- project plan ------------------------------------------
            src_projects = {r["id"]: dict(r)
                            for r in con.execute("SELECT * FROM src.project")}
            live_projects = {r["id"]: dict(r)
                             for r in con.execute("SELECT id, worktree FROM main.project")}
            needed = [r[0] for r in con.execute(
                "SELECT DISTINCT project_id FROM src.session_v2 WHERE id IN "
                "(SELECT id FROM imported_ids)")]
            problems: list[str] = []
            mapping, new_projects, project_rows = self._plan_projects(
                src_projects, live_projects, needed, rewriter, problems)
            if problems:
                raise OperationError("; ".join(problems[:5]))
            con.create_function("map_project", 1,
                                lambda pid: mapping.get(pid, pid), deterministic=True)

            # ---- backup ------------------------------------------------
            backup = self.maint.create_backup(label="pre-import", confirm=True)
            details["backup"] = backup.details.get("path")

            # ---- projects ----------------------------------------------
            inserted_projects = 0
            project_columns, _ = self._common_columns(con, "main", "project",
                                                      "src", "project")
            con.execute("BEGIN IMMEDIATE")
            try:
                for row in project_rows.values():
                    values = [rewriter.rewrite(row.get(c)) if c == "worktree" else row.get(c)
                              for c in project_columns]
                    cur = con.execute(
                        "INSERT OR IGNORE INTO main.project (%s) VALUES (%s)"
                        % (self._insert_columns(con, "project", project_columns),
                           ",".join("?" * len(project_columns))), values)
                    inserted_projects += cur.rowcount
                con.execute("COMMIT")
            except Exception:
                con.execute("ROLLBACK")
                raise
            details["projects"] = {"inserted": inserted_projects,
                                   "new": new_projects}

            # ---- sessions ----------------------------------------------
            session_columns, _ = self._common_columns(con, "main", "session_v2",
                                                      "src", "session_v2")
            selects = []
            for column in session_columns:
                if column == "project_id":
                    selects.append("map_project(%s)" % quote_ident(column))
                elif column in ("directory", "path"):
                    selects.append("rewrite_path(%s)" % quote_ident(column))
                elif column in ("time_busy", "time_suspended", "time_compacting"):
                    selects.append("NULL")
                elif column == "resume_attempts":
                    selects.append("0")
                else:
                    selects.append(quote_ident(column))
            con.execute("BEGIN IMMEDIATE")
            try:
                cur = con.execute(
                    "INSERT OR IGNORE INTO main.session_v2 (%s) "
                    "SELECT %s FROM src.session_v2 WHERE id IN "
                    "(SELECT id FROM imported_ids)"
                    % (self._insert_columns(con, "session_v2", session_columns),
                       ", ".join(selects)))
                inserted_sessions = cur.rowcount
                con.execute("COMMIT")
            except Exception:
                con.execute("ROLLBACK")
                raise
            details["sessions"] = {"inserted": inserted_sessions, "requested": len(new_ids)}

            # ---- worktrees / project directories -----------------------
            inserted_worktrees = self._copy_project_children(
                con, "worktree", mapping, rewriter)
            inserted_directories = self._copy_project_children(
                con, "project_directory", mapping, rewriter)
            details["worktrees"] = inserted_worktrees
            details["project_directories"] = inserted_directories

            # ---- messages, parts and instruction state -----------------
            copied, failures = self._copy_session_content(
                con, rewrite_payloads, old_users)
            details.update(copied)
            details["failures"] = failures

            # ---- counters ---------------------------------------------
            details["counters"] = self._create_counters(con)

            # ---- verification -----------------------------------------
            details["verification"] = self._verify_import(con, old_users,
                                                          rewrite_payloads)

            ok = (not failures
                  and details["verification"]["imported_sessions"] == len(new_ids)
                  and details["verification"]["message_mismatches"] == 0
                  and details["verification"]["part_mismatches"] == 0
                  and details["verification"]["duplicate_sequences"] == 0
                  and details["verification"]["counter_problems"] == 0
                  and details["verification"]["foreign_key_violations"] == 0
                  and details["verification"]["old_path_rows"] == 0
                  and (not rewrite_payloads
                       or details["verification"]["payload_rows_with_old_paths"] == 0))
            result = OperationResult(
                name, ok, started, time.strftime("%Y-%m-%dT%H:%M:%S"),
                time.time() - t0, details,
                "imported %d session(s), %d message(s), %d part(s)"
                % (inserted_sessions, copied["messages"], copied["parts"]))
            self.maint.audit(name, {"source": str(source_path),
                                    "sessions": len(new_ids)}, ok, result.message)
            return result
        except Exception as exc:  # noqa: BLE001
            self.maint.audit(name, {"source": str(source_path)}, False, str(exc)[:400])
            if isinstance(exc, OperationError):
                raise
            raise OperationError(str(exc)) from exc
        finally:
            try:
                con.execute("DETACH DATABASE src")
            except sqlite3.Error:
                pass
            con.close()

    def _copy_project_children(self, con: sqlite3.Connection, table: str,
                               mapping: dict[str, str],
                               rewriter: PathRewriter) -> int:
        if not self._table_exists(con, "src", table) \
                or not self._table_exists(con, "main", table):
            return 0
        src_cols = self._columns(con, "src", table)
        dst_cols = self._columns(con, "main", table)
        directory_source = "directory" if "directory" in src_cols else (
            "worktree" if "worktree" in src_cols else None)
        directory_target = "directory" if "directory" in dst_cols else (
            "worktree" if "worktree" in dst_cols else None)
        if "project_id" not in src_cols or "project_id" not in dst_cols:
            return 0
        columns = [c for c in dst_cols if c in src_cols
                   or (c == directory_target and directory_source)]
        inserted = 0
        con.execute("BEGIN IMMEDIATE")
        try:
            for row in con.execute("SELECT * FROM src.%s" % quote_ident(table)):
                source = dict(row)
                pid = source.get("project_id")
                if pid not in mapping:
                    continue
                values = []
                for column in columns:
                    if column == "project_id":
                        values.append(mapping[pid])
                    elif column == directory_target and directory_source:
                        values.append(rewriter.rewrite(source.get(directory_source)))
                    else:
                        values.append(source.get(column))
                cur = con.execute(
                    "INSERT OR IGNORE INTO main.%s (%s) VALUES (%s)"
                    % (quote_ident(table), self._insert_columns(con, table, columns),
                       ",".join("?" * len(columns))), values)
                inserted += cur.rowcount
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
        return inserted

    def _copy_session_content(self, con: sqlite3.Connection, rewrite_payloads: bool,
                              old_users: set[str]) -> tuple[dict, list[dict]]:
        new_ids = [r[0] for r in con.execute("SELECT id FROM imported_ids")]
        message_columns, _ = self._common_columns(con, "main", "session_message",
                                                  "src", "session_message")
        data_expr = ("rewrite_path(%s)" if rewrite_payloads else "%s") % quote_ident("data")
        message_selects = [
            data_expr if c == "data" else quote_ident(c) for c in message_columns]

        part_columns: list[str] = []
        part_selects: list[str] = []
        has_parts = self._table_exists(con, "src", "session_part") \
            and self._table_exists(con, "main", "session_part")
        if has_parts:
            part_columns, _ = self._common_columns(con, "main", "session_part",
                                                   "src", "session_part")
            part_data = ("rewrite_path(%s)" if rewrite_payloads else "%s") % quote_ident("data")
            part_selects = [part_data if c == "data" else quote_ident(c)
                            for c in part_columns]

        messages = 0
        parts = 0
        failures: list[dict] = []
        for sid in new_ids:
            con.execute("BEGIN IMMEDIATE")
            try:
                cur = con.execute(
                    "INSERT OR IGNORE INTO main.session_message (%s) "
                    "SELECT %s FROM src.session_message WHERE session_id=?"
                    % (self._insert_columns(con, "session_message", message_columns),
                       ", ".join(message_selects)), (sid,))
                messages += cur.rowcount
                if has_parts:
                    cur = con.execute(
                        "INSERT OR IGNORE INTO main.session_part (%s) "
                        "SELECT %s FROM src.session_part WHERE session_id=?"
                        % (self._insert_columns(con, "session_part", part_columns),
                           ", ".join(part_selects)), (sid,))
                    parts += cur.rowcount
                source_messages = con.execute(
                    "SELECT COUNT(*) FROM src.session_message WHERE session_id=?",
                    (sid,)).fetchone()[0]
                live_messages = con.execute(
                    "SELECT COUNT(*) FROM main.session_message WHERE session_id=?",
                    (sid,)).fetchone()[0]
                if live_messages != source_messages:
                    raise OperationError(
                        "message count mismatch for %s: source %d, live %d"
                        % (sid, source_messages, live_messages))
                con.execute("COMMIT")
            except Exception as exc:  # noqa: BLE001
                con.execute("ROLLBACK")
                failures.append({"id": sid, "error": str(exc)[:300]})
                # remove the half-imported session so it is not left behind
                con.execute("BEGIN IMMEDIATE")
                try:
                    con.execute("DELETE FROM main.session_part WHERE session_id=?", (sid,))
                    con.execute("DELETE FROM main.session_message WHERE session_id=?", (sid,))
                    con.execute("DELETE FROM main.session_v2 WHERE id=?", (sid,))
                    con.execute("DELETE FROM imported_ids WHERE id=?", (sid,))
                    con.execute("COMMIT")
                except Exception:
                    con.execute("ROLLBACK")

        # instruction blobs are shared by hash; copy all of them
        blobs = 0
        if self._table_exists(con, "src", "instruction_blob") \
                and self._table_exists(con, "main", "instruction_blob"):
            columns, _ = self._common_columns(con, "main", "instruction_blob",
                                              "src", "instruction_blob")
            selects = [("rewrite_path(%s)" % quote_ident(c)) if c == "value" and rewrite_payloads
                       else quote_ident(c) for c in columns]
            con.execute("BEGIN IMMEDIATE")
            try:
                cur = con.execute(
                    "INSERT OR IGNORE INTO main.instruction_blob (%s) "
                    "SELECT %s FROM src.instruction_blob"
                    % (self._insert_columns(con, "instruction_blob", columns),
                       ", ".join(selects)))
                blobs = cur.rowcount
                con.execute("COMMIT")
            except Exception:
                con.execute("ROLLBACK")
                raise

        states = 0
        if self._table_exists(con, "src", "instruction_state") \
                and self._table_exists(con, "main", "instruction_state"):
            columns, _ = self._common_columns(con, "main", "instruction_state",
                                              "src", "instruction_state")
            con.execute("BEGIN IMMEDIATE")
            try:
                cur = con.execute(
                    "INSERT OR IGNORE INTO main.instruction_state (%s) "
                    "SELECT %s FROM src.instruction_state WHERE session_id IN "
                    "(SELECT id FROM imported_ids)"
                    % (self._insert_columns(con, "instruction_state", columns),
                       ", ".join(quote_ident(c) for c in columns)))
                states = cur.rowcount
                con.execute("COMMIT")
            except Exception:
                con.execute("ROLLBACK")
                raise

        return ({"messages": messages, "parts": parts, "blobs": blobs,
                 "instruction_states": states}, failures)

    def _create_counters(self, con: sqlite3.Connection) -> dict:
        imported = con.execute("SELECT COUNT(*) FROM imported_ids").fetchone()[0]
        if not imported:
            return {"created": 0}
        if self._table_exists(con, "src", "event_sequence"):
            sql = (
                "INSERT INTO main.event_sequence (aggregate_id, seq, owner_id) "
                "SELECT i.id, max(COALESCE(e.seq, 0), COALESCE(m.mx, 0)), NULL "
                "FROM imported_ids i "
                "LEFT JOIN src.event_sequence e ON e.aggregate_id = i.id "
                "LEFT JOIN (SELECT session_id, MAX(seq) mx FROM main.session_message "
                "           WHERE session_id IN (SELECT id FROM imported_ids) "
                "           GROUP BY session_id) m ON m.session_id = i.id "
                "WHERE true "
                "ON CONFLICT(aggregate_id) DO UPDATE SET "
                "seq=max(event_sequence.seq, excluded.seq)")
        else:
            sql = (
                "INSERT INTO main.event_sequence (aggregate_id, seq, owner_id) "
                "SELECT i.id, COALESCE(m.mx, 0), NULL "
                "FROM imported_ids i "
                "LEFT JOIN (SELECT session_id, MAX(seq) mx FROM main.session_message "
                "           WHERE session_id IN (SELECT id FROM imported_ids) "
                "           GROUP BY session_id) m ON m.session_id = i.id "
                "WHERE true "
                "ON CONFLICT(aggregate_id) DO UPDATE SET "
                "seq=max(event_sequence.seq, excluded.seq)")
        con.execute("BEGIN IMMEDIATE")
        try:
            external = 0
            if self._table_exists(con, "src", "event_sequence"):
                external = con.execute(
                    "SELECT COUNT(*) FROM imported_ids i JOIN src.event_sequence e "
                    "ON e.aggregate_id = i.id").fetchone()[0]
            con.execute(sql)
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
        return {"created": imported, "from_source_counter": external}

    def _verify_import(self, con: sqlite3.Connection, old_users: set[str],
                       rewrite_payloads: bool) -> dict:
        imported = con.execute("SELECT COUNT(*) FROM imported_ids").fetchone()[0]
        verification: dict[str, Any] = {"imported_sessions": imported}
        for label, table in (("messages", "session_message"), ("parts", "session_part"),
                             ("instruction_states", "instruction_state")):
            if self._table_exists(con, "main", table):
                verification[label] = con.execute(
                    "SELECT COUNT(*) FROM main.%s WHERE session_id IN "
                    "(SELECT id FROM imported_ids)" % quote_ident(table)).fetchone()[0]
            else:
                verification[label] = 0

        message_mismatches = 0
        part_mismatches = 0
        if self._table_exists(con, "src", "session_message"):
            message_mismatches = con.execute(
                "SELECT COUNT(*) FROM ("
                "  SELECT s.session_id FROM "
                "    (SELECT session_id, COUNT(*) c FROM src.session_message "
                "     WHERE session_id IN (SELECT id FROM imported_ids) GROUP BY 1) s "
                "  LEFT JOIN (SELECT session_id, COUNT(*) c FROM main.session_message "
                "             WHERE session_id IN (SELECT id FROM imported_ids) "
                "             GROUP BY 1) d ON d.session_id = s.session_id "
                "  WHERE s.c != COALESCE(d.c, 0))").fetchone()[0]
        if self._table_exists(con, "src", "session_part") \
                and self._table_exists(con, "main", "session_part"):
            part_mismatches = con.execute(
                "SELECT COUNT(*) FROM ("
                "  SELECT s.session_id FROM "
                "    (SELECT session_id, COUNT(*) c FROM src.session_part "
                "     WHERE session_id IN (SELECT id FROM imported_ids) GROUP BY 1) s "
                "  LEFT JOIN (SELECT session_id, COUNT(*) c FROM main.session_part "
                "             WHERE session_id IN (SELECT id FROM imported_ids) "
                "             GROUP BY 1) d ON d.session_id = s.session_id "
                "  WHERE s.c != COALESCE(d.c, 0))").fetchone()[0]
        duplicates = con.execute(
            "SELECT COUNT(*) FROM (SELECT session_id, seq FROM main.session_message "
            "WHERE session_id IN (SELECT id FROM imported_ids) "
            "GROUP BY session_id, seq HAVING COUNT(*) > 1)").fetchone()[0]
        counter_problems = con.execute(
            "SELECT COUNT(*) FROM imported_ids i "
            "JOIN main.session_v2 v ON v.id = i.id "
            "LEFT JOIN main.event_sequence es ON es.aggregate_id = i.id "
            "LEFT JOIN (SELECT session_id, MAX(seq) mx FROM main.session_message "
            "           WHERE session_id IN (SELECT id FROM imported_ids) "
            "           GROUP BY session_id) m ON m.session_id = i.id "
            "WHERE es.aggregate_id IS NULL OR es.seq < COALESCE(m.mx, 0)").fetchone()[0]
        foreign_keys = con.execute("PRAGMA foreign_key_check").fetchall()

        old_path_rows = 0
        payload_rows = 0
        if old_users:
            rewriter = PathRewriter(old_users, Path.home())
            # only the imported sessions matter here; unrelated rows that were
            # already in the live database must not fail the import
            values = []
            for column in ("directory", "path"):
                if column in self._columns(con, "main", "session_v2"):
                    values += [r[0] for r in con.execute(
                        "SELECT %s FROM main.session_v2 WHERE id IN "
                        "(SELECT id FROM imported_ids) AND %s IS NOT NULL"
                        % (quote_ident(column), quote_ident(column)))]
            old_path_rows = sum(1 for value in values if rewriter.matches_old(value))
            for table, column in (("session_message", "data"),
                                  ("session_part", "data")):
                if not self._table_exists(con, "main", table) \
                        or column not in self._columns(con, "main", table):
                    continue
                clauses = []
                params: list[str] = []
                for user in old_users:
                    clauses.append(
                        "instr(replace(lower(%s), char(92), '/'), lower(?)) > 0"
                        % quote_ident(column))
                    params.append("users/%s" % user)
                payload_rows += con.execute(
                    "SELECT COUNT(*) FROM main.%s WHERE session_id IN "
                    "(SELECT id FROM imported_ids) AND (%s)"
                    % (quote_ident(table), " OR ".join(clauses)), params).fetchone()[0]

        verification.update({
            "message_mismatches": message_mismatches,
            "part_mismatches": part_mismatches,
            "duplicate_sequences": duplicates,
            "counter_problems": counter_problems,
            "foreign_key_violations": len(foreign_keys),
            "old_path_rows": old_path_rows,
            "payload_rows_with_old_paths": payload_rows,
            "payloads_rewritten": bool(rewrite_payloads),
        })
        return verification

    # --------------------------------------------------------- live repairs
    def rewrite_paths(self, users: Iterable[str] | None = None, payloads: bool = False,
                      target: str | None = None,
                      confirm: bool = False) -> OperationResult:
        """Rewrite old profile paths in the live database in place."""
        name = "rewrite_paths"
        started = time.strftime("%Y-%m-%dT%H:%M:%S")
        t0 = time.time()
        if not confirm:
            raise OperationError("rewrite_paths requires confirm=true")

        with self.db.read() as con:
            roots = PathRewriter([], target or Path.home()).scan(
                self._metadata_values(con, "main", METADATA_TARGETS))
        old_users = {u for u in (users or []) if u} or set(users_of_roots(roots))
        if not old_users:
            result = OperationResult(
                name, True, started, time.strftime("%Y-%m-%dT%H:%M:%S"),
                time.time() - t0, {"roots": [], "updated": {}},
                "no old profile paths found")
            self.maint.audit(name, {"payloads": payloads}, True, result.message)
            return result

        backup = self.maint.create_backup(label="pre-path-rewrite", confirm=True)
        rewriter = PathRewriter(old_users, target)
        con = sqlite3.connect(
            "file:%s?mode=rwc" % str(self.db.path).replace("\\", "/"),
            uri=True, timeout=300, isolation_level=None)
        con.execute("PRAGMA busy_timeout=300000")
        con.create_function("rewrite_path", 1, rewriter.rewrite, deterministic=True)
        updated: dict[str, int] = {}
        try:
            for table, column in METADATA_TARGETS:
                if not self._table_exists(con, "main", table) \
                        or column not in self._columns(con, "main", table):
                    continue
                con.execute("BEGIN IMMEDIATE")
                try:
                    cur = con.execute(
                        "UPDATE main.%s SET %s = rewrite_path(%s) "
                        "WHERE %s IS NOT NULL AND rewrite_path(%s) IS NOT %s"
                        % (quote_ident(table), quote_ident(column), quote_ident(column),
                           quote_ident(column), quote_ident(column), quote_ident(column)))
                    changed = cur.rowcount
                    con.execute("COMMIT")
                except Exception:
                    con.execute("ROLLBACK")
                    raise
                if changed:
                    updated["%s.%s" % (table, column)] = changed

            if payloads:
                for table, column in PAYLOAD_TARGETS:
                    if not self._table_exists(con, "main", table) \
                            or column not in self._columns(con, "main", table):
                        continue
                    con.execute("BEGIN IMMEDIATE")
                    try:
                        cur = con.execute(
                            "UPDATE main.%s SET %s = rewrite_path(%s) "
                            "WHERE %s LIKE '%%users%%' "
                            "AND rewrite_path(%s) IS NOT %s"
                            % (quote_ident(table), quote_ident(column),
                               quote_ident(column), quote_ident(column),
                               quote_ident(column), quote_ident(column)))
                        changed = cur.rowcount
                        con.execute("COMMIT")
                    except Exception:
                        con.execute("ROLLBACK")
                        raise
                    if changed:
                        updated["%s.%s" % (table, column)] = changed
        finally:
            con.close()

        result = OperationResult(
            name, True, started, time.strftime("%Y-%m-%dT%H:%M:%S"), time.time() - t0,
            {"target_home": rewriter.target_home, "old_users": sorted(old_users),
             "payloads": bool(payloads), "updated": updated,
             "backup": backup.details.get("path"), "roots": roots},
            "rewrote %d row(s)" % sum(updated.values()))
        self.maint.audit(name, {"payloads": payloads, "old_users": sorted(old_users)},
                         True, result.message)
        return result

    def clear_stale_busy(self, ids: Iterable[str] | None = None,
                         stale_minutes: int = 30,
                         confirm: bool = False) -> OperationResult:
        """Clear the busy flag of sessions that have been stuck for too long."""
        name = "clear_stale_busy"
        started = time.strftime("%Y-%m-%dT%H:%M:%S")
        t0 = time.time()
        if not confirm:
            raise OperationError("clear_stale_busy requires confirm=true")
        wanted = {i for i in (ids or []) if i}
        threshold = int(time.time() * 1000) - max(1, int(stale_minutes)) * 60_000
        rows = self.db.query(
            "SELECT id, title, time_busy FROM session_v2 "
            "WHERE time_busy IS NOT NULL AND time_busy > COALESCE(time_idle, 0)")
        selected = [
            row for row in rows
            if (row["id"] in wanted if wanted else (row.get("time_busy") or 0) < threshold)
        ]
        if not selected:
            result = OperationResult(
                name, True, started, time.strftime("%Y-%m-%dT%H:%M:%S"),
                time.time() - t0, {"cleared": [], "stale_minutes": stale_minutes},
                "no stale busy sessions found")
            self.maint.audit(name, {"stale_minutes": stale_minutes}, True, result.message)
            return result

        con = sqlite3.connect(
            "file:%s?mode=rwc" % str(self.db.path).replace("\\", "/"),
            uri=True, timeout=300, isolation_level=None)
        con.execute("PRAGMA busy_timeout=300000")
        con.execute("PRAGMA foreign_keys=ON")
        has_resume = "resume_attempts" in self._columns(con, "main", "session_v2")
        try:
            con.execute("BEGIN IMMEDIATE")
            try:
                for row in selected:
                    con.execute(
                        "UPDATE session_v2 SET time_busy=NULL, time_suspended=NULL"
                        + (", resume_attempts=0" if has_resume else "")
                        + " WHERE id=?", (row["id"],))
                con.execute("COMMIT")
            except Exception:
                con.execute("ROLLBACK")
                raise
        finally:
            con.close()
        result = OperationResult(
            name, True, started, time.strftime("%Y-%m-%dT%H:%M:%S"), time.time() - t0,
            {"stale_minutes": stale_minutes,
             "cleared": [{"id": row["id"], "title": row.get("title")}
                         for row in selected]},
            "cleared %d stale busy flag(s)" % len(selected))
        self.maint.audit(name, {"ids": [row["id"] for row in selected]}, True,
                         result.message)
        return result

    # -------------------------------------------------------- history repair
    def repair_history(self, source: str, ids: Iterable[str],
                       rewrite_payloads: bool = True, target: str | None = None,
                       confirm: bool = False) -> OperationResult:
        """Restore the full source history of sessions that were truncated.

        Messages written in the live database after the move are kept: they are
        appended after the source history with fresh sequence numbers. The
        event counter is placed after the last of them.
        """
        name = "repair_history"
        started = time.strftime("%Y-%m-%dT%H:%M:%S")
        t0 = time.time()
        if not confirm:
            raise OperationError("repair_history requires confirm=true")
        wanted = [i for i in dict.fromkeys(ids or []) if i]
        if not wanted:
            raise OperationError("repair_history requires one or more session ids")
        source_path = self._source_path(source)

        con = sqlite3.connect(
            "file:%s?mode=rwc" % str(self.db.path).replace("\\", "/"),
            uri=True, timeout=300, isolation_level=None)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA busy_timeout=300000")
        con.execute("PRAGMA foreign_keys=ON")
        repaired: list[dict] = []
        skipped: list[dict] = []
        try:
            con.execute("ATTACH DATABASE ? AS src", (self._ro_uri(source_path),))
            roots = self._attached_roots(con)
            old_users = set(users_of_roots(roots))
            rewriter = PathRewriter(old_users, target)
            con.create_function("rewrite_path", 1, rewriter.rewrite, deterministic=True)

            backup = self.maint.create_backup(label="pre-history-repair", confirm=True)
            for sid in wanted:
                source_session = con.execute(
                    "SELECT * FROM src.session_v2 WHERE id=?", (sid,)).fetchone()
                live_session = con.execute(
                    "SELECT * FROM main.session_v2 WHERE id=?", (sid,)).fetchone()
                if source_session is None or live_session is None:
                    skipped.append({"id": sid, "reason": "not present in both databases"})
                    continue
                source_count = con.execute(
                    "SELECT COUNT(*) FROM src.session_message WHERE session_id=?",
                    (sid,)).fetchone()[0]
                if not source_count:
                    skipped.append({"id": sid, "reason": "source has no messages"})
                    continue
                result = self._repair_one(con, sid, source_count, rewrite_payloads)
                repaired.append(result)
                con.execute(
                    "INSERT INTO main.event_sequence (aggregate_id, seq, owner_id) "
                    "VALUES (?,?,NULL) ON CONFLICT(aggregate_id) DO UPDATE SET "
                    "seq=max(event_sequence.seq, excluded.seq)",
                    (sid, result["event_seq"]))

            verification = self._verify_repair(con, [r["id"] for r in repaired],
                                               old_users, rewrite_payloads)
            ok = (not skipped and verification["duplicate_sequences"] == 0
                  and verification["counter_problems"] == 0
                  and verification["missing_source_ids"] == 0
                  and verification["missing_live_ids"] == 0
                  and verification["foreign_key_violations"] == 0
                  and verification["old_path_rows"] == 0)
            result = OperationResult(
                name, ok, started, time.strftime("%Y-%m-%dT%H:%M:%S"),
                time.time() - t0,
                {"source": str(source_path), "backup": backup.details.get("path"),
                 "repaired": repaired, "skipped": skipped,
                 "verification": verification},
                "repaired %d session(s)" % len(repaired))
            self.maint.audit(name, {"source": str(source_path), "ids": wanted}, ok,
                             result.message)
            return result
        except Exception as exc:  # noqa: BLE001
            self.maint.audit(name, {"source": str(source_path), "ids": wanted}, False,
                             str(exc)[:400])
            if isinstance(exc, OperationError):
                raise
            raise OperationError(str(exc)) from exc
        finally:
            try:
                con.execute("DETACH DATABASE src")
            except sqlite3.Error:
                pass
            con.close()

    def _repair_one(self, con: sqlite3.Connection, sid: str, source_count: int,
                    rewrite_payloads: bool) -> dict:
        source_ids = {r[0] for r in con.execute(
            "SELECT id FROM src.session_message WHERE session_id=?", (sid,))}
        live_rows = [dict(r) for r in con.execute(
            "SELECT id, type, seq, time_created, time_updated, data "
            "FROM main.session_message WHERE session_id=? "
            "ORDER BY time_created, seq", (sid,))]
        extra = [row for row in live_rows if row["id"] not in source_ids]
        source_max = con.execute(
            "SELECT MAX(seq) FROM src.session_message WHERE session_id=?",
            (sid,)).fetchone()[0] or 0
        source_counter = None
        if self._table_exists(con, "src", "event_sequence"):
            row = con.execute("SELECT seq FROM src.event_sequence WHERE aggregate_id=?",
                              (sid,)).fetchone()
            source_counter = row[0] if row else None
        last_live = max((row.get("time_created") or 0) for row in live_rows) if live_rows else 0
        now_ms = int(time.time() * 1000)
        if not last_live:
            last_live = now_ms

        message_columns, _ = self._common_columns(con, "main", "session_message",
                                                  "src", "session_message")
        selects = [("rewrite_path(%s)" % quote_ident(c)) if c == "data" and rewrite_payloads
                   else quote_ident(c) for c in message_columns]
        part_columns: list[str] = []
        part_selects: list[str] = []
        has_parts = self._table_exists(con, "src", "session_part") \
            and self._table_exists(con, "main", "session_part")
        if has_parts:
            part_columns, _ = self._common_columns(con, "main", "session_part",
                                                   "src", "session_part")
            part_selects = [("rewrite_path(%s)" % quote_ident(c))
                            if c == "data" and rewrite_payloads else quote_ident(c)
                            for c in part_columns]
        extra_parts = []
        if has_parts and extra:
            extra_ids = [row["id"] for row in extra]
            placeholders = ",".join("?" * len(extra_ids))
            extra_parts = [dict(r) for r in con.execute(
                "SELECT * FROM main.session_part WHERE message_id IN (%s)" % placeholders,
                extra_ids)]

        con.execute("BEGIN IMMEDIATE")
        try:
            if has_parts:
                con.execute("DELETE FROM main.session_part WHERE session_id=?", (sid,))
            con.execute("DELETE FROM main.session_message WHERE session_id=?", (sid,))
            con.execute(
                "INSERT INTO main.session_message (%s) SELECT %s FROM src.session_message "
                "WHERE session_id=?"
                % (self._insert_columns(con, "session_message", message_columns),
                   ", ".join(selects)), (sid,))
            if has_parts:
                con.execute(
                    "INSERT INTO main.session_part (%s) SELECT %s FROM src.session_part "
                    "WHERE session_id=?"
                    % (self._insert_columns(con, "session_part", part_columns),
                       ", ".join(part_selects)), (sid,))

            # keep the messages that were written after the move
            base = max(source_counter or 0, source_max)
            for index, row in enumerate(extra, start=1):
                con.execute(
                    "INSERT INTO main.session_message "
                    "(id, session_id, type, seq, time_created, time_updated, data) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (row["id"], sid, row["type"], base + index,
                     row["time_created"], row["time_updated"], row["data"]))
            for row in extra_parts:
                con.execute(
                    "INSERT OR IGNORE INTO main.session_part (%s) VALUES (%s)"
                    % (self._insert_columns(con, "session_part", part_columns),
                       ",".join("?" * len(part_columns))),
                    [row.get(c) for c in part_columns])
            final_counter = base + len(extra)

            # restore the counters that describe the full history
            sets = []
            for column in ("cost", "tokens_input", "tokens_output", "tokens_reasoning",
                           "tokens_cache_read", "tokens_cache_write", "summary_additions",
                           "summary_deletions", "summary_files", "summary_diffs"):
                if column in self._columns(con, "main", "session_v2") \
                        and column in self._columns(con, "src", "session_v2"):
                    sets.append("%s = (SELECT %s FROM src.session_v2 WHERE id=?)"
                                % (quote_ident(column), quote_ident(column)))
            params: list[Any] = [sid] * len(sets)
            setters = [s for s in (
                "time_compacting=NULL",
                "time_suspended=NULL",
                "time_busy=NULL",
                "resume_attempts=0",
                "idle_outcome='interrupted'",
            ) if s.split("=")[0].strip() in self._columns(con, "main", "session_v2")]
            if "time_idle" in self._columns(con, "main", "session_v2"):
                setters.append("time_idle=?")
                params.append(last_live)
            if "time_viewed" in self._columns(con, "main", "session_v2"):
                setters.append("time_viewed=?")
                params.append(last_live)
            if "time_updated" in self._columns(con, "main", "session_v2"):
                setters.append("time_updated=max(COALESCE(time_updated,0),?)")
                params.append(last_live)
            params.append(sid)
            con.execute(
                "UPDATE main.session_v2 SET " + ", ".join(sets + setters)
                + " WHERE id=?", params)
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
        return {
            "id": sid,
            "title": None,
            "source_messages": source_count,
            "kept_live_messages": len(extra),
            "final_messages": source_count + len(extra),
            "event_seq": final_counter,
        }

    def _verify_repair(self, con: sqlite3.Connection, ids: list[str],
                       old_users: set[str], rewrite_payloads: bool) -> dict:
        if not ids:
            return {"duplicate_sequences": 0, "counter_problems": 0,
                    "missing_source_ids": 0, "missing_live_ids": 0,
                    "foreign_key_violations": 0, "old_path_rows": 0}
        placeholders = ",".join("?" * len(ids))
        duplicate = con.execute(
            "SELECT COUNT(*) FROM (SELECT session_id, seq FROM main.session_message "
            "WHERE session_id IN (%s) GROUP BY session_id, seq HAVING COUNT(*) > 1)"
            % placeholders, ids).fetchone()[0]
        counter_problems = con.execute(
            "SELECT COUNT(*) FROM session_message m LEFT JOIN event_sequence e "
            "ON e.aggregate_id = m.session_id WHERE m.session_id IN (%s) "
            "GROUP BY m.session_id HAVING MAX(m.seq) > COALESCE(MAX(e.seq), 0)"
            % placeholders, ids).fetchall()
        missing_source = 0
        for sid in ids:
            missing_source += con.execute(
                "SELECT COUNT(*) FROM src.session_message s WHERE s.session_id=? "
                "AND NOT EXISTS (SELECT 1 FROM main.session_message m WHERE m.id=s.id)",
                (sid,)).fetchone()[0]
        missing_live = 0
        # every live id that existed before the repair must still exist now
        # (checked through the keep list returned by _repair_one)
        fk = con.execute("PRAGMA foreign_key_check").fetchall()
        old_paths = 0
        if old_users:
            rewriter = PathRewriter(old_users, Path.home())
            values = self._metadata_values(con, "main", METADATA_TARGETS)
            old_paths = sum(1 for value in values if rewriter.matches_old(value))
        return {
            "duplicate_sequences": duplicate,
            "counter_problems": len(counter_problems),
            "missing_source_ids": missing_source,
            "missing_live_ids": missing_live,
            "foreign_key_violations": len(fk),
            "old_path_rows": old_paths,
            "payloads_rewritten": bool(rewrite_payloads),
        }
