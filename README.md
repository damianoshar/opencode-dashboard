# OpenCode Dashboard

A local dashboard for the OpenCode SQLite database (`~/.local/share/opencode/opencode.db`).
It exposes the same data and the same maintenance operations that were used to
recover, repair and reorganise the sessions in this environment - as a web UI
instead of one-off scripts.

## Install

```powershell
git clone https://github.com/damianoshar/opencode-dashboard.git
cd opencode-dashboard
python -m pip install -r requirements.txt
```

## Run

```powershell
.\run.ps1                 # http://127.0.0.1:8791
.\run.ps1 -Port 9000      # different port
.\run.ps1 -ReadOnly       # refuse every mutating endpoint
```

or directly:

```powershell
python -m dashboard.app
```

Requirements: Python 3.10+, `fastapi`, `uvicorn` (see `requirements.txt`).
The server binds to `127.0.0.1` only - it is a local tool.

Environment overrides:

| Variable | Meaning |
|---|---|
| `OPENCODE_DB` | database file (default `~/.local/share/opencode/opencode.db`) |
| `OPENCODE_DATA_DIR` | OpenCode data dir (logs, storage, snapshots) |
| `OPENCODE_STATE_DIR` | OpenCode state dir (default `~/.local/state/opencode`) |
| `OPENCODE_BIN` | path to the `opencode` executable (default: found on `PATH`) |
| `DASHBOARD_DATA_DIR` | where backups, bundles and exports are written |
| `DASHBOARD_RECOVERY_DIR` | recovery workspaces to list as backups (default `~/opencode-recovery`) |
| `DASHBOARD_HOST` / `DASHBOARD_PORT` | bind address |
| `DASHBOARD_READ_ONLY` | `1` blocks all maintenance endpoints |

## What it shows

| Tab | Contents |
|---|---|
| **Overview** | tiles (sessions, messages, projects, events, DB size, free pages, tokens, cost), WAL/page stats, health (orphan messages, orphan events, **seq-lag sessions**), sessions-per-day chart, message-type / model / agent / directory breakdowns, row counts for every table |
| **Sessions** | the `session_v2` table with filters (project, directory, agent, model, state, root/child/fork, date range, free text), sortable columns, table / grid / compact views, paginated, live aggregates, CSV + JSON export of the filtered set, click-through to a message drawer, **checkbox column with bulk actions** |
| **Chats** | a conversation viewer: every session as a chat, read from the **first** message with continuous scrolling (no pagination), plus a search through the **text** of the conversations |
| **Projects** | the `project` registry: worktree, VCS, session and message counts, cost, whether the directory still exists on disk, click a directory to filter the session list, **checkbox column with bulk actions** |
| **Directories** | every directory the app knows about, merged from `session_v2`, legacy `session`, `project`, `project_directory` and `worktree`, with orphan detection and on-disk checks |
| **Backups** | every backup file found (OpenCode data dir, dashboard backups, recovery workspaces) with size and mtime, one-click `quick_check` + `foreign_key_check` on any backup, and a backup creator |
| **Maintenance** | backup, verify, checkpoint, vacuum, prune projects, prune orphan counters, move sessions, export Markdown, export/restore a session bundle, repair event sequences, delete sessions and projects - each behind an explicit `confirm` and recorded in the audit log |
| **Migration** | health of a moved database (counter drift, stuck busy flags, foreign profile paths, duplicate seqs, log collisions), one-click repairs, and a merge import from another `opencode.db` with path rewriting and automatic `event_sequence` creation |
| **Schema** | every table with its columns, indexes and foreign keys, a row browser, and a read-only SQL console (`SELECT` / `WITH` / `PRAGMA` only) |
| **Storage & Logs** | size and file counts for the OpenCode data dir, logs, storage, snapshots, worktrees, tool output and the dashboard's own folders, plus a log tail viewer |

## Page routing

Every tab has its own URL, so a page can be bookmarked, reloaded and shared,
and the browser Back / Forward buttons work as expected:

