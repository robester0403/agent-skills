"""Reference docs as they stood on a date, chunked and searchable.

Each source is a read-only partial clone of a public Elastic repo (made by `scripts`, outside this
package). For a date, a source resolves to its last commit on or before that date on the default
branch; never a later one. A source with no such commit (or no clone) is recorded as unavailable and
contributes nothing: no current docs stand in for it.

Only git plumbing runs against the clones (rev-list, checkout of sparse paths to batch-fetch blobs,
ls-tree, cat-file). Their contents are read as text and never executed.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import re
import subprocess
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from . import config, frozen

GIT = ["git", "-c", "core.hooksPath=/dev/null", "-c", "protocol.file.allow=never", "-c", "core.fsmonitor=false"]
HEADING = re.compile(r"^(#{1,6})\s+(.*)")
TOKEN = re.compile(r"[a-z0-9_]+(?:[.\-][a-z0-9_]+)*")


@dataclass(frozen=True)
class Chunk:
    source: str
    path: str
    ref: str  # commit sha (10 chars)
    heading: str
    text: str

    @property
    def label(self) -> str:
        return f"{self.source}@{self.ref}:{self.path}" + (f"#{self.heading}" if self.heading else "")


@dataclass
class Corpus:
    date: dt.date
    refs: dict = field(default_factory=dict)  # source -> sha | "unavailable: reason"
    chunks: list = field(default_factory=list)
    _index: dict = field(default_factory=dict, repr=False)  # token -> [(chunk idx, tf)]
    _lens: list = field(default_factory=list, repr=False)

    @property
    def available(self) -> bool:
        return bool(self.chunks)


def tokens(text: str) -> list:
    """Lowercase identifier-ish tokens. A dotted or hyphenated name also yields its parts."""
    out = []
    for t in TOKEN.findall(text.lower()):
        out.append(t)
        if "." in t or "-" in t:
            out += [p for p in re.split(r"[.\-]", t) if p]
    return out


# ---- chunking --------------------------------------------------------------------------------

def _pieces(text: str, limit: int) -> list:
    """Split on blank lines into runs of at most `limit` chars; an over-long paragraph is cut on lines."""
    out, cur = [], ""
    for para in re.split(r"\n\s*\n", text):
        if len(para) > limit:
            lines = para.split("\n")
            para_parts, buf = [], ""
            for ln in lines:
                if buf and len(buf) + len(ln) + 1 > limit:
                    para_parts.append(buf)
                    buf = ""
                buf = f"{buf}\n{ln}" if buf else ln[:limit]
            para_parts.append(buf)
        else:
            para_parts = [para]
        for p in para_parts:
            if cur and len(cur) + len(p) + 2 > limit:
                out.append(cur)
                cur = ""
            cur = f"{cur}\n\n{p}" if cur else p
    if cur.strip():
        out.append(cur)
    return [o for o in out if o.strip()]


def chunk_file(path: str, text: str, limit: int) -> list:
    """[(heading, text)]. Markdown splits on headings (heading line kept in the chunk); others on size."""
    if not path.endswith(".md"):
        return [("", p) for p in _pieces(text, limit)]
    sections, head, buf = [], "", []
    for line in text.split("\n"):
        m = HEADING.match(line)
        if m:
            if "\n".join(buf).strip():
                sections.append((head, "\n".join(buf)))
            head, buf = m.group(2).strip()[:80], [line]
        else:
            buf.append(line)
    if "\n".join(buf).strip():
        sections.append((head, "\n".join(buf)))
    return [(h, p) for h, body in sections for p in _pieces(body, limit)]


# ---- snapshots ----------------------------------------------------------------------------------

def _git(repo: Path, *args, inp: bytes | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([*GIT, "-C", str(repo), *args], capture_output=True, input=inp, timeout=1800)


def commit_on_or_before(repo: Path, date: dt.date):
    # --branches, not HEAD: HEAD is detached wherever the last materialised date left it (the clones are
    # single-branch, so this is the default branch). --first-parent: elastic/elasticsearch main merges an
    # unrelated history whose commits carry no docs/ and must never stand in for the main line.
    p = _git(repo, "rev-list", "-1", "--first-parent", f"--before={date}T23:59:59Z", "--branches")
    sha = p.stdout.decode().strip()
    if p.returncode != 0 or not sha:
        return None
    # the clone is shallow: a commit at the shallow boundary may stand for older history we lack
    shallow = (repo / ".git" / "shallow")
    if shallow.exists() and sha in shallow.read_text().split():
        return None
    return sha


def _files_at(repo: Path, sha: str, prefixes: list, exts: list) -> list:
    """[(path, blob)] under prefixes with the given extensions, at sha. Checks out sparse paths first so
    missing blobs arrive in one batch (a partial clone would otherwise fetch them one by one)."""
    _git(repo, "checkout", "--quiet", "--detach", "--force", sha)
    p = _git(repo, "ls-tree", "-r", sha, "--", *prefixes)
    out = []
    for line in p.stdout.decode().splitlines():
        meta, path = line.split("\t", 1)
        _, kind, blob = meta.split()
        if kind == "blob" and path.endswith(tuple(exts)):
            out.append((path, blob))
    return out


def _blob_chunks(repo: Path, wanted: list, limit: int) -> dict:
    """{blob: [(heading, text)]}, cached on disk per blob."""
    cache = config.cache_dir() / "docs-chunks" / f"{limit}"
    cache.mkdir(parents=True, exist_ok=True)
    out, missing = {}, []
    for path, blob in wanted:
        f = cache / blob
        if f.exists():
            out[blob] = json.loads(f.read_text())
        else:
            missing.append((path, blob))
    if missing:
        data = _git(repo, "cat-file", "--batch", inp="".join(b + "\n" for _, b in missing).encode()).stdout
        pos = 0
        for path, blob in missing:
            nl = data.index(b"\n", pos)
            header = data[pos:nl].decode().split()
            if len(header) < 3 or header[1] == "missing":
                pos = nl + 1
                continue
            size = int(header[2])
            text = data[nl + 1: nl + 1 + size].decode("utf-8", "replace")
            pos = nl + 1 + size + 1
            ch = chunk_file(path, text, limit)
            (cache / blob).write_text(json.dumps(ch))
            out[blob] = ch
    return out


def build(date: dt.date, cfg: dict | None = None) -> Corpus:
    cfg = (cfg or frozen.load())["docs_review"]
    c = Corpus(date)
    for name, spec in cfg["sources"].items():
        repo = config.DOCS_CLONES / name
        if not (repo / ".git").exists():
            c.refs[name] = "unavailable: no clone"
            continue
        sha = commit_on_or_before(repo, date)
        if sha is None:
            c.refs[name] = f"unavailable: no commit on or before {date} in the clone"
            continue
        files = _files_at(repo, sha, spec["paths"], spec["exts"])
        chunks = _blob_chunks(repo, files, cfg["chunk_chars"])
        n0 = len(c.chunks)
        for path, blob in files:
            for head, text in chunks.get(blob, []):
                c.chunks.append(Chunk(name, path, sha[:10], head, text))
        c.refs[name] = sha if len(c.chunks) > n0 else "unavailable: no files under the configured paths"
    _index(c)
    return c


@lru_cache(maxsize=4)
def corpus_for(date: dt.date) -> Corpus:
    return build(date)


def _index(c: Corpus):
    inv = defaultdict(list)
    for i, ch in enumerate(c.chunks):
        tf = Counter(tokens(ch.text + " " + ch.heading + " " + ch.path))
        c._lens.append(sum(tf.values()))
        for t, n in tf.items():
            inv[t].append((i, n))
    c._index = dict(inv)


def search(c: Corpus, query, k: int, min_score: float) -> list:
    """BM25 over chunks. `query` is a token list or a {token: weight} mapping.
    [(score, chunk index)] best first, ties broken by index (deterministic)."""
    if not c.chunks:
        return []
    weights = query if isinstance(query, dict) else dict.fromkeys(query, 1.0)
    n, avg = len(c.chunks), sum(c._lens) / len(c._lens)
    scores: dict = defaultdict(float)
    for t, w in weights.items():
        post = c._index.get(t)
        if not post:
            continue
        idf = math.log(1 + (n - len(post) + 0.5) / (len(post) + 0.5))
        for i, tf in post:
            scores[i] += w * idf * tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * c._lens[i] / avg))
    best = sorted(((s, i) for i, s in scores.items() if s >= min_score), key=lambda x: (-x[0], x[1]))
    return best[:k]
