"""Arm docs_review: check a skill file's claims against the reference docs as they stood on its date.

Stage 1 (model): list checkable claims, each a line range with search terms.
Retrieval (code): BM25 over the date-matched doc chunks, top_k per claim, under a char budget.
Stage 2 (model): flag lines an excerpt contradicts, quoting the excerpt.

The model sees the skill file, its date and the retrieved docs. Never a history field. A finding is
accepted only if its quote is a verbatim substring (after whitespace normalisation) of the docs that
were sent, and its lines exist.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import threading
from dataclasses import dataclass, field
from typing import Callable

from . import config, docs, frozen
from .core import Cost, Finding, Result
from .model import claude_runner, norm, numbered, parse_findings

NAME = "docs_review"
MIN_QUOTE = 20
NO_DOCS = "no_docs"


@dataclass
class DocsReview:
    called: bool = False
    skipped_reason: str = ""
    refs: dict = field(default_factory=dict)
    claims: list = field(default_factory=list)  # stage-1 claims plus "retrieved" labels
    docs_sent: list = field(default_factory=list)
    truncated: bool = False
    prompts: list = field(default_factory=list)
    raw: list = field(default_factory=list)
    accepted: list = field(default_factory=list)
    rejected: list = field(default_factory=list)
    cost_usd: float = 0.0
    model: str = ""


# ---- spend ledger and response cache ------------------------------------------------------------

_lock = threading.Lock()


class SpendCapReached(RuntimeError):
    pass


def spent(ledger) -> float:
    if not ledger.exists():
        return 0.0
    return sum(json.loads(l)["usd"] for l in ledger.read_text().splitlines() if l.strip())


def guarded(runner: Callable, cap: float, root=None) -> Callable:
    """Wrap a runner: identical (model, prompt) pairs are answered from disk; every real call is recorded
    in a ledger, and no call starts once recorded spend reaches `cap`. The reported cost of a cached
    answer is the cost it had when made, so reports show what a fresh run costs."""
    root = root or config.cache_dir()
    cache, ledger = root / "llm", root / "llm-spend.jsonl"
    cache.mkdir(parents=True, exist_ok=True)

    def run(prompt: str, model: str):
        key = hashlib.sha256(f"{model}\0{prompt}".encode()).hexdigest()
        f = cache / f"{key}.json"
        if f.exists():
            j = json.loads(f.read_text())
            return j["text"], j["usd"], j["raw"]
        with _lock:
            if spent(ledger) >= cap:
                raise SpendCapReached(f"recorded model spend reached the ${cap} cap")
        text, usd, raw = runner(prompt, model)
        with _lock:
            with ledger.open("a") as fh:
                fh.write(json.dumps({"usd": usd, "model": model, "key": key[:16]}) + "\n")
        if text:
            f.write_text(json.dumps({"text": text, "usd": usd, "raw": raw}))
        return text, usd, raw

    return run


# ---- the two stages -----------------------------------------------------------------------------

def _claims(parsed: list, n_lines: int, cap: int) -> list:
    out = []
    for c in parsed:
        try:
            a, b = int(c.get("line_start")), int(c.get("line_end", c.get("line_start")))
        except (TypeError, ValueError):
            continue
        terms = [str(t) for t in c.get("search_terms") or [] if str(t).strip()]
        if 1 <= a <= b <= n_lines and terms:
            out.append({"line_start": a, "line_end": b, "claim": str(c.get("claim", ""))[:300], "search_terms": terms[:8]})
    return out[:cap]


def claim_query(claim: dict, lines: list, r: dict) -> dict:
    """{token: weight}: the stage-1 search terms, plus identifier tokens (with _ . - or digits) from the
    claim's own lines, which carry the exact names the docs would use."""
    q: dict = {}
    for t in docs.tokens(" ".join(claim["search_terms"])):
        q[t] = r["term_weight"]
    for t in docs.tokens("\n".join(lines[claim["line_start"] - 1: claim["line_end"]])):
        if any(ch in t for ch in "_.-0123456789") or len(t) >= 8:
            q.setdefault(t, r["line_weight"])
    return q


def retrieve(corpus: docs.Corpus, claims: list, r: dict, lines: list | None = None) -> tuple:
    """(docs text, labels sent, truncated). Each claim gets its top_k chunks; chunks are taken
    round-robin across claims (best first within a claim) until the char budget is spent."""
    ranked = []
    for c in claims:
        hits = docs.search(corpus, claim_query(c, lines or [], r), r["top_k"], r["min_score"])
        c["retrieved"] = [corpus.chunks[i].label for _, i in hits]
        ranked.append([i for _, i in hits])
    order, seen = [], set()
    for rank in range(r["top_k"]):
        for hits in ranked:
            if rank < len(hits) and hits[rank] not in seen:
                seen.add(hits[rank])
                order.append(hits[rank])
    parts, labels, used, trunc = [], [], 0, False
    for i in order:
        ch = corpus.chunks[i]
        piece = f"[D{len(parts) + 1} {ch.label}]\n{ch.text}\n"
        if used + len(piece) > r["docs_char_budget"]:
            trunc = True
            continue
        parts.append(piece)
        labels.append(ch.label)
        used += len(piece)
    sent = set(labels)
    for c in claims:
        c["retrieved"] = [l for l in c["retrieved"] if l in sent]
    return "\n".join(parts), labels, trunc


