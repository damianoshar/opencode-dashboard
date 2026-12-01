"""Tests for the conversation viewer.

The parsing helpers are pure functions, so they are tested without a
database. The API tests read the live database through read-only endpoints.
"""

from __future__ import annotations

import pytest

from dashboard.queries import _snippet, parse_message

pytestmark = pytest.mark.scratch


# --------------------------------------------------------------- parse_message
def test_parse_user_message():
    parsed = parse_message('{"time":{"created":1},"text":"hello there","files":[]}')
    assert parsed["text"] == "hello there"
    assert [part["kind"] for part in parsed["parts"]] == ["text"]
    assert parsed["parts"][0]["text"] == "hello there"


def test_parse_assistant_message_with_tool_call():
    raw = (
        '{"agent":"build","model":{"id":"gpt-x","providerID":"acme"},"content":['
        '{"type":"text","text":"looking now"},'
        '{"type":"reasoning","text":"thinking"},'
        '{"type":"tool","id":"call_1","name":"read","state":{"status":"completed",'
        '"input":{"path":"C:/tmp/a.txt","limit":5},'
        '"output":"file contents"}}]}'
    )
    parsed = parse_message(raw)
    kinds = [part["kind"] for part in parsed["parts"]]
    assert kinds == ["text", "reasoning", "tool"]
    assert parsed["agent"] == "build"
    assert parsed["model"] == "gpt-x"
    assert parsed["provider"] == "acme"

    tool = parsed["parts"][2]
    assert tool["name"] == "read"
    assert tool["status"] == "completed"
    assert tool["text"] == "file contents"
    # the arguments are kept too: the search runs against the stored message
    # and would otherwise find text that is never displayed
    assert "C:/tmp/a.txt" in tool["input"]


def test_parse_tool_output_as_a_list_of_chunks():
    raw = ('{"content":[{"type":"tool","name":"shell","state":{"status":"completed",'
           '"content":[{"type":"text","text":"line one"},{"type":"text","text":"line two"}]}}]}')
    parsed = parse_message(raw)
    assert parsed["parts"][0]["text"] == "line one\nline two"


def test_parse_compaction_and_note_messages():
    compaction = parse_message('{"summary":"the plan so far"}')
    assert compaction["parts"][0]["kind"] == "summary"
    assert compaction["text"] == "the plan so far"

    note = parse_message('{"time":{"created":1},"outcome":"succeeded"}')
    assert note["parts"][0]["kind"] == "note"
    assert note["text"] == "succeeded"


def test_parse_never_returns_the_raw_record():
    raw = '{"text":"hi","secret":"do-not-show"}'
    parsed = parse_message(raw)
    assert "do-not-show" not in parsed["text"]
    assert "do-not-show" not in str(parsed["parts"])


def test_parse_broken_json_does_not_raise():
    parsed = parse_message("{not json")
    assert isinstance(parsed["text"], str)
    assert isinstance(parsed["parts"], list)


# -------------------------------------------------------------------- snippets
def test_snippet_centres_on_the_query():
    text = "the quick brown fox jumps over the lazy dog"
    snippet = _snippet(text, "jumps")
    assert "jumps" in snippet
    assert snippet.index("jumps") < snippet.index("lazy")


def test_snippet_falls_back_to_the_raw_record():
    """A hit that is not in the readable text must still be visible."""
    raw = '{"model":{"id":"gpt-x"},"content":[],"note":"the sorting hint"}'
    snippet = _snippet("nothing readable here", "sorting", fallback=raw)
    assert "sorting" in snippet


def test_snippet_without_a_hit_returns_the_beginning():
    assert _snippet("hello world", "zzz") == "hello world"
    assert _snippet("x" * 500, "zzz").startswith("x" * 10)


def test_snippet_unescapes_the_raw_json():
    raw = '{"text":"line one\\nline two with the term"}'
    snippet = _snippet("", "term", fallback=raw)
    assert "\n" in snippet
    assert "term" in snippet
