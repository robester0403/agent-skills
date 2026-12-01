"""Episode assembly and capture.

Normalised event shapes `assemble` reads (`from_payload` builds them from real hook payloads,
whose names are in harness/README.md: PostToolUse tool_name, tool_input, tool_response.stdout and
.stderr, duration_ms; Stop):
  {"event": "skill_load",  "ts", "session_id", "skill", "args"?}
  {"event": "tool_call",   "ts", "session_id", "tool", "command"?, "duration_ms", "output"?,
                           "stdout"?, "stderr"?, "exit_code"?, "error_class"?}
  {"event": "session_end", "ts", "session_id"}
Real payloads carry no exit code and no timestamp. `exit_code` and `error_class` are read from the
event when present, otherwise inferred from stdout and stderr by `classify`. A failed tier 1 call
also keeps `error_names`, the program paths and flags its text names (`error_names`), so the
evaluator can tell which invocation of a compound command failed; the text itself is not kept.
"""
import hashlib
import queue
import re
import threading
from datetime import datetime

IDLE_SECONDS = 1800
TIER0_TOOL_CALL_FIELDS = ("seq", "tool", "exit_code", "error_class", "duration_ms")


# One row per kind of failed call: (error_class, pattern over stderr + stdout, inferred exit code).
# First match wins. "usage" means the CLI rejected the invocation itself (bad flag, missing
# argument, unknown command), so the instruction text is at fault. "outcome" means the CLI ran and
# the cluster said no (an error body), so the cluster state is at fault; `classify` refines some of
# these to "rejected" (see REJECTED below). Patterns are deliberately
# generic (argparse, click, cobra, clap, yargs wordings), not one exact message.
FAILURE_CLASSES = (
    ("usage", re.compile(
        r"(?im)^usage:|unrecognized arguments|unknown (?:flag|option|argument|command|shorthand)"
        r"|unexpected argument|no such option|invalid choice|arguments are required"
        r"|missing required|required (?:flag|option|argument)"), 2),
    ("outcome", re.compile(r'(?i)"error"\s*:|_exception\b|^error:', re.M), 1),
)


# "rejected" refines "outcome": the server refused the request's own content (a 4xx that means "bad
# request", or a parse/validation exception), so the text the agent sent is at fault, not the cluster.
# A not-found, auth, conflict or already-exists marker anywhere in the text keeps it "outcome": the
# request may have been right for a cluster in another state (E3's index_not_found rule). An unknown
# column or index in ES|QL is that kind of not-found. The refinement only renames an outcome, so
# exit codes inferred from text are the same as before it.
REJECTED = re.compile(
    r"""(?i)["'](?:statusCode|status|status_code)["']\s*:\s*(?:400|405|406|413|415|422)\b"""
    r"|\b(?:parsing_exception|verification_exception|x_content_parse_exception|illegal_argument_exception"
    r"|action_request_validation_exception)\b")
STATE = re.compile(
    r"""(?i)["'](?:statusCode|status|status_code)["']\s*:\s*(?:401|403|404|409)\b"""
    r"|index_not_found|resource_already_exists|version_conflict|security_exception|no such index"
    r"|Unknown (?:index|column)\b")


def classify(stdout: str, stderr: str) -> tuple[str | None, int]:
    """(error_class, exit_code) inferred from a call's output; (None, 0) when nothing failed."""
    text = f"{stderr or ''}\n{stdout or ''}"
    for error_class, pattern, code in FAILURE_CLASSES:
        if pattern.search(text):
            if error_class == "outcome" and REJECTED.search(text) and not STATE.search(text):
                return "rejected", code
            return error_class, code
    return None, 0