| Route | View |
|---|---|
| `/` | Overview |
| `/sessions` | Sessions |
| `/sessions/<session-id>` | Sessions with the message drawer open |
| `/chats` | Chats |
| `/chats/<session-id>` | Chats with that conversation open |
| `/projects` | Projects |
| `/directories` | Directories |
| `/backups` | Backups |
| `/maintenance` | Maintenance |
| `/migration` | Migration |
| `/schema` | Schema |
| `/storage` | Storage & Logs |

* clicking a tab pushes the route with `history.pushState`, the Back and
  Forward buttons are handled with `popstate`;
* the active filters are part of the URL: `/sessions?search=CV&state=…` and
  `/projects?search=<name>` - reloading the page restores the same result
  set;
* a deep link such as `/sessions/ses_…` opens the drawer for that session
  directly;
* an unknown route falls back to the Overview;
* the server serves the app shell for every client-side path, but unknown
  `/api/…` paths still answer `404` instead of returning HTML.

## Chats - the conversation viewer

The **Chats** tab reads the conversations themselves, not the table rows:

* the left pane lists every session as a conversation (title, message count,
  the last prompt as a preview);
* the right pane shows the conversation of the selected session **starting at
  the first message** - there is **no pagination**: the viewer appends the
  next chunk of 120 messages when the end of the list scrolls into view, so
  the chat reads as one continuous scroll;
* the search box above the list searches the **text of the conversations**:
  * `prompts` scans the user messages only - fast enough for an interactive
    search on a large database;
  * `all messages` scans every stored message (prompts, answers, tool calls
    and their arguments). It is a full scan of the message table and takes
    noticeably longer - the UI says so while it runs;
* the search box inside the conversation finds a term in **that** conversation
  only. Every hit is listed with its snippet; clicking a hit jumps to the
  message. A hit that lies further down the conversation is loaded on demand
  (the 80 messages around it), so a 36,000-message chat stays usable;
* the matches are marked in the rendered text. Tool calls show both their
  arguments and their output, because the search runs against the stored
  message and would otherwise find text that is never displayed.

Only the readable text is sent to the browser - the raw `data` column of
`session_message` stays on the server. That keeps the payload small: the
largest conversation in the sample database is 36,103 messages / 295 MB raw,
but only about 149 MB of text, and the viewer loads it 120 messages at a
time. A conversation that is longer than 10,000 loaded messages stops
loading and asks for the search to find the rest.

### Chat endpoints

| Endpoint | What it does |
|---|---|
| `GET /api/conversations` | every session as a conversation (newest first), with a preview of the last prompt |
| `GET /api/conversations/search?q=…&scope=user\|all` | the conversations whose message text contains the term |
| `GET /api/sessions/<id>/conversation?offset=…&limit=…` | the messages of a conversation, oldest first; `from_seq` starts at a given sequence number |
| `GET /api/sessions/<id>/conversation/matches?q=…` | where a term appears inside one conversation |

## Bulk selection and delete

Both the **Sessions** and the **Projects** tab have a checkbox column:

* tick single rows, or use the header checkbox to select every row on the page;
* **shift+click** selects a range: the rows between the last row you clicked
  and the row you shift+click are selected in one go. It works on the
  checkbox and on the row itself - on a session row the shift+click selects
  the range instead of opening the message drawer. Shift+clicking the same
  checkbox again clears the whole range;
* the anchor is the last row you clicked without shift, so several
  shift+clicks can extend the same range. An anchor from another page is
  ignored - the range then starts at the row you clicked;
* **Select all N matching** switches to a server-side selection: the active
  filters are sent with the request, so the selection covers every row that
  matches - not only the rows that happen to be on the page;
* the bulk bar shows the live count and offers **Export bundles**,
  **Export Markdown**, **Move to…**, **Delete selected** and **Clear**.

The server resolves the selection itself: `filters: null` means "no
selection", while an empty filter set (no active filter) means "everything
that matches" - which is every row.

### Deleting sessions

`delete-sessions` removes the session through the OpenCode API
(`opencode api session.remove --param sessionID=…`) and only then purges the
legacy mirror rows (`session`, `message`, `part`, …) and the event counter.
If the API call fails, **nothing is deleted**: the session keeps its messages,
the failure is listed in `details.api_failures` and the operation reports
`ok: false`. This matters - an earlier version purged the rows first and left
empty shells behind.

