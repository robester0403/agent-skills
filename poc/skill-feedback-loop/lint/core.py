"""Shared types. Detectors receive a Snapshot (skill files + a date) and nothing else."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Callable


@dataclass(frozen=True)
class Snapshot:
    """The only input a detector may see: file texts and the date the skill was current."""

    files: dict
    date: dt.date

    def __post_init__(self):
        if not isinstance(self.date, dt.date):
            raise TypeError("Snapshot.date must be datetime.date")
        if not isinstance(self.files, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in self.files.items()
        ):
            raise TypeError("Snapshot.files must be dict[str, str]")


@dataclass(frozen=True)
class Finding:
    detector: str
    file: str
    line_start: int
    line_end: int
    text: str
    message: str
    kind: str = ""

    def as_dict(self):
        return dict(self.__dict__)


@dataclass
class Result:
    """status: ok | no_reference. covered: (file, line_start, line_end) ranges examined.

    notes hold non-finding observations (e.g. ES|QL needs_schema), each with a line range.
    """

    status: str = "ok"
    findings: list = field(default_factory=list)
    covered: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    reason: str = ""


@dataclass
class Cost:
    cli_installs: int = 0
    cli_help_calls: int = 0
    cli_dry_runs: int = 0
    es_queries: int = 0
    spec_downloads: int = 0
    cache_hits: int = 0
    model_usd: float = 0.0

    def as_dict(self):
        return dict(self.__dict__)

    def add(self, other: "Cost"):
        for k, v in other.__dict__.items():
            setattr(self, k, getattr(self, k) + v)


@dataclass(frozen=True)
class Detector:
    name: str
    run: Callable  # (Snapshot, Cost) -> Result
    reference: str  # what it is checked against, shown in reports


def run_detector(det: Detector, snap: Snapshot, cost: Cost) -> Result:
    if type(snap) is not Snapshot:
        raise TypeError(f"detectors accept only Snapshot, got {type(snap).__name__}")
    return det.run(snap, cost)
