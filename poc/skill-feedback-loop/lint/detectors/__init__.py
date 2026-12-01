"""Detector table. One row per detector; each runs on a Snapshot and returns a Result."""
from . import cli_commands, esql_queries

DETECTORS = {d.name: d for d in (
    cli_commands.DETECTOR,
    esql_queries.DETECTOR,
)}