### Deleting projects - the cascade warning

`session_v2.project_id` and `session.project_id` are `ON DELETE CASCADE` to
`project.id`: **deleting a project destroys every session that belongs to it**.

`delete-projects` therefore refuses to touch a project that still owns
sessions, and reports what it found:

```
1 selected project(s) still own 67 session(s) (0 legacy mirror rows):
C:/path/to/your/project (67 sessions).
Move the sessions to another project first, or repeat the delete with
delete_sessions=true to destroy them as well.
```

The legacy `session` mirror counts as ownership too - it cascades into
`message`, `todo` and `session_share`. The UI therefore asks for a **typed
confirmation**: the second step is a `window.prompt` in which the word
`DELETE` has to be typed out. Anything else (including an empty answer or
just `OK`) cancels the operation, so a stray click, an automation run or a
mis-typed confirmation can never destroy real sessions by accident.

Every mutating endpoint needs `{"confirm": true}` and is written to
`data/audit.log`.

## Maintenance operations

All of them refuse to run without `confirm: true`, are logged to
`data/audit.log`, and never stop the OpenCode service.

| Operation | What it does | Notes |
|---|---|---|
| `backup` | SQLite online backup into `data/backups` (or the OpenCode data dir) | writes a sidecar `.json` manifest with row counts |
| `checkpoint` | `PRAGMA wal_checkpoint(TRUNCATE)` | folds the WAL into the main file |
| `vacuum` | checkpoint + `secure_delete` + `VACUUM` | reclaims free pages; irreversible for deleted text |
| `prune-projects` | keeps one project, repoints legacy rows, deletes `permission` / `project_directory` / `worktree` | there is no project-delete API, so this is direct SQL in one transaction |
| `move-sessions` | `POST /api/session/{id}/move` for every session | needs `ids`, `filters` or `all: true` - never "everything" by accident |
| `delete-sessions` | `session.remove` via the API, then purges the legacy mirror rows | irreversible; nothing is purged when the API fails |
| `delete-projects` | deletes project rows | refuses projects that own sessions unless `delete_sessions: true` |
| `export-markdown` | one Markdown file per session + `manifest.json` | needs `ids`, `filters` or `all: true` |
| `export-bundle` | a self-contained JSON bundle for one session | restores later without a full DB backup |
| `restore-bundle` | re-inserts a session from a bundle | also advances `event_sequence.seq` |
| `repair-sequences` | aligns `event_sequence.seq` with `MAX(session_message.seq)` | see below |
| `prune-event-sequences` | removes the counters of deleted sessions | only session counters, and only when no `event` row still points at them |

### The `event_sequence` trap

`session_message` has `UNIQUE(session_id, seq)` and the app takes the next seq
from `event_sequence.seq` for the session's aggregate. A session restored with
plain `INSERT ... SELECT` keeps its messages but loses the counter, so the next
prompt tries a seq that already exists, every insert fails
(`Failed query: insert into "session_message"`), and **the session cannot send
prompts**.

Both `restore-bundle` and `repair-sequences` fix this, and the Overview tab
lists any session whose counter is behind its highest message seq.

`event_sequence` is not only a session table: it also holds the counters of
project aggregates and of a `global` aggregate. Only rows whose `aggregate_id`
starts with `ses_` and that have no session left are ever pruned - and only
when no `event` row still references them (otherwise the cascade would delete
the event history).

## Moving the database to another PC

Copying `opencode.db` from a machine with a different Windows profile leaves
every recorded path pointing at a home directory that no longer exists, and a
session that is merged in from another database can arrive without its
`event_sequence` counter. The **Migration** tab covers both halves of that
problem.

### After the move - health and repairs

The tab reads the live database and reports:

* **counter drift** - sessions whose `MAX(session_message.seq)` is ahead of
  `event_sequence.seq`, or that have no counter row at all. These are the
  sessions that will fail with a `UNIQUE` violation on the next prompt;
* **stale busy flags** - `time_busy` / `time_suspended` older than 30 minutes
  with no `time_idle` after them, i.e. sessions the app shows as running
  forever;