def verify(f: dict, docs_text: str, n_lines: int) -> str:
    """"" when accepted, else the reject reason."""
    try:
        a, b = int(f.get("line_start")), int(f.get("line_end", f.get("line_start")))
    except (TypeError, ValueError):
        return "bad_lines"
    if not (1 <= a <= b <= n_lines):
        return "lines_do_not_exist"
    q = norm(str(f.get("doc_quote", "")))
    if len(q) < MIN_QUOTE:
        return "no_quote"
    if q not in norm(docs_text):
        return "quote_not_in_docs"
    return ""


def review(path: str, text: str, date: dt.date, corpus: docs.Corpus, *, model: str | None = None,
           runner: Callable = claude_runner, cfg: dict | None = None) -> DocsReview:
    r = (cfg or frozen.load())["docs_review"]
    rv = DocsReview(model=model or r["model"], refs=dict(corpus.refs))
    if not corpus.available:
        rv.skipped_reason = "no reference docs available for the date"
        return rv
    body, n_lines = numbered(text, r["skill_max_lines"])
    tpl = (frozen.LINT / r["claims_prompt"]).read_text()
    p1 = tpl.format(date=date, path=path, numbered=body, max_claims=r["max_claims"])
    rv.called = True
    out1, usd1, raw1 = runner(p1, rv.model)
    rv.prompts.append(p1)
    rv.raw.append(raw1)
    rv.cost_usd += usd1
    rv.claims = _claims(parse_findings(out1), n_lines, r["max_claims"])
    if not rv.claims:
        rv.skipped_reason = "stage 1 listed no checkable claims"
        return rv
    docs_text, rv.docs_sent, rv.truncated = retrieve(corpus, rv.claims, r, text.split("\n"))
    if not docs_text:
        rv.skipped_reason = "no doc chunk matched any claim"
        return rv
    claims_txt = "\n".join(f"- lines {c['line_start']}-{c['line_end']}: {c['claim']}" for c in rv.claims)
    p2 = (frozen.LINT / r["review_prompt"]).read_text().format(
        date=date, path=path, numbered=body, claims=claims_txt, docs=docs_text, max_findings=r["max_findings"])
    out2, usd2, raw2 = runner(p2, rv.model)
    rv.prompts.append(p2)
    rv.raw.append(raw2)
    rv.cost_usd += usd2
    for f in parse_findings(out2):
        why = verify(f, docs_text, n_lines)
        (rv.rejected.append({**f, "reject_reason": why}) if why else rv.accepted.append(f))
    return rv


def as_result(rv: DocsReview, path: str, text: str, cost: Cost) -> Result:
    """Findings for the scorer. No docs for the date, or none for any claim: status no_reference. A file
    where stage 1 listed no claims stays ok, so its items score MISSED. Claims whose retrieval came back
    empty (and that no claim with docs overlaps) become `no_docs` notes, which the scorer reads as
    no reference for those lines."""
    cost.model_usd += rv.cost_usd
    if not rv.called:
        return Result(status="no_reference", reason=rv.skipped_reason, covered=[(path, 1, len(text.split("\n")))])
    res = Result(reason=f"{rv.model}; {rv.skipped_reason or 'reviewed'}", covered=[(path, 1, len(text.split("\n")))])
    with_docs = [(c["line_start"], c["line_end"]) for c in rv.claims if c.get("retrieved")]
    for c in rv.claims:
        if not c.get("retrieved") and not any(a <= c["line_end"] and c["line_start"] <= b for a, b in with_docs):
            res.notes.append({"kind": NO_DOCS, "line_start": c["line_start"], "line_end": c["line_end"]})
    if rv.claims and not rv.docs_sent:
        res.status = "no_reference"  # stage 1 found claims, the docs had nothing for any of them
    for f in rv.accepted:
        a, b = int(f["line_start"]), int(f.get("line_end", f["line_start"]))
        msg = f"{f.get('claim', '')} | docs: {norm(str(f.get('doc_quote', '')))[:240]} | {f.get('doc_ref', '')}"
        res.findings.append(Finding(NAME, path, a, b, "", msg, "doc_contradiction"))
    return res
