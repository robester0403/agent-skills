"""`python -m lint.check`: the two execution checks by default, the docs reviewer only on request."""
import datetime as dt
import json

from lint import check, docs, docs_review
from lint.core import Detector, Finding, Result

DATE = dt.date(2026, 11, 25)
DOC = "LOCATE(string, substring) returns the position of substring in string."
FILLER = tuple(f"Snapshot repository {i} settings and lifecycle." for i in range(30))


def skill(tmp_path):
    d = tmp_path / "my-skill"
    (d / "references").mkdir(parents=True)
    (d / "SKILL.md").write_text("intro\nuse LOCATE(substring, string)\ntail\n")
    (d / "references" / "more.md").write_text("more\n")
    (d / ".hidden.md").write_text("never read\n")
    return d


def flagging(name, seen):
    def run(snap, cost):
        seen.append((name, sorted(snap.files)))
        f = next(iter(snap.files))
        return Result(findings=[Finding(name, f, 2, 2, "x", f"{name} says no")] if f.endswith("SKILL.md") else [])
    return Detector(name, run, "fake")


def fake_detectors(monkeypatch, seen):
    table = {n: flagging(n, seen) for n in ("cli_commands", "esql_queries", "other")}
    monkeypatch.setattr(check, "DETECTORS", table)


def test_default_runs_only_the_two_execution_checks_on_every_markdown_file(tmp_path, monkeypatch):
    seen = []
    fake_detectors(monkeypatch, seen)
    rows = check.check(skill(tmp_path), DATE)["findings"]
    assert {n for n, _ in seen} == {"cli_commands", "esql_queries"}
    assert sorted({f[0] for _, f in seen}) == ["SKILL.md", "references/more.md"]
    assert [(r["check"], r["file"], r["line_start"], r["label"]) for r in rows] == [
        ("cli_commands", "SKILL.md", 2, check.EXECUTED), ("esql_queries", "SKILL.md", 2, check.EXECUTED)]


def docs_runner(calls):
    def run(prompt, model):
        calls.append(prompt)
        if "CLAIMS TO CHECK" not in prompt:
            return json.dumps([{"line_start": 2, "line_end": 2, "claim": "locate", "search_terms": ["LOCATE", "substring"]}]), 0.4, "{}"
        if "use LOCATE(substring, string)" in prompt:
            return json.dumps([{"line_start": 2, "line_end": 2, "claim": "argument order", "doc_quote": DOC[:40], "doc_ref": "D1"}]), 0.4, "{}"
        return "[]", 0.4, "{}"
    return run


def corpus(date):
    c = docs.Corpus(date, refs={"elasticsearch": "abc"},
                    chunks=[docs.Chunk("elasticsearch", "docs/x.md", "abc", "", t) for t in (DOC, *FILLER)])
    docs._index(c)
    return c


def test_docs_review_runs_only_when_asked_and_is_labelled_unconfirmed(tmp_path, monkeypatch):
    seen, calls = [], []
    fake_detectors(monkeypatch, seen)
    monkeypatch.setattr(docs, "corpus_for", corpus)
    d = skill(tmp_path)
    assert all(r["check"] != docs_review.NAME for r in check.check(d, DATE)["findings"])
    assert calls == []
    rows = check.check(d, DATE, review=check.DocsReviewOptions(runner=docs_runner(calls), cap_usd=5.0, ledger=tmp_path / "l"))["findings"]
    flagged = [r for r in rows if r["check"] == docs_review.NAME]
    assert [(r["file"], r["line_start"], r["label"]) for r in flagged] == [("SKILL.md", 2, check.UNCONFIRMED)]
    assert check.UNCONFIRMED == "unconfirmed until executed"


def test_docs_review_stops_starting_calls_at_the_spend_cap(tmp_path, monkeypatch):
    calls = []
    fake_detectors(monkeypatch, [])
    monkeypatch.setattr(docs, "corpus_for", corpus)
    rep = check.check(skill(tmp_path), DATE, review=check.DocsReviewOptions(runner=docs_runner(calls), cap_usd=0.5, ledger=tmp_path / "l"))
    assert len(calls) == 2  # the first call starts at $0, the second at $0.40 < $0.50, the third is refused
    assert any("spend cap" in n for n in rep["notes"])
    assert {r["check"] for r in rep["findings"]} == {"cli_commands", "esql_queries", docs_review.NAME}


def test_cli_exit_code_and_json_output(tmp_path, monkeypatch, capsys):
    fake_detectors(monkeypatch, [])
    assert check.main([str(skill(tmp_path)), "--date", "2026-11-25", "--json"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert {r["check"] for r in out["findings"]} == {"cli_commands", "esql_queries"}
    clean = tmp_path / "clean"
    clean.mkdir()
    (clean / "SKILL.md").write_text("nothing to check\n")
    monkeypatch.setattr(check, "DETECTORS", {n: Detector(n, lambda s, c: Result(), "fake") for n in check.DEFAULT})
    assert check.main([str(clean), "--date", "2026-11-25"]) == 0
