"""Tracer NDJSON -> the loop's raw event log (`{"ts", "payload"}` lines, as `pilot/assets/record.py`
writes them), so `pilot.capture.load_events`, `skillloop.telemetry.assemble`, `evaluation.evaluate`
and `evaluation.detect` and the propose evidence builder (`pilot.proposer.evidence_for`) run on it
unchanged.

A call that carries its raw command (L2) becomes one hook payload, as it was captured. Otherwise
each recorded invocation becomes its own payload whose command is just that invocation: the
program path and its flags, or `request -X METHOD "$HOST_URL/path"` for an endpoint. An L1 call's
shaped text rides along as a heredoc body, which the scorer's tokenizer skips and the proposer
reads. Its `$VARIABLE`s and URLs are written `<NAME>` so the scorer reads no endpoint from it. A failed invocation gets its status text, rebuilt from what the level kept and checked to
classify as the class the tracer recorded.
"""
import json
import re
from pathlib import Path

from skillloop import telemetry

_ENDPOINT = re.compile(r"\A([A-Z]+) (/.*)\Z")
DELIM = "__TRACE_SHAPE__"
UNTRACKED = "untracked-skill"
# The scorer finds endpoints anywhere in a command, heredoc bodies included, so the shaped text's
# URL forms are written as <NAME> before they ride along.
_URLISH = re.compile(r"\$\{?([A-Za-z_]\w*)\}?|\bhttps?://([^\s/\"'`]+)")
CANONICAL = {"usage": "usage: {key}", "rejected": '{{"status": 400, "error": "rejected"}}',
             "outcome": '{{"status": 404, "error": "outcome"}}', None: "failed"}


def _render_command(inv: dict, shaped: str | None) -> str:
    m = _ENDPOINT.match(inv["key"])
    cmd = f'request -X {m.group(1)} "$HOST_URL{m.group(2)}"' if m else " ".join([inv["key"], *inv.get("flags", [])])
    if shaped:
        shaped = _URLISH.sub(lambda m: f"<{m.group(1) or m.group(2)}>", shaped)
        cmd += f" <<'{DELIM}'\n{shaped}\n{DELIM}"
    return cmd


def _render_error(inv: dict, ev: dict) -> str:
    err = ev.get("error")
    if isinstance(err, str):
        text = err
    elif isinstance(err, dict):
        text = json.dumps({"status": err.get("status"), "error": {"type": err.get("type")}, "names": err.get("names"),
                           **({"message": err["message"]} if "message" in err else {})})
    else:
        text = ""
    if inv["class"] == "usage":
        text = f"usage: {inv['key']}\n{text}"
    if telemetry.classify("", text)[0] != inv["class"]:
        text = CANONICAL[inv["class"]].format(key=inv["key"]) + "\n" + text
    return text


def _payload(sid: str, command: str, failed: bool, exit_code: int, text: str) -> dict:
    p = {"session_id": sid, "tool_name": "Bash", "tool_input": {"command": command}}
    if failed:
        return {**p, "hook_event_name": "PostToolUseFailure", "error": f"Exit code {exit_code or 1}\n{text}"}
    return {**p, "hook_event_name": "PostToolUse", "tool_response": {"stdout": "", "stderr": ""}}


def records(events: list[dict]) -> list[dict]:
    out = []
    for ev in events:
        sid, ts = ev["session"], ev["ts"]
        kind = ev["type"]
        if kind == "skill_load":
            out.append({"ts": ts, "payload": {"hook_event_name": "PostToolUse", "tool_name": "Skill", "session_id": sid,
                                              "tool_input": {"skill": ev["skill"]}, "tool_response": {}}})
        elif kind == "end" and ev["reason"] == "stop":
            out.append({"ts": ts, "payload": {"hook_event_name": "Stop", "session_id": sid}})
        elif kind == "end" and ev["reason"] == "other_skill":
            out.append({"ts": ts, "payload": {"hook_event_name": "PostToolUse", "tool_name": "Skill", "session_id": sid,
                                              "tool_input": {"skill": UNTRACKED}, "tool_response": {}}})
        elif kind == "call" and ev["level"] == "L2" and "command" in ev:
            failed = ev["exit"] != 0
            out.append({"ts": ts, "payload": _payload(sid, ev["command"], failed, ev["exit"], ev.get("error") or "")})
        elif kind == "call":
            shaped = ev.get("command")
            for inv in ev["invocations"]:
                out.append({"ts": ts, "payload": _payload(sid, _render_command(inv, shaped), inv["failed"], ev["exit"],
                                                          _render_error(inv, ev) if inv["failed"] else "")})
    return out


def read(path: Path) -> list[dict]:
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


def write_records(events: list[dict], path: Path) -> None:
    Path(path).write_text("".join(json.dumps(r) + "\n" for r in records(events)))
