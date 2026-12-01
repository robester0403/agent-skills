"""records/events.jsonl (one {"ts", "payload"} line per hook event) -> telemetry events -> episodes.

Real hook payloads: a Bash call that exits non-zero arrives as PostToolUseFailure with the exit
code and merged output in `error` ("Exit code 2\\n<output>"), not as PostToolUse. Both are mapped
onto the PostToolUse shape `telemetry.from_payload` reads; the failure's exit code is kept on the
event (telemetry reads `exit_code` when present). A success keeps the inferred code.
"""
import json
import re
from pathlib import Path

from skillloop import telemetry

_EXIT = re.compile(r"\AExit code (\d+)\n?")


def normalize(ts: str, payload: dict) -> dict | None:
    if payload.get("hook_event_name") != "PostToolUseFailure":
        return telemetry.from_payload(payload, ts)
    text = payload.get("error") or ""
    m = _EXIT.match(text)
    shaped = {**payload, "hook_event_name": "PostToolUse",
              "tool_response": {"stdout": "", "stderr": text[m.end():] if m else text}}
    ev = telemetry.from_payload(shaped, ts)
    if ev is not None and ev["event"] == "tool_call":
        ev["exit_code"] = int(m.group(1)) if m else 1
    return ev


def load_events(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        ev = normalize(rec["ts"], rec["payload"])
        if ev is not None:
            out.append(ev)
    return out


def episodes(events: list[dict], skill_ref: dict) -> list[dict]:
    return telemetry.assemble(events, skill_ref, tier=1)


def run_calls(events: list[dict]) -> list[dict]:
    """Every shell call of a run, in order, with its timestamp, raw command, output and exit code
    (inferred when the event carries none), whether or not an episode covers it."""
    rows = sorted((e for e in events if e["event"] == "tool_call" and e.get("command") is not None),
                  key=lambda e: e["ts"])
    return [{"ts": e["ts"], "command": e["command"], "stdout": e.get("stdout", ""), "stderr": e.get("stderr", ""),
             "exit_code": e["exit_code"] if "exit_code" in e
             else telemetry.classify(e.get("stdout", ""), e.get("stderr", ""))[1]} for e in rows]


def calls_of(events: list[dict], episode: dict) -> list[dict]:
    """The tool_call events that `assemble` attributed to `episode`, in order, with their raw
    command, stdout, stderr and exit code (inferred when the event carries none)."""
    sid = episode["session_id"]
    lo, hi = episode["started_at"], episode["ended_at"]
    rows = [e for e in events if e["event"] == "tool_call" and e["session_id"] == sid and lo <= e["ts"] <= hi]
    rows.sort(key=lambda e: e["ts"])
    out = []
    for e in rows:
        code = e["exit_code"] if "exit_code" in e else telemetry.classify(e.get("stdout", ""), e.get("stderr", ""))[1]
        out.append({"command": e.get("command", ""), "stdout": e.get("stdout", ""),
                    "stderr": e.get("stderr", ""), "exit_code": code})
    if len(out) != len(episode["tool_calls"]):
        raise ValueError(f"episode {episode['episode_id']}: {len(out)} events but "
                         f"{len(episode['tool_calls'])} tool calls")
    return out
