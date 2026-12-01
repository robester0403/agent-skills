"""The docs reviewer's settings (frozen.toml), as sealed by hash before its blind test."""
from __future__ import annotations

import tomllib
from functools import lru_cache
from pathlib import Path

LINT = Path(__file__).resolve().parent
FROZEN = LINT / "frozen.toml"


@lru_cache(maxsize=None)
def load(path: Path = FROZEN) -> dict:
    return tomllib.loads(Path(path).read_text())