# What a parser's error text names, in argparse, click, cobra, clap and BSD wordings: the program
# path ("usage: elastic es bulk [-h] ...", "elastic: error: ...", "cat: illegal option -- A",
# "Try 'elastic es bulk --help'") and the flags it rejected ("unrecognized arguments: --input-file x",
# "unknown flag: --input-file", "No such option: --input-file", "illegal option -- A").
_USAGE_LINE = re.compile(r"(?im)^[ \t]*usage:[ \t]*(.*)$\n?(?:[ \t]*(\S.*))?")
_PROG_COLON = re.compile(r"(?im)^([\w./-]+(?: [\w./-]+)*): (?:error\b|illegal option|invalid option|unrecognized option"
                         r"|unknown option)")
_TRY_HELP = re.compile(r"(?i)\btry '([^']+?) (?:-h|--help)'")
_REJECTED = re.compile(r"(?i)(?:unrecognized arguments?|unknown (?:shorthand )?flag|unknown option|no such option"
                       r"|unexpected argument|illegal option|invalid option)[: ]*(.*)")
_FLAG = re.compile(r"(?<![\w-])(--?[A-Za-z][\w-]*)")
_BSD_OPT = re.compile(r"(?i)(?:illegal|invalid) option -- '?(\w)")


def _program_words(text: str) -> str:
    """Leading words of a usage synopsis: up to the first [opt], <arg>, -flag, {choice} or ARG."""
    words = []
    for w in text.split():
        if w[0] in "[<{(-" or (w.isupper() and len(w) > 1):
            break
        words.append(w)
    return " ".join(words)


def error_names(stdout: str, stderr: str) -> dict:
    """{"programs": [...], "flags": [...]} that a failed call's text names; empty lists when none.
    Wording-bound like FAILURE_CLASSES, and read only to tell apart invocations in one call."""
    text = f"{stderr or ''}\n{stdout or ''}"
    programs = []
    for m in _USAGE_LINE.finditer(text):
        programs.append(_program_words(m.group(1) if m.group(1).strip() else (m.group(2) or "")))
    programs += [m.group(1) for m in _PROG_COLON.finditer(text)] + [m.group(1) for m in _TRY_HELP.finditer(text)]
    flags = []
    for m in _REJECTED.finditer(text):
        flags += _FLAG.findall(m.group(1))
    flags += ["-" + c for c in _BSD_OPT.findall(text)]
    return {"programs": sorted({p for p in programs if p}), "flags": sorted(set(flags))}


def from_payload(payload: dict, ts: str) -> dict | None:
    """One real hook payload to one normalised event; None for payloads that carry no episode fact.
    `ts` is supplied by the capture side because payloads carry no timestamp."""
    name, sid = payload.get("hook_event_name"), payload.get("session_id")
    if name == "Stop":
        return {"event": "session_end", "ts": ts, "session_id": sid}
    if name != "PostToolUse":
        return None
    tool_in, tool_out = payload.get("tool_input") or {}, payload.get("tool_response") or {}
    if payload.get("tool_name") == "Skill":
        ev = {"event": "skill_load", "ts": ts, "session_id": sid, "skill": tool_in.get("skill")}
        if tool_in.get("args") is not None:
            ev["args"] = tool_in["args"]
        return ev
    ev = {"event": "tool_call", "ts": ts, "session_id": sid, "tool": payload.get("tool_name"),
          "duration_ms": payload.get("duration_ms", 0)}
    if tool_in.get("command") is not None:
        ev["command"] = tool_in["command"]
    for field in ("stdout", "stderr"):
        if isinstance(tool_out.get(field), str):
            ev[field] = tool_out[field]
    return ev


def _t(ts: str) -> datetime:
    return datetime.fromisoformat(ts)


