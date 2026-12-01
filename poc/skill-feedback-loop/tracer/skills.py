"""Where a tracked skill lives and what identifies it: version, content hash and vocabulary."""
import os
import re
from pathlib import Path

from skillloop import hashing

from tracer import redact

_VERSION = re.compile(r"(?m)^\s*version:\s*['\"]?([\w.+-]+)")
MAX_FILE = 1_000_000


def skill_dir(name: str, payload: dict, cfg: dict, known: str | None = None) -> Path | None:
    entry = (cfg.get("skills") or {}).get(name) or {}
    cands = [known, entry.get("dir"), Path(payload.get("cwd") or ".") / ".claude" / "skills" / name,
             Path(os.path.expanduser("~")) / ".claude" / "skills" / name]
    return next((Path(c) for c in cands if c and (Path(c) / "SKILL.md").is_file()), None)


def vocabulary(root: Path) -> frozenset:
    out: set[str] = set()
    for p in root.rglob("*"):
        if not p.is_file() or any(part.startswith(".") for part in p.relative_to(root).parts):
            continue
        out |= redact.words(p.relative_to(root).as_posix())
        if p.stat().st_size <= MAX_FILE:
            out |= redact.words(p.read_text(errors="ignore"))
    return frozenset(out)


def info(name: str, payload: dict, cfg: dict, known: str | None = None) -> dict:
    d = skill_dir(name, payload, cfg, known)
    if d is None:
        return {"dir": None, "version": None, "hash": None, "vocab": frozenset()}
    m = _VERSION.search((d / "SKILL.md").read_text(errors="ignore")[:4000])
    return {"dir": str(d), "version": m.group(1) if m else None, "hash": hashing.content_hash(d), "vocab": vocabulary(d)}