* **foreign profile paths** - rows in `session_v2`, `project`,
  `project_directory` and `worktree`, plus message and part payloads, that
  still point into another user's home directory;
* **duplicate `(session_id, seq)` pairs** and the sequence-collision lines in
  the recent OpenCode logs (`SQLiteError` / `UNIQUE constraint failed:
  session_message.session_id, session_message.seq`). A log line whose session
  now has a healthy counter is marked **historical**: the log keeps the old
  error, but it is not reported as a current failure.

Each finding has a repair: align the counters (`repair-sequences`), clear the
stale busy flags, or rewrite the foreign paths. Every repair is written to
`data/audit.log`; the import, the history repair and the path rewrite take a
backup before the first change.

### Import from another `opencode.db`

The source database is attached **read-only**; the live database is the only
target and the OpenCode service keeps running.

1. **Analyze** previews the merge and writes nothing: new vs. existing
   sessions, messages, parts, new projects, the path roots that would be
   rewritten, counter rows that would be created, and sessions that have more
   history in the source than in the live database;
2. **Import** merges - it never replaces:
   * only sessions whose id is missing from the live DB are copied;
   * projects are matched by the *rewritten* worktree; missing projects,
     directories and worktrees are created;
   * messages, parts, instruction state and instruction blobs are copied;
   * an `event_sequence` counter is created for every imported session as
     `max(source counter, highest source seq)`;
   * `time_busy`, `time_suspended`, `time_compacting` and `resume_attempts`
     are cleared, so an imported session does not inherit a stuck state;
   * payload text is rewritten too (optional, on by default);
   * a `pre-import` backup is taken before the first write.
3. **Repair history** restores a session whose import was truncated: the
   source messages are copied back, the messages written after the move are
   kept and appended after the source's highest seq, and the counter is
   advanced past them. A `pre-history-repair` backup is taken first.

Path rewriting understands `C:/Users/<user>`, `C:\Users\<user>` (including the
JSON-escaped `C:\\Users\\...` form), `/c/Users/<user>` (MSYS) and
`C_/Users/<user>` (CMake). It only rewrites the user names it detected in the
database (or the ones passed to the endpoint), never a well-known account such
as `Public` or `Default`, never the current user, and it leaves unrelated
paths - `/home/<user>`, another drive, a longer user name such as
`damianoshar` - untouched.

### Migration endpoints

| Endpoint | What it does |
|---|---|
| `GET /api/migration/health?stale_minutes=30` | counters, busy sessions, path drift, duplicate seqs, log collisions, diagnosis |
| `GET /api/migration/analyze?source=…&rewrite_payloads=true` | preview an import without writing |
| `POST /api/migration/import` | merge the missing sessions (`source`, `rewrite_payloads`, `target`, `confirm`) |
| `POST /api/migration/repair-history` | restore the full history of `ids` from `source` (`confirm`) |
| `POST /api/migration/rewrite-paths` | rewrite foreign profile roots in the live DB (`users`, `payloads`, `target`, `confirm`) |
| `POST /api/migration/clear-busy` | clear `time_busy` / `time_suspended` of `ids` (`confirm`) |

## Layout

```
opencode-dashboard/
  dashboard/
    config.py        paths and settings
    db.py            SQLite access (read-only by default, schema introspection)
    queries.py       projects, sessions, directories, stats, raw tables
    maintenance.py   backup, verify, shrink, prune, move, delete, export, repair
    migration.py     moved-database health, path rewrite, merge import, history repair
    api.py           HTTP routes
    app.py           FastAPI factory + static mount
    static/          index.html, app.js, styles.css
  scripts/
    verify_live.py       read-only health report of the live database
    ui_check.py          Playwright check of the routing, selection and migration UI
    restore_sessions.py  puts sessions that went missing back into the live DB
    build_docs.py        renders the GitHub Pages site
  docs/                source of the GitHub Pages site (placeholders, no URLs)
  .github/workflows/   pages.yml publishes the site, tests.yml runs the tests
  tests/
    conftest.py      shared fixtures (live client, scratch database)
    test_api.py      read-only API smoke tests            (marker: live)
    test_conversation.py the message parsing helpers       (marker: scratch)
    test_selection.py bulk selection / delete / cascade   (marker: scratch)
    test_migration.py moved-database import and repairs   (marker: scratch)
  pytest.ini         test paths, markers, import path
  run.ps1            start the server
  run-tests.ps1      run the test suite
  data/              backups, bundles, exports, audit.log (created on first run)
```

