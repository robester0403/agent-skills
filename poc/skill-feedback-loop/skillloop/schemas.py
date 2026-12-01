"""Boundary validation. The JSON Schemas in spec/schemas/ are authoritative."""
import json
from functools import lru_cache
from pathlib import Path

from jsonschema import Draft202012Validator
from referencing import Registry, Resource

SCHEMA_DIR = Path(__file__).resolve().parent.parent / "spec" / "schemas"
KINDS = ("episode", "score", "proposal", "gate_result", "version")


@lru_cache(maxsize=None)
def _raw() -> dict:
    return {p.name.removesuffix(".schema.json"): json.loads(p.read_text())
            for p in sorted(SCHEMA_DIR.glob("*.schema.json"))}


@lru_cache(maxsize=None)
def _registry() -> Registry:
    return Registry().with_resources(
        [(s["$id"], Resource.from_contents(s)) for s in _raw().values()])


def schema(name: str) -> dict:
    return _raw()[name]


@lru_cache(maxsize=None)
def _validator(name: str) -> Draft202012Validator:
    return Draft202012Validator(schema(name), registry=_registry(),
                                format_checker=Draft202012Validator.FORMAT_CHECKER)


def errors(record: dict) -> list[str]:
    """Violations of the record's own kind schema. Unknown kind is itself a violation."""
    kind = record.get("kind") if isinstance(record, dict) else None
    if kind not in KINDS:
        return [f"unknown record kind: {kind!r}"]
    return sorted(f"{'/'.join(map(str, e.path))}: {e.message}"[:300] for e in _validator(kind).iter_errors(record))


def charter_errors(charter: dict) -> list[str]:
    return sorted(e.message[:300] for e in _validator("charter").iter_errors(charter))


def validate(record: dict) -> None:
    errs = errors(record)
    if errs:
        raise ValueError(f"invalid {record.get('kind') if isinstance(record, dict) else '?'}: {errs[:3]}")
