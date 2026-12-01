"""esql_queries: syntax-check ES|QL in a skill against the local Elasticsearch (read-only)."""
from __future__ import annotations

import base64
import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass

from .. import config, markdown
from ..core import Cost, Detector, Finding, Result, Snapshot

NAME = "esql_queries"
STARTER = re.compile(r"^(FROM|ROW|SHOW|TS)\b", re.I)
PLACEHOLDER = re.compile(r"<[A-Za-z_][^<>\s]{0,40}>")
WRITE = re.compile(r"(?:^|\|)\s*(INSERT|DELETE|UPDATE|UPSERT|MERGE|TRUNCATE|ALTER|CREATE)\b", re.I)
LABELLED_WRONG = re.compile(r"//.*\b(WRONG|INCORRECT|INVALID|BAD|FAILS?)\b|❌", re.I)
ERA_NOTE = "validated on local Elasticsearch 9.4.0; syntax from other eras may differ"
_cache: dict = {}


@dataclass(frozen=True)
class Query:
    line_start: int
    line_end: int
    text: str


def eligible(lang: str, lines) -> bool:
    """Blocks marked esql, or unmarked blocks that start with a source command and contain a pipe."""
    if lang == "esql":
        return True
    first = next((l.strip() for l in lines if l.strip() and not l.lstrip().startswith("//")), "")
    return lang in ("", "sql", "text", "txt") and bool(STARTER.match(first)) and any("|" in l for l in lines)


def extract(text: str) -> list:
    blocks, _ = markdown.split(text)
    out = []
    for b in blocks:
        if not eligible(b.lang, b.lines):
            continue
        cur: list = []

        def flush():
            while cur and not cur[-1][1].strip():
                cur.pop()
            if cur:
                out.append(Query(cur[0][0], cur[-1][0], "\n".join(l for _, l in cur)))
            cur.clear()

        for off, line in enumerate(b.lines):
            no = b.line_start + off
            if cur and STARTER.match(line):  # a new column-0 source command starts a new query
                flush()
            if cur or (line.strip() and not line.lstrip().startswith("//")):
                cur.append((no, line))
        flush()
    return out


def refuse_write(query: str):
    m = WRITE.search(query)
    return m.group(1).upper() if m else None


def prepare(query: str) -> str:
    q = PLACEHOLDER.sub("lint_placeholder", query).rstrip().rstrip(";")
    if STARTER.match(q.strip()) and q.strip().split()[0].upper() == "SHOW":
        return q
    return q + "\n| LIMIT 0"


def post(query: str, cost: Cost):
    """POST /_query. Returns (http_status, body dict) or (None, error string)."""
    if query in _cache:
        cost.cache_hits += 1
        return _cache[query]
    cost.es_queries += 1
    auth = base64.b64encode(f"elastic:{config.elastic_password()}".encode()).decode()
    req = urllib.request.Request(
        config.ES_URL + "/_query?format=json", data=json.dumps({"query": query}).encode(),
        headers={"Content-Type": "application/json", "Authorization": "Basic " + auth}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            res = (r.status, json.loads(r.read() or b"{}"))
    except urllib.error.HTTPError as e:
        try:
            res = (e.code, json.loads(e.read() or b"{}"))
        except ValueError:
            res = (e.code, {})
    except (urllib.error.URLError, OSError) as e:
        res = (None, str(e.reason if hasattr(e, "reason") else e))
    _cache[query] = res
    return res


def classify(status, body):
    """-> (kind, message). kinds: ok, syntax, needs_schema, error."""
    if status is None:
        return "unreachable", str(body)
    if status < 300:
        return "ok", ""
    err = body.get("error", {}) if isinstance(body, dict) else {}
    etype, reason = err.get("type", "unknown"), err.get("reason", "")
    if "Unknown query parameter" in reason:
        return "needs_schema", reason  # named parameters (?x) are supplied by the caller
    if etype == "parsing_exception":
        return "syntax", reason
    if etype == "index_not_found_exception" or (
        etype == "verification_exception" and re.search(r"Unknown (index|column|field|query parameter)", reason)
    ):
        return "needs_schema", reason
    return "error:" + etype, reason


def run(snap: Snapshot, cost: Cost) -> Result:
    res = Result(reason=ERA_NOTE)
    for path, text in sorted(snap.files.items()):
        for q in extract(text):
            res.covered.append((path, q.line_start, q.line_end))
            where = {"file": path, "line_start": q.line_start, "line_end": q.line_end}
            if "..." in q.text:
                res.notes.append({**where, "kind": "elided", "message": "query contains `...`, skipped"})
                continue
            first = next((l for l in q.text.split("\n") if l.strip() and not l.lstrip().startswith("//")), "")
            if not STARTER.match(first.strip()):
                res.notes.append({**where, "kind": "fragment", "message": "no source command; a fragment, skipped"})
                continue
            if LABELLED_WRONG.search(q.text):
                res.notes.append({**where, "kind": "labelled_wrong", "message": "block labels itself as a wrong example, skipped"})
                continue
            word = refuse_write(q.text)
            if word:
                res.notes.append({**where, "kind": "refused_write", "message": f"refused: write command {word}"})
                continue
            status, body = post(prepare(q.text), cost)
            kind, msg = classify(status, body)
            if kind == "unreachable":
                res.status, res.reason = "no_reference", "local Elasticsearch unreachable: " + msg
                return res
            if kind == "ok":
                continue
            if kind == "needs_schema":
                res.notes.append({**where, "kind": "needs_schema", "message": msg[:200]})
                continue
            label = "parsing_exception" if kind == "syntax" else kind.split(":", 1)[1]
            res.findings.append(Finding(NAME, path, q.line_start, q.line_end, q.text, f"ES 9.4.0 {label}: {msg[:300]}",
                                        "syntax" if kind == "syntax" else label))
    return res


DETECTOR = Detector(NAME, run, "local Elasticsearch 9.4.0 POST /_query with | LIMIT 0 (read-only)")
