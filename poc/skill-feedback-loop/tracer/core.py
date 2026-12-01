"""The tracer's state machine: one hook payload in, zero or more trace events out. Pure; the hook
(`tracer.hook`) does the reading and writing.

Per session it mirrors the loop's episode rule (`skillloop.telemetry.assemble`): an episode opens
when a tracked skill loads and closes at the next skill load of any skill, a Stop, or 30 minutes
of quiet. Outside an episode nothing is recorded. Inside one, only Bash calls are looked at, and
of each call only the invocations the scorer would see (`skillloop.evaluation.invocations`, run
here on the full text before redaction). An invocation is recorded when it is:

  first     the first of its key (program path or `METHOD /path`) in the episode: key only
  failed    any failed invocation, and every non-local invocation of a call that exited non-zero
            (the scorer may blame none of them): key, status class and, at L1+, the call's text
  recovery  the next accepted invocation of a key that failed: key and, at L1+, the call's text

Trace events (one NDJSON line each), at every level:
  {"v": 1, "type": "skill_load", "ts", "session", "level", "skill", "version", "hash"}
  {"v": 1, "type": "call", "ts", "session", "level", "skill", "hash", "exit", "class", "status",
   "invocations": [{"key", "failed", "class", "first", "flags"?}], "command"?, "error"?}
  {"v": 1, "type": "end", "ts", "session", "level", "reason": "stop" | "other_skill" | "idle"}
"""
import hashlib
import os
import re
from datetime import datetime

from skillloop import evaluation, telemetry

from tracer import redact

IDLE_SECONDS = telemetry.IDLE_SECONDS
_EXIT = re.compile(r"\AExit code (\d+)\n?")
_ENDPOINT = re.compile(r"\A([A-Z]+) (/.*)\Z")
SENDERS = frozenset({"curl", "node", "python", "python3", "bash", "sh", "npx", "uv", "wget", "http", "elastic"})


def session_ref(session_id: str | None) -> str:
    return hashlib.sha256((session_id or "").encode()).hexdigest()[:16]


def norm_key(key: str, vocab: frozenset) -> str:
    """A key with every word the skill does not use replaced: path segments become {name} unless
    they are API words (`_search`), ids ({id}) or skill words; program words become `x` unless the
    program is a known sender or the word is made only of skill words (`scripts/x.js`)."""
    m = _ENDPOINT.match(key)
    if m:
        segs = [s if (not s or s.startswith("_") or s == "{id}" or s in vocab) else "{name}"
                for s in m.group(2).split("/")]
        return f"{m.group(1)} {'/'.join(segs)}"
    out = []
    for i, w in enumerate(key.split()):
        sender = i == 0 and os.path.basename(w) in SENDERS | evaluation.LOCAL_PROGRAMS
        parts = redact.words(w)
        out.append(w if sender or (parts and parts <= vocab) else "x")
    return " ".join(out)


def is_local(key: str) -> bool:
    return not _ENDPOINT.match(key) and os.path.basename(key.split()[0]) in evaluation.LOCAL_PROGRAMS


def _call_view(payload: dict) -> dict | None:
    """The scorer's view of one Bash call (`telemetry._finish`, tier 1), from the raw payload."""
    cmd = (payload.get("tool_input") or {}).get("command")
    if not isinstance(cmd, str):
        return None
    if payload.get("hook_event_name") == "PostToolUseFailure":
        text = payload.get("error") or ""
        m = _EXIT.match(text)
        stdout, stderr, exit_code = "", text[m.end():] if m else text, int(m.group(1)) if m else 1
    else:
        resp = payload.get("tool_response") or {}
        stdout = resp.get("stdout") if isinstance(resp.get("stdout"), str) else ""
        stderr = resp.get("stderr") if isinstance(resp.get("stderr"), str) else ""
        exit_code = None
    cls, inferred = telemetry.classify(stdout, stderr)
    exit_code = inferred if exit_code is None else exit_code
    call = {"tool": "Bash", "command": cmd, "exit_code": exit_code, "output": f"{stderr}\n{stdout}".strip()}
    if cls and exit_code != 0:
        call["error_class"] = cls
    if exit_code != 0:
        names = telemetry.error_names(stdout, stderr)
        if names["programs"] or names["flags"]:
            call["error_names"] = names
    return call