## The GitHub Pages site

`docs/` is the source of the landing page. It contains `{{PLACEHOLDER}}`
markers instead of absolute URLs, so no account or machine is baked into the
repository:

| Placeholder | Value |
|---|---|
| `{{REPO_URL}}` | `https://github.com/<owner>/<repo>` |
| `{{REPO_NAME}}` | `<owner>/<repo>` |
| `{{VERSION}}` | the latest git tag |
| `{{YEAR}}` | the current year |

```powershell
python scripts/build_docs.py          # docs/ -> site/
python scripts/build_docs.py --repo owner/name
```

`.github/workflows/pages.yml` runs the same script on every push to `main`
and publishes `site/` through GitHub Pages. Only `main` publishes: a tag
push used to deploy as well, and the two deployments raced each other - the
origin then kept serving the files of the older build until the next
deployment. A tag push still runs the test workflow.

## Tests

```powershell
.\run-tests.ps1            # everything (73 tests)
.\run-tests.ps1 -Live      # only the tests that read the live database
.\run-tests.ps1 -Scratch   # only the tests that use a temp database
.\run-tests.ps1 -Verbose   # full pytest output
```

`python -m pytest` works as well - `pytest.ini` points at `tests/` and puts the
project root on the import path.

Two kinds of tests:

* **live** - they talk to the real OpenCode database through the API, but only
  through read-only endpoints or with operations that are refused because
  `confirm` is missing;
* **scratch** - they build a miniature database in a temp directory with the
  real cascade rules and drive the maintenance code directly. The OpenCode CLI
  calls are faked, so a unit test can never reach the running service.

`.github/workflows/tests.yml` runs the scratch tests, checks the JavaScript
syntax and builds the site on every push. The live tests need a real
`opencode.db`, so they stay local.

Extra checks that live outside pytest:

```powershell
python scripts/verify_live.py    # counts, quick_check, foreign_key_check, seq lag
python scripts/ui_check.py       # browser check of routing + selection UI (Playwright)
```

## Recovering deleted sessions

`scripts/restore_sessions.py` puts sessions that went missing back into the
live database from a dashboard backup:

```powershell
python scripts/restore_sessions.py --backup data\backups\opencode.db.backup-<stamp>-dashboard --dry-run
python scripts/restore_sessions.py --backup data\backups\opencode.db.backup-<stamp>-dashboard --min-messages 4
```

* it only **inserts** rows that are missing - it never deletes anything;
* a session travels with its messages, parts, instructions, inbox, legacy
  mirror rows and events;
* the `event_sequence` counter of every restored session is raised to
  `MAX(session_message.seq)`, otherwise the restored session cannot send a
  prompt (see the `event_sequence` trap above);
* `--min-messages N` skips the empty shells and `--ids a,b,c` restores a
  specific set;
* sessions whose project no longer exists are skipped - `session_v2.project_id`
  is a foreign key.

## Notes and pitfalls

- **Never run `opencode service stop`** from inside an OpenCode session - it
  kills the session doing the work. VACUUM and backups are safe with the
  service running.
- The OpenAPI operation for removing a session is **`session.remove`**.
  `session.delete` does not exist: the server answers "Operation not found",
  the delete silently does nothing, and anything that cleans up rows afterwards
  leaves an empty shell behind.
- The project registry **regrows**: any process that resolves a directory
  re-registers it. Pruning is a snapshot, not a policy.
- Old paths survive inside message text and inside backup files. VACUUM only
  clears free pages in the live file.
- `secure_delete=ON` + `VACUUM` destroys recoverability of deleted rows.
- The dashboard never deletes or moves anything on its own; every mutating
  endpoint needs an explicit `confirm`.

## License

MIT - see [LICENSE](LICENSE).
