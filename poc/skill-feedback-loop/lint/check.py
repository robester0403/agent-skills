"""Check a skill directory before it ships.

    python -m lint.check SKILL_DIR [--date YYYY-MM-DD] [--json]
    python -m lint.check SKILL_DIR --docs-review [--spend-cap-usd 1.0] [--model haiku]

By default only the two execution checks run, on every Markdown file in the skill:
  cli_commands   each `elastic ...` command against the pinned CLI's --help and --dry-run
  esql_queries   each ES|QL query against a local Elasticsearch (read-only, LIMIT 0)
They cost no model money and were the only static checks whose catches held up in the backtests.

--docs-review adds the docs reviewer: a model lists checkable claims, code retrieves the reference
docs as they stood on the date, and the model may flag a line only by quoting those docs word for
word. Its findings are labelled "unconfirmed until executed": in the evidence about half of them
held up when run. It stops starting model calls once recorded spend reaches --spend-cap-usd.

Exit code: 0 when nothing is flagged, 1 when something is.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import docs, docs_review
from .core import Cost, Snapshot, run_detector
from .detectors import DETECTORS
from .model import claude_runner

DEFAULT = ("cli_commands", "esql_queries")
EXECUTED = "checked by execution"
UNCONFIRMED = "unconfirmed until executed"


@dataclass(frozen=True)
class DocsReviewOptions:
    runner: Callable = claude_runner  # (prompt, model) -> (text, usd, raw)
    cap_usd: float = 1.0
    ledger: Path | None = None  # spend ledger and answer cache; a fresh temp dir when None
    model: str | None = None


def markdown_files(skill_dir: Path) -> list[str]:
    return sorted(p.relative_to(skill_dir).as_posix() for p in skill_dir.rglob("*.md")
                  if p.is_file() and not any(part.startswith(".") for part in p.relative_to(skill_dir).parts))


def _row(f, label: str) -> dict:
    return {"check": f.detector, "file": f.file, "line_start": f.line_start, "line_end": f.line_end,
            "message": f.message, "kind": f.kind, "label": label}


def check(skill_dir: Path, date: dt.date, detectors: tuple = DEFAULT, review: DocsReviewOptions | None = None) -> dict:
    """{"findings", "notes", "cost"} for every Markdown file of the skill, one file per snapshot."""
    files = markdown_files(skill_dir)
    texts = {f: (skill_dir / f).read_text() for f in files}
    cost, rows, notes = Cost(), [], []
    for name in detectors:
        det = DETECTORS[name]
        for f in files:
            r = run_detector(det, Snapshot({f: texts[f]}, date), cost)
            rows += [_row(x, EXECUTED) for x in r.findings]
            if r.status != "ok":
                notes.append(f"{name} {f}: {r.status} ({r.reason})")
    if review is not None:
        root = review.ledger or Path(tempfile.mkdtemp(prefix="docs-review-"))
        run = docs_review.guarded(review.runner, review.cap_usd, root=root)
        corpus = docs.corpus_for(date)
        for f in files:
            try:
                rv = docs_review.review(f, texts[f], date, corpus, model=review.model, runner=run)
            except docs_review.SpendCapReached as exc:
                notes.append(f"{docs_review.NAME}: spend cap reached ({exc}); stopped before {f}")
                break
            res = docs_review.as_result(rv, f, texts[f], cost)
            rows += [_row(x, UNCONFIRMED) for x in res.findings]
            if rv.skipped_reason:
                notes.append(f"{docs_review.NAME} {f}: {rv.skipped_reason}")
    return {"findings": rows, "notes": notes, "cost": cost.as_dict()}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="lint.check", description=__doc__.split("\n\n")[0])
    ap.add_argument("skill_dir", type=Path)
    ap.add_argument("--date", type=dt.date.fromisoformat, default=dt.date.today(),
                    help="the CLI release and docs current on this date are the reference (default today)")
    ap.add_argument("--detector", action="append", choices=sorted(DETECTORS),
                    help=f"run these checks instead of the default {', '.join(DEFAULT)}")
    ap.add_argument("--docs-review", action="store_true", help="also run the docs reviewer (spends model money)")
    ap.add_argument("--spend-cap-usd", type=float, default=1.0, help="docs reviewer stops starting calls at this spend")
    ap.add_argument("--model", help="model for the docs reviewer (default from frozen.toml)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    review = DocsReviewOptions(cap_usd=a.spend_cap_usd, model=a.model) if a.docs_review else None
    rep = check(a.skill_dir, a.date, tuple(a.detector or DEFAULT), review)
    if a.json:
        print(json.dumps(rep, indent=1))
    else:
        for r in rep["findings"]:
            print(f"{r['file']}:{r['line_start']}-{r['line_end']}  [{r['check']}, {r['label']}]  {r['message']}")
        for n in rep["notes"]:
            print(f"note: {n}")
        print(f"{len(rep['findings'])} flagged; model spend ${rep['cost']['model_usd']:.2f}")
    return 1 if rep["findings"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