def _finish(cur: dict, end_reason: str, ended_at: str, tier: int, skill: dict) -> dict:
    calls = []
    for i, ev in enumerate(cur["calls"]):
        error_class, inferred = classify(ev.get("stdout", ""), ev.get("stderr", ""))
        call = {"seq": i, "tool": ev["tool"], "exit_code": ev.get("exit_code", inferred),
                "duration_ms": ev.get("duration_ms", 0)}
        error_class = ev.get("error_class") or error_class
        if error_class and call["exit_code"] != 0:
            call["error_class"] = error_class
        if tier == 1 and ev.get("command") is not None:
            call["command"] = ev["command"]
            names = error_names(ev.get("stdout", ""), ev.get("stderr", ""))
            if call["exit_code"] != 0 and (names["programs"] or names["flags"]):
                call["error_names"] = names
        calls.append(call)
    if end_reason == "idle":
        status = "abandoned"
    elif calls and calls[-1]["exit_code"] != 0:
        status = "error"
    else:
        status = "ok"
    start = cur["start"]
    key = f"{start['session_id']}|{start['ts']}|{skill['name']}|{skill['content_hash']}"
    ep = {"kind": "episode", "episode_id": hashlib.sha256(key.encode()).hexdigest()[:16],
          "skill": dict(skill), "tier": tier, "runtime": start.get("runtime", "claude-code"),
          "started_at": start["ts"], "ended_at": ended_at, "end_reason": end_reason,
          "status": status, "tool_calls": calls}
    if tier == 1:
        ep["session_id"] = start["session_id"]
        if start.get("args") is not None:
            ep["args"] = start["args"]
        outputs = [e["output"] for e in cur["calls"] if e.get("output") is not None]
        if outputs:
            ep["output"] = outputs[-1]
    return ep


def assemble(hook_events: list[dict], skill: dict, tier: int, *,
             idle_seconds: int = IDLE_SECONDS, now: str | None = None) -> list[dict]:
    """The episode boundary rule lives here and nowhere else.

    Per session, in timestamp order (ties keep input order):
      start    a skill_load whose skill name is `skill["name"]`
      end      the first of: the next skill_load of ANY skill (including a reload of this one),
               a session_end, or a gap of more than `idle_seconds` after the previous event
      ended_at the boundary event's ts for next_skill and session_end; the last event inside the
               episode for idle
      calls    every tool_call between start and end, in order; calls outside any episode are not
               attributed to anything
      open     an episode with no end yet is not emitted, unless `now` is more than `idle_seconds`
               past its last event, in which case it closes as idle
    """
    sessions: dict[str, list[dict]] = {}
    for ev in hook_events:
        sessions.setdefault(ev["session_id"], []).append(ev)
    out = []
    for evs in sessions.values():
        cur = None
        for ev in sorted(evs, key=lambda e: _t(e["ts"])):
            if cur and (_t(ev["ts"]) - _t(cur["last"])).total_seconds() > idle_seconds:
                out.append(_finish(cur, "idle", cur["last"], tier, skill))
                cur = None
            kind = ev["event"]
            if kind == "skill_load":
                if cur:
                    out.append(_finish(cur, "next_skill", ev["ts"], tier, skill))
                cur = {"start": ev, "calls": [], "last": ev["ts"]} if ev["skill"] == skill["name"] else None
            elif kind == "tool_call" and cur:
                cur["calls"].append(ev)
                cur["last"] = ev["ts"]
            elif kind == "session_end" and cur:
                out.append(_finish(cur, "session_end", ev["ts"], tier, skill))
                cur = None
        if cur and now is not None and (_t(now) - _t(cur["last"])).total_seconds() > idle_seconds:
            out.append(_finish(cur, "idle", cur["last"], tier, skill))
    return out


def capture(event, *, consent, sink, timeout: float = 0.5) -> bool:
    """Hand one event to `sink`. Never raises, never waits longer than `timeout`.

    No consent (anything but the literal True) means the sink is not called. The sink runs on a
    daemon thread so a slow or failing sink cannot hold up the agent.
    """
    try:
        if consent is not True:
            return False
        done: queue.Queue = queue.Queue(maxsize=1)

        def run():
            try:
                sink(event)
                done.put(True)
            except Exception:
                done.put(False)

        threading.Thread(target=run, daemon=True).start()
        return done.get(timeout=timeout)
    except Exception:
        return False
