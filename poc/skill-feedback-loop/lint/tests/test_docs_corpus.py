"""The docs reviewer's corpus and spend guard: date-matched docs, chunking, search, the spend cap."""
import datetime as dt
import os
import subprocess

import pytest

from lint import docs, docs_review

DOC = "The pie chart accepts styling.donut_hole, one of none, s, m or l, under the styling object."
FILLER = tuple(f"Snapshot repository {i} settings and lifecycle." for i in range(30))  # gives the rare terms real idf


def corpus(date=dt.date(2026, 10, 28), texts=(DOC,)):
    c = docs.Corpus(date, refs={"kibana": "abc"},
                    chunks=[docs.Chunk("kibana", "docs/x.md", "abc", "", t) for t in (*texts, *FILLER)])
    docs._index(c)
    return c


def _commit(repo, name, date):
    (repo / name).write_text(name)
    env = {**os.environ, "GIT_AUTHOR_DATE": f"{date}T12:00:00Z", "GIT_COMMITTER_DATE": f"{date}T12:00:00Z",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", "-C", str(repo), "add", name], check=True, env=env)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", name], check=True, env=env)
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()


def test_docs_resolve_to_the_last_commit_on_or_before_the_date(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    first = _commit(tmp_path, "a.md", "2026-04-01")
    second = _commit(tmp_path, "b.md", "2026-06-01")
    assert docs.commit_on_or_before(tmp_path, dt.date(2026, 3, 31)) is None
    assert docs.commit_on_or_before(tmp_path, dt.date(2026, 4, 1)) == first
    assert docs.commit_on_or_before(tmp_path, dt.date(2026, 5, 31)) == first
    assert docs.commit_on_or_before(tmp_path, dt.date(2026, 6, 1)) == second
    # materialising an older date detaches HEAD there; a later date must still reach the later commit
    subprocess.run(["git", "-C", str(tmp_path), "checkout", "-q", "--detach", first], check=True)
    assert docs.commit_on_or_before(tmp_path, dt.date(2026, 6, 1)) == second


def test_a_merged_side_history_never_stands_in_for_the_main_line(tmp_path):
    """elastic/elasticsearch main merges an unrelated history (no docs/); its commits must not be picked."""
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)
    first = _commit(tmp_path, "a.md", "2026-04-01")
    subprocess.run(["git", "-C", str(tmp_path), "checkout", "-q", "--orphan", "side"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "rm", "-q", "-rf", "."], check=True)
    _commit(tmp_path, "x.txt", "2026-05-01")
    subprocess.run(["git", "-C", str(tmp_path), "checkout", "-q", "main"], check=True)
    env = {**os.environ, "GIT_COMMITTER_DATE": "2026-06-01T12:00:00Z", "GIT_AUTHOR_DATE": "2026-06-01T12:00:00Z",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", "-C", str(tmp_path), "merge", "-q", "--allow-unrelated-histories", "-m", "m", "side"], check=True, env=env)
    subprocess.run(["git", "-C", str(tmp_path), "branch", "-q", "-D", "side"], check=True)
    assert docs.commit_on_or_before(tmp_path, dt.date(2026, 5, 15)) == first


def test_markdown_chunks_keep_their_heading_and_respect_the_size_limit():
    text = "# Pie\n\nstyling.donut_hole sets the hole.\n\n## Other\n\n" + "word " * 400
    ch = docs.chunk_file("x.md", text, 300)
    assert ch[0] == ("Pie", "# Pie\n\nstyling.donut_hole sets the hole.\n")
    assert all(len(t) <= 300 for _, t in ch) and {h for h, _ in ch} == {"Pie", "Other"}


def test_search_prefers_the_chunk_with_the_rare_term():
    c = corpus(texts=("pie charts pie charts", DOC, "nothing here"))
    assert docs.search(c, docs.tokens("donut_hole pie"), 1, 0)[0][1] == 1


def test_spend_cap_refuses_a_call_and_the_cache_answers_repeats(tmp_path):
    calls = []

    def base(prompt, model):
        calls.append(prompt)
        return "[]", 3.0, "{}"
    run = docs_review.guarded(base, cap=5.0, root=tmp_path)
    assert run("p1", "haiku")[1] == 3.0
    assert run("p1", "haiku")[1] == 3.0 and len(calls) == 1  # cached, not spent again
    run("p2", "haiku")  # 3.0 recorded < 5.0, so this call may start
    with pytest.raises(docs_review.SpendCapReached):
        run("p3", "haiku")
    assert docs_review.spent(tmp_path / "llm-spend.jsonl") == 6.0