def shape_call(level: str, raw: dict, vocab: frozenset) -> dict:
    """The level's view of one recorded call. `raw`: command, output, exit, class, status and the
    recorded invocations (key, flags, failed, class, first, recovery)."""
    invs = []
    for inv in raw["invocations"]:
        row = {"key": inv["key"] if level == "L2" else norm_key(inv["key"], vocab),
               "failed": inv["failed"], "class": inv["class"], "first": inv["first"]}
        if level != "L0":
            row["flags"] = inv["flags"]
        invs.append(row)
    ev = {"exit": raw["exit"], "class": raw["class"], "status": raw["status"], "invocations": invs}
    texty = raw["exit"] != 0 or any(i.get("recovery") for i in raw["invocations"])
    if level != "L0" and texty:
        keep = frozenset(w for i in invs for w in redact.words(i["key"]))
        ev["command"] = redact.command_at(level, raw["command"], vocab=vocab, keep=keep)
        if raw["exit"] != 0:
            ev["error"] = redact.error_at(level, raw["output"], vocab=vocab)
    return ev


def _gap(a: str, b: str) -> float:
    return (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds()


def observe(payload: dict, ts: str, state: dict, cfg: dict, skill_info) -> tuple[list[dict], dict]:
    """(events, new state) for one hook payload. `cfg`: {"level", "skills": [names]}.
    `skill_info(name, payload, dir=None)` -> {"dir", "version", "hash", "vocab"} for a tracked skill;
    `dir`, when given, is where it was found at load time."""
    level = cfg["level"]
    name, tool = payload.get("hook_event_name"), payload.get("tool_name")
    base = {"v": 1, "ts": ts, "session": session_ref(payload.get("session_id")), "level": level}
    events = []
    st = dict(state)
    if st.get("active") and st.get("last") and _gap(st["last"], ts) > IDLE_SECONDS:
        events.append({**base, "ts": st["last"], "type": "end", "reason": "idle"})
        st = {}
    loaded = None
    if name == "PostToolUse" and tool == "Skill":
        loaded = (payload.get("tool_input") or {}).get("skill")
    elif name == "UserPromptExpansion" and payload.get("expansion_type") == "slash_command":
        loaded = payload.get("command_name")
    if loaded is not None:
        if loaded in cfg["skills"]:
            info = skill_info(loaded, payload)
            events.append({**base, "type": "skill_load", "skill": loaded, "version": info.get("version"),
                           "hash": info.get("hash")})
            return events, {"active": loaded, "dir": info.get("dir"), "hash": info.get("hash"), "seen": [],
                            "pending": [], "last": ts}
        if st.get("active"):
            events.append({**base, "type": "end", "reason": "other_skill"})
        return events, {}
    if name == "Stop":
        if st.get("active"):
            events.append({**base, "type": "end", "reason": "stop"})
        return events, {}
    if not st.get("active") or name not in ("PostToolUse", "PostToolUseFailure") or tool != "Bash":
        return events, st
    call = _call_view(payload)
    st["last"] = ts
    if call is None:
        return events, st
    seen, pending = set(st["seen"]), set(st["pending"])
    recorded = []
    for inv in evaluation.invocations(call):
        key = inv["instruction"]
        first = key not in seen
        seen.add(key)
        recovery = not inv["failed"] and key in pending
        if inv["failed"]:
            pending.add(key)
        elif recovery:
            pending.discard(key)
        if first or inv["failed"] or recovery or (call["exit_code"] != 0 and not is_local(key)):
            recorded.append({"key": key, "flags": sorted(inv["flags"]), "failed": inv["failed"],
                             "class": inv["error_class"], "first": first, "recovery": recovery})
    st["seen"], st["pending"] = sorted(seen), sorted(pending)
    if recorded:
        status = redact.summary(call["output"])["status"] if call["exit_code"] != 0 else None
        raw = {"command": call["command"], "output": call["output"], "exit": call["exit_code"],
               "class": call.get("error_class"), "status": status, "invocations": recorded}
        # The dir found at load time: the agent may have cd'd away since, and the payload's cwd with it.
        vocab = (frozenset() if level == "L2"
                 else frozenset(skill_info(st["active"], payload, st.get("dir")).get("vocab") or ()))
        events.append({**base, "type": "call", "skill": st["active"], "hash": st.get("hash"),
                       **shape_call(level, raw, vocab)})
    return events, st
