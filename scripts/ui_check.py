"""Browser check of the dashboard: page routing and bulk selection.

    python scripts/ui_check.py                       # against 127.0.0.1:8791
    python scripts/ui_check.py --url http://... --out C:/temp/shots

The script drives the dashboard in a browser: it checks the routes, the
conversation viewer, the selection UI and the delete flow. The only
destructive action is the deletion of **one empty project** (a project without
sessions) - that is what the feature is for, and it removes a stale registry
row.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8791")
    parser.add_argument("--out", default=str(Path.home() / "AppData/Local/Temp/opencode"))
    parser.add_argument("--skip-delete", action="store_true",
                        help="do not run the project delete check")
    args = parser.parse_args()

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Playwright is not installed: python -m pip install playwright && "
              "playwright install chromium", file=sys.stderr)
        return 2

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    failures: list[str] = []

    def check(condition: bool, message: str) -> None:
        print("%-58s %s" % (message, "ok" if condition else "FAILED"))
        if not condition:
            failures.append(message)

    def shift_click(page, selector: str, index: int) -> None:
        """A shift+click on a row.

        The event is dispatched directly: a real click would scroll the row
        into view and could land on the message drawer that an earlier click
        opened.
        """
        page.eval_on_selector_all(
            selector,
            "(els, i) => els[i].dispatchEvent(new MouseEvent('click', "
            "{bubbles: true, shiftKey: true}))",
            index,
        )

    base = args.url.rstrip("/")

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1500, "height": 950})
        dialogs: list[str] = []

        def on_dialog(dialog):
            """Accept the first dialog, refuse everything after it.

            The second prompt of the project delete asks for the word DELETE
            before it destroys the sessions of a project. This script must never
            type it: a stray accept would wipe real sessions.
            """
            dialogs.append(dialog.message)
            if len(dialogs) == 1:
                dialog.accept()
            else:
                dialog.dismiss()

        page.on("dialog", on_dialog)
        page.goto(base + "/", timeout=30000)
        page.wait_for_selector("#view-overview:not(.hidden)", timeout=15000)

        # --- routing --------------------------------------------------------
        check(page.url.replace(base, "") == "/", "root route is /")

        page.click('.tab[data-view="sessions"]')
        page.wait_for_selector("#sessions-table table", timeout=15000)
        check(page.url.replace(base, "") == "/sessions", "tab click routes to /sessions")

        page.fill("#f-search", "CV")
        page.wait_for_timeout(900)
        check("search=CV" in page.url, "the filter ends up in the query string")

        rows = page.query_selector_all("#sessions-table tbody tr")
        if rows:
            rows[0].click()
            page.wait_for_timeout(1200)
            check("/sessions/" in page.url, "a session row routes to /sessions/<id>")
            check(page.is_visible("#drawer"), "the drawer opens on a deep link")
            page.click("#drawer-close")
            page.wait_for_timeout(400)
            check("/sessions/" not in page.url, "closing the drawer returns to /sessions")

        page.go_back()
        page.wait_for_timeout(600)
        check(page.is_visible("#sessions-table"), "the back button keeps the app alive")

        # a search term that exists in this database: take the worktree of the
        # first project and use its last path segment
        page.goto(base + "/projects", timeout=30000)
        page.wait_for_selector("#projects-table table", timeout=15000)
        worktree = page.query_selector("#projects-table [data-project]").get_attribute("title")
        search_term = (worktree or "").replace("\\", "/").rstrip("/").split("/")[-1]
        page.goto(base + "/projects?search=" + search_term, timeout=30000)
        page.wait_for_selector("#projects-table table", timeout=15000)
        check(page.input_value("#p-search") == search_term,
              "the project search is restored from the URL")

        page.goto(base + "/nonsense", timeout=30000)
        page.wait_for_timeout(700)
        check(page.is_visible("#view-overview"), "an unknown route falls back to overview")

        # --- chats -----------------------------------------------------------
        # The conversation viewer: the list, the messages from the first one
        # (no pagination) and the search through the text of the conversation.
        page.goto(base + "/chats", timeout=30000)
        page.wait_for_selector("#view-chats:not(.hidden)", timeout=15000)
        page.wait_for_timeout(2000)
        items = page.query_selector_all(".chat-item")
        check(len(items) > 0, "the chats view lists the conversations (%d)" % len(items))
        check(page.query_selector("#view-chats .pager") is None,
              "the chats view has no pager")

        if items:
            items[0].click()
            page.wait_for_timeout(2500)
            check("/chats/" in page.url, "a conversation routes to /chats/<id>")
            # the message drawer of the Sessions tab must not cover the
            # conversation viewer
            check(not page.is_visible("#drawer"),
                  "the session drawer stays closed in the chats view")
            messages = page.query_selector_all("#chat-messages .chat-msg")
            check(len(messages) > 0, "the conversation renders its messages (%d)"
                  % len(messages))
            if messages:
                first_seq = int(messages[0].get_attribute("data-seq"))
                check(first_seq > 0,
                      "the conversation starts at the first message (seq %d)" % first_seq)
            more = page.inner_text("#chat-more")
            check("scroll" in more.lower() or "end of" in more.lower(),
                  "the viewer asks for more instead of paging (%r)" % more)

            # a word that really occurs in this conversation: the search runs
            # against the stored message, so the hit is guaranteed. The word
            # has to come from the text of a message - not from its header,
            # where the type label (model-switched, agent-switched, ...) would
            # give a word that is nowhere in the message itself.
            def word_of(nodes):
                for node in nodes:
                    texts = [part.inner_text()
                             for part in node.query_selector_all(".chat-text")]
                    found = re.findall(r"[A-Za-z]{6,}", " ".join(texts))
                    if found:
                        return found[0]
                return ""

            word = word_of(page.query_selector_all("#chat-messages .chat-msg.user"))
            from_prompt = bool(word)
            if not word:
                word = word_of(page.query_selector_all("#chat-messages .chat-msg"))
            if word:
                page.fill("#chat-in-search", word)
                page.wait_for_timeout(2500)
                info = page.inner_text("#chat-in-info")
                check("match" in info.lower(),
                      "the in-conversation search finds the word %r (%r)" % (word, info))
                check(len(page.query_selector_all(".chat-match")) > 0,
                      "the matches are listed")
                check(len(page.query_selector_all("#chat-messages .chat-msg.hit")) > 0,
                      "the matching message is marked")

                if not from_prompt:
                    # the word is not in a prompt: the prompt-only search would
                    # not find it, so the full scan is used
                    page.check('input[name=chat-scope][value=all]')
                    page.wait_for_timeout(500)
                page.fill("#chat-search", word)
                page.wait_for_timeout(800)
                info = page.inner_text("#chat-search-info")
                for _ in range(60):
                    if "searching" not in info.lower():
                        break
                    page.wait_for_timeout(1000)
                    info = page.inner_text("#chat-search-info")
                check("contain" in info.lower(),
                      "the global search finds the word %r (%r)" % (word, info))
            page.screenshot(path=str(out / "ui-chats.png"))

        # a deep link opens the conversation and not the message drawer
        page.goto(base + "/chats", timeout=30000)
        page.wait_for_selector("#view-chats:not(.hidden)", timeout=15000)
        page.wait_for_timeout(2000)
        if page.query_selector_all(".chat-item"):
            chat_id = page.query_selector_all(".chat-item")[0].get_attribute("data-chat")
            page.goto(base + "/chats/" + chat_id, timeout=30000)
            page.wait_for_selector("#view-chats:not(.hidden)", timeout=15000)
            page.wait_for_timeout(2500)
            check(not page.is_visible("#drawer"),
                  "a chat deep link does not open the session drawer")
            check(len(page.query_selector_all("#chat-messages .chat-msg")) > 0,
                  "a chat deep link renders the conversation")
            # the back button leaves the conversation, it does not walk
            # through a duplicate entry of the same URL
            page.go_back()
            page.wait_for_timeout(1200)
            check("/chats/" not in page.url,
                  "the back button leaves the conversation (%s)" % page.url.replace(base, ""))

        # --- maintenance ----------------------------------------------------
        # The maintenance buttons live in the static markup. They have to be
        # bound when the view is shown - not only after the schema view has
        # rendered. Open the view directly and click one of them.
        # The integrity check is answered with a stub: a real quick_check on a
        # multi-gigabyte database would take minutes, and the check is about
        # the click handler, not about SQLite.
        page.route(
            "**/api/backups/status*",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body='{"ok": true, "quick_check": "ok", "foreign_key_violations": 0}',
            ),
        )
        page.goto(base + "/maintenance", timeout=30000)
        page.wait_for_selector("#view-maintenance:not(.hidden)", timeout=15000)
        page.wait_for_timeout(1200)
        ops = page.query_selector_all("#view-maintenance [data-op]")
        check(len(ops) > 0, "the maintenance view exposes %d operation buttons" % len(ops))

        page.click('#view-maintenance [data-op="verify"]')
        page.wait_for_timeout(2500)
        result = page.inner_text("#m-verify-result")
        check("quick_check" in result,
              "a maintenance button works when the view is opened directly (%s)"
              % result.replace("\n", " ")[:120])
        page.screenshot(path=str(out / "ui-maintenance.png"))
        page.unroute("**/api/backups/status*")

        # --- migration ------------------------------------------------------
        # The live view is read-only. Analysis is stubbed with a canned payload:
        # the point is the form, the rendered preview and the disabled/enabled
        # import button - not a multi-gigabyte scan.
        page.goto(base + "/migration", timeout=30000)
        page.wait_for_selector("#view-migration:not(.hidden)", timeout=15000)
        page.wait_for_timeout(1200)
        check(page.url.replace(base, "") == "/migration",
              "the migration view has its own route")
        check(page.is_visible("#mig-health"), "the migration health card renders")
        check(len(page.inner_text("#mig-health")) > 20,
              "the health card shows counters and paths")
        check("found" in page.inner_text("#mig-source-hint")
              or "not found" in page.inner_text("#mig-source-hint"),
              "the default source database is described")

        analysis = {
            "source": {"path": "C:/tmp/source.db", "sessions": 2, "migrations": 70},
            "live": {"migrations": 62},
            "sessions": {"total": 2, "new": 2, "existing": 0,
                         "new_ids": ["ses_a", "ses_b"]},
            "messages": {"new": 10}, "parts": {"new": 12},
            "projects": {"new": [{"id": "p1", "worktree": "C:/Users/newuser/x"}]},
            "paths": {
                "target_home": "C:/Users/newuser",
                "roots": [{"root": "C:/Users/olduser", "user": "olduser",
                           "style": "drive", "rows": 3,
                           "proposed": "C:/Users/newuser"}],
                "old_users": ["olduser"], "rewrite_payloads": True,
            },
            "counters": {"source_has_table": False, "missing_in_source": 2,
                         "will_create": 2},
            "truncated": [{"id": "ses_trunc", "title": "truncated", "source_messages": 4,
                           "live_messages": 2, "missing": 2}],
            "warnings": ["old profile paths will be rewritten"],
            "problems": [], "can_import": True,
        }
        page.route(
            "**/api/migration/analyze*",
            lambda route: route.fulfill(
                status=200, content_type="application/json",
                body=json.dumps(analysis)),
        )
        page.fill("#mig-source", "C:/tmp/source.db")
        page.click("#mig-analyze")
        page.wait_for_timeout(1200)
        preview = page.inner_text("#mig-analysis")
        check("new sessions" in preview and "ses_trunc" in preview,
              "the analysis preview renders the counts and the truncated row")
        check("C:/Users/olduser" in preview, "the old profile root is listed")
        check(len(page.query_selector_all(
            "#mig-analysis [data-repair-history]")) == 1,
            "a truncated session offers a history repair")
        check(page.is_enabled("#mig-import"),
              "the import button is enabled when the analysis can import")
        page.screenshot(path=str(out / "ui-migration.png"))
        page.unroute("**/api/migration/analyze*")

        # --- selection ------------------------------------------------------
        page.click('.tab[data-view="sessions"]')
        page.wait_for_selector("#sessions-table table", timeout=15000)
        boxes = page.query_selector_all("#sessions-table .sel-box")
        check(len(boxes) > 0, "session rows expose a checkbox (%d)" % len(boxes))
        check(not page.is_visible("#session-bulkbar"), "bulk bar hidden before a selection")

        page.check("#sessions-table .sel-box")
        page.wait_for_timeout(300)
        check(page.is_visible("#session-bulkbar"), "bulk bar appears after selecting a row")
        count = page.inner_text("#session-selection-count")
        check("1 selected" in count, "bulk bar reports the selection (%r)" % count)
        page.screenshot(path=str(out / "ui-sessions-selection.png"))

        # --- shift+click ----------------------------------------------------
        # A click with shift held selects every row between the anchor and
        # the clicked one.
        boxes = page.query_selector_all("#sessions-table .sel-box")
        if len(boxes) > 5:
            boxes[4].click(modifiers=["Shift"])
            page.wait_for_timeout(500)
            checked = page.query_selector_all("#sessions-table .sel-box:checked")
            check(len(checked) == 5,
                  "shift+click selects the rows in between (%d checked)" % len(checked))
            check("5 selected" in page.inner_text("#session-selection-count"),
                  "the bulk bar counts the range (%r)"
                  % page.inner_text("#session-selection-count"))
            page.screenshot(path=str(out / "ui-sessions-shift.png"))

            # the same click again clears the whole range
            boxes[4].click(modifiers=["Shift"])
            page.wait_for_timeout(500)
            checked = page.query_selector_all("#sessions-table .sel-box:checked")
            check(len(checked) == 0,
                  "shift+click again clears the range (%d checked)" % len(checked))

        # a shift+click on a row selects the range instead of opening the
        # message drawer
        rows = page.query_selector_all("#sessions-table tbody tr")
        if len(rows) > 5:
            shift_click(page, "#sessions-table tbody tr", 0)
            page.wait_for_timeout(300)
            shift_click(page, "#sessions-table tbody tr", 4)
            page.wait_for_timeout(500)
            checked = page.query_selector_all("#sessions-table .sel-box:checked")
            check(len(checked) == 5,
                  "shift+click on a row selects the range (%d checked)" % len(checked))
            check(not page.is_visible("#drawer"),
                  "shift+click on a row does not open the drawer")

        # a plain click on a row still opens the session
        page.query_selector_all("#sessions-table tbody tr")[0].click()
        page.wait_for_timeout(900)
        check(page.is_visible("#drawer"), "a plain row click still opens the drawer")
        page.click("#drawer-close")
        page.wait_for_timeout(400)

        if page.is_visible('#session-bulkbar [data-bulk="clear"]'):
            page.click('#session-bulkbar [data-bulk="clear"]')
            page.wait_for_timeout(400)
        # the select-all check below needs a selection to start from
        page.check("#sessions-table .sel-box")
        page.wait_for_timeout(300)

        page.click('#session-bulkbar [data-bulk="select-all"]')
        page.wait_for_timeout(600)
        count = page.inner_text("#session-selection-count")
        check("all matching" in count, "select-all matching works (%r)" % count)
        page.screenshot(path=str(out / "ui-sessions-select-all.png"))

        page.click('#session-bulkbar [data-bulk="clear"]')
        page.wait_for_timeout(300)
        check(not page.is_visible("#session-bulkbar"), "clear hides the bulk bar")

        for mode in ("grid", "compact"):
            page.click('[data-mode="%s"]' % mode)
            page.wait_for_timeout(500)
            boxes = page.query_selector_all("#sessions-table .sel-box")
            check(len(boxes) > 0, "%s view keeps the checkboxes (%d)" % (mode, len(boxes)))
            page.screenshot(path=str(out / ("ui-sessions-%s.png" % mode)))
        page.click('[data-mode="table"]')
        page.wait_for_timeout(300)

        # --- projects -------------------------------------------------------
        page.click('.tab[data-view="projects"]')
        page.wait_for_selector("#projects-table table", timeout=15000)
        pboxes = page.query_selector_all("#projects-table .project-sel")
        check(len(pboxes) > 0, "project rows expose a checkbox (%d)" % len(pboxes))
        page.check("#projects-table .project-sel")
        page.wait_for_timeout(300)
        check(page.is_visible("#project-bulkbar"), "project bulk bar appears")
        count = page.inner_text("#project-selection-count")
        check("1 selected" in count, "project bulk bar reports the selection (%r)" % count)
        page.screenshot(path=str(out / "ui-projects-selection.png"))

        # shift+click selects the rows in between, on the checkbox and on
        # the row itself
        pboxes = page.query_selector_all("#projects-table .project-sel")
        if len(pboxes) > 3:
            pboxes[2].click(modifiers=["Shift"])
            page.wait_for_timeout(500)
            checked = page.query_selector_all("#projects-table .project-sel:checked")
            check(len(checked) == 3,
                  "shift+click selects the projects in between (%d checked)" % len(checked))

        prows = page.query_selector_all("#projects-table tbody tr")
        if len(prows) > 3:
            shift_click(page, "#projects-table tbody tr", 0)
            page.wait_for_timeout(300)
            shift_click(page, "#projects-table tbody tr", 3)
            page.wait_for_timeout(500)
            checked = page.query_selector_all("#projects-table .project-sel:checked")
            check(len(checked) == 4,
                  "shift+click on a project row selects the range (%d checked)"
                  % len(checked))

        # --- delete an empty project ----------------------------------------
        if not args.skip_delete:
            # drop the selection of the check above: it points at the first
            # row, which is the project that owns the sessions
            if page.is_visible('#project-bulkbar [data-bulk="clear"]'):
                page.click('#project-bulkbar [data-bulk="clear"]')
                page.wait_for_timeout(600)

            empty = None
            for row in page.query_selector_all("#projects-table tbody tr"):
                cells = row.query_selector_all("td")
                if len(cells) > 3 and cells[3].inner_text().strip() == "0":
                    empty = row
                    break
            if empty is None:
                print("%-58s skipped" % "delete an empty project (no empty project left)")
            else:
                project_id = empty.query_selector(".project-sel").get_attribute("data-id")
                empty.query_selector(".project-sel").check()
                page.wait_for_timeout(200)
                dialogs.clear()
                page.click('#project-bulkbar [data-bulk="delete"]')
                page.wait_for_timeout(2500)
                check(bool(dialogs), "the delete asks for a confirmation")
                check(len(dialogs) == 1,
                      "an empty project is deleted without a cascade prompt (%d dialogs)"
                      % len(dialogs))
                result = page.inner_text("#projects-result")
                check('"ok": true' in result, "the empty project was deleted (%s)"
                      % result.replace("\n", " ")[:160])
                check(page.query_selector('[data-id="%s"]' % project_id) is None,
                      "the deleted project is gone from the table")
                page.screenshot(path=str(out / "ui-project-delete.png"))
        browser.close()

    print("\nscreenshots in %s" % out)
    if failures:
        print("%d check(s) failed" % len(failures))
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
