import datetime as dt

import pytest

from lint.core import Cost, Snapshot
from lint.detectors import esql_queries as eq

DOC = """# ES|QL

```esql
FROM logs-*
| WHERE a > 1
| LIMIT 5
```

```
FROM idx | STATS c = COUNT(*)
```

```esql
FROM idx
| DELETE
```

```esql
| WHERE just_a_fragment
```

```python
FROM = 1
```
"""


@pytest.mark.parametrize("q,word", [
    ("FROM a | DELETE", "DELETE"),
    ("FROM a\n| insert into b", "INSERT"),
    ("UPDATE x", "UPDATE"),
])
def test_write_commands_are_refused(q, word):
    assert eq.refuse_write(q) == word


@pytest.mark.parametrize("q", ["FROM a | DROP b", "FROM a | EVAL delete = 1", "FROM a | KEEP update"])
def test_read_queries_with_write_looking_words_are_allowed(q):
    assert eq.refuse_write(q) is None


def test_refused_query_never_reaches_the_cluster(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("cluster contacted")

    monkeypatch.setattr(eq, "post", boom)
    snap = Snapshot({"s.md": "```esql\nFROM a\n| DELETE\n```\n"}, dt.date(2026, 11, 1))
    res = eq.run(snap, Cost())
    assert [n["kind"] for n in res.notes] == ["refused_write"] and not res.findings


def test_extraction_picks_marked_and_unmarked_blocks_only():
    qs = eq.extract(DOC)
    assert [q.text.split("\n")[0] for q in qs] == ["FROM logs-*", "FROM idx | STATS c = COUNT(*)", "FROM idx", "| WHERE just_a_fragment"]
    assert (qs[0].line_start, qs[0].line_end) == (4, 6)


def test_prepare_adds_limit_zero_and_replaces_placeholders():
    assert eq.prepare("FROM <index>\n| LIMIT 5;").endswith("| LIMIT 5\n| LIMIT 0")
    assert "lint_placeholder" in eq.prepare("FROM <index>")
    assert eq.prepare("SHOW INFO") == "SHOW INFO"


def test_classification():
    err = lambda t, r: (400, {"error": {"type": t, "reason": r}})
    assert eq.classify(200, {})[0] == "ok"
    assert eq.classify(*err("parsing_exception", "line 1:1: mismatched input"))[0] == "syntax"
    assert eq.classify(*err("verification_exception", "line 1:6: Unknown index [x]"))[0] == "needs_schema"
    assert eq.classify(*err("verification_exception", "Unknown column [f]"))[0] == "needs_schema"
    assert eq.classify(*err("parsing_exception", "Unknown query parameter [p]"))[0] == "needs_schema"
    assert eq.classify(*err("verification_exception", "argument of [x] must be [keyword]")) == ("error:verification_exception", "argument of [x] must be [keyword]")
    assert eq.classify(None, "refused")[0] == "unreachable"


def test_run_reports_each_class(monkeypatch):
    replies = {"syntax": (400, {"error": {"type": "parsing_exception", "reason": "bad"}}),
               "schema": (400, {"error": {"type": "verification_exception", "reason": "Unknown index [i]"}})}
    monkeypatch.setattr(eq, "post", lambda q, c: replies["syntax"] if "BROKEN" in q else replies["schema"])
    snap = Snapshot({"s.md": "```esql\nFROM a | BROKEN\n```\n\n```esql\nFROM b | LIMIT 1\n```\n"}, dt.date(2026, 11, 1))
    res = eq.run(snap, Cost())
    assert [f.kind for f in res.findings] == ["syntax"] and res.findings[0].line_start == 2
    assert [n["kind"] for n in res.notes] == ["needs_schema"]
    assert "9.4.0" in res.reason
