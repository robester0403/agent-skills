import os
import re
from collections import defaultdict
from typing import NamedTuple

EVALUATOR = {"name": "first_attempt_success", "version": "5", "kind": "code"}

_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")
_REDIRECT = re.compile(r"\d*[<>]|&>")
_HEREDOC = re.compile(r"<<(-?)[ \t]*(?:'([^']*)'|\"([^\"]*)\"|([^\s;&|<>]+))")


class Segment(NamedTuple):
    op: str | None             # the operator before it: None, "&&", "||", ";", "|", "&" or "\n"
    instruction: str
    flags: frozenset[str]


def instruction(words: list[str], quoted: list[bool] | None = None) -> str:
    """The instruction an invocation exercises: its words after any leading NAME=value, up to the
    first flag, quoted word or redirection, at most 4."""
    quoted = quoted or [False] * len(words)
    out: list[str] = []
    for w, q in zip(words, quoted):
        if not out and not q and _ASSIGNMENT.match(w):
            continue
        if q or w.startswith("-") or _REDIRECT.match(w) or len(out) == 4:
            break
        out.append(w)
    return " ".join(out)


def segments(command: str) -> list[Segment]:
    """Split a shell command into its invocations at `&&`, `||`, `;`, `|`, `&` and newlines.

    A small tokenizer, not a shell. It honours single and double quotes, backslash escapes, line
    continuations, `$(...)` and backtick substitutions (kept inside the word), `#` comments, and
    heredoc bodies (`<<EOF`, `<<-EOF`, `<<'EOF'`, skipped up to the delimiter line). It does not
    understand subshells or groups (`( a; b )`, `{ a; }` split like plain lists), `case`, `if`,
    loops, functions, aliases, `eval`, `xargs` or `sh -c '...'` (the quoted script is one word),
    or a heredoc whose delimiter line never comes (the rest of the command is its body)."""
    out: list[Segment] = []
    words: list[str] = []
    quoted: list[bool] = []
    word: list[str] = []
    state = {"op": None, "in_word": False, "quoted": False}
    pending: list[tuple[str, bool]] = []
    i, n = 0, len(command)

    def end_word():
        if state["in_word"]:
            words.append("".join(word))
            quoted.append(state["quoted"])
        word.clear()
        state["in_word"] = state["quoted"] = False

    def end_segment(next_op):
        end_word()
        inst = instruction(words, quoted)
        if inst:
            flags = frozenset(w.split("=")[0] for w, q in zip(words, quoted)
                              if not q and w.startswith("-") and w not in ("-", "--"))
            out.append(Segment(state["op"], inst, flags))
        words.clear()
        quoted.clear()
        state["op"] = next_op

    def start(q=False):
        if not state["in_word"]:
            state["in_word"], state["quoted"] = True, q

    while i < n:
        c = command[i]
        if c == "\\":
            if command[i + 1:i + 2] == "\n":
                i += 2
                continue
            start()
            word.append(command[i + 1:i + 2])
            i += 2
        elif c in "'\"":
            start(q=True)
            j = i + 1
            while j < n and command[j] != c:
                j += 2 if c == '"' and command[j] == "\\" else 1
            word.append(command[i + 1:j])
            i = j + 1
        elif c == "`":
            start()
            j = command.find("`", i + 1)
            j = n if j < 0 else j + 1
            word.append(command[i:j])
            i = j
        elif command.startswith("$(", i):
            start()
            j, depth = i + 2, 1
            while j < n and depth:
                depth += {"(": 1, ")": -1}.get(command[j], 0)
                j += 1
            word.append(command[i:j])
            i = j
        elif c == "#" and not state["in_word"]:
            while i < n and command[i] != "\n":
                i += 1
        elif c == "<" and command.startswith("<<", i) and not command.startswith("<<<", i):
            end_word()
            m = _HEREDOC.match(command, i)
            if m:
                pending.append((m.group(2) or m.group(3) or m.group(4) or "", bool(m.group(1))))
                i = m.end()
            else:
                i += 2
        elif c == "\n":
            end_segment("\n")
            i += 1
            for delim, strip_tabs in pending:
                while i < n:
                    j = command.find("\n", i)
                    j = n if j < 0 else j
                    line = command[i:j]
                    i = j + 1
                    if (line.lstrip("\t") if strip_tabs else line) == delim:
                        break
            pending.clear()
        elif command.startswith(("&&", "||"), i):
            end_segment(command[i:i + 2])
            i += 2
        elif c in ";|" or (c == "&" and command[i - 1:i] not in ("<", ">") and command[i + 1:i + 2] != ">"):
            end_segment(c)
            i += 1
        elif c in " \t":
            end_word()
            i += 1
        else:
            start()
            word.append(c)
            i += 1
    end_segment(None)
    return out


# Command-path aliases: (program, words after it) -> canonical words. The real `elastic` CLI names a
# command by its canonical path in errors (`elastic stack es bulk`) while skills and agents use the
# short alias (`elastic es bulk`); both sides are mapped to one form before matching. Taken from
# 255f314 on branch blind-ingest, where it alone is evaluator version 4.
PATH_ALIASES = {
    ("elastic", ("stack", "es")): ("es",),
    ("elastic", ("stack", "elasticsearch")): ("es",),
    ("elastic", ("elasticsearch",)): ("es",),
}


def _canonical(words: list[str]) -> list[str]:
    words = [os.path.basename(words[0]), *words[1:]]
    for (prog, alias), canon in PATH_ALIASES.items():
        if words[0] == prog and tuple(words[1:1 + len(alias)]) == alias:
            return [prog, *canon, *words[1 + len(alias):]]
    return words


def _named(program: str, inst: str) -> int:
    """How many words of `inst` the program path `program` names (0 when it names another one).
    The text names a program by its basename, a parent parser names a prefix of the path, and
    either side may use an alias from PATH_ALIASES."""
    p, w = _canonical(program.split()), _canonical(inst.split())
    return len(p) if w[:len(p)] == p else 0


# Programs that only move text or steer the shell. They never send a request, so a rejection the
# server printed is never theirs. Everything else (curl, node, python3, the CLI, ...) may send one.
LOCAL_PROGRAMS = frozenset({
    "cat", "echo", "printf", "grep", "egrep", "fgrep", "head", "tail", "sed", "awk", "jq", "sort", "uniq", "wc",
    "cut", "tr", "tee", "ls", "cd", "pwd", "mkdir", "rm", "cp", "mv", "touch", "env", "export", "set", "true",
    "false", "sleep", "date", "base64", "column", "less", "more", "which", "test", "[", "[[", "if", "then", "else",
    "elif", "fi", "for", "do", "done", "while", "until", "case", "esac", "{", "}"})


def _local(seg: Segment) -> bool:
    return os.path.basename(seg.instruction.split()[0]) in LOCAL_PROGRAMS


def _blamed(segs: list[Segment], names: dict, rejected: bool = False) -> int | None:
    """Index of the invocation a failed call's error text names; None when it names no single one.
    Candidates are the invocations the named program paths match (all, when none match), narrowed
    to those holding a flag the text rejected, then to the most specific path. For a request the
    server rejected, invocations of LOCAL_PROGRAMS are dropped first (none left: nobody sent it).
    A call with one candidate needs no text."""
    if rejected:
        keep = [k for k in range(len(segs)) if not _local(segs[k])]
        k = _blamed([segs[k] for k in keep], names) if keep else None
        return None if k is None else keep[k]
    score = [max((_named(p, s.instruction) for p in names["programs"]), default=0) for s in segs]
    cands = [k for k in range(len(segs)) if score[k]] or list(range(len(segs)))
    cands = [k for k in cands if segs[k].flags & set(names["flags"])] or cands
    top = max(score[k] for k in cands)
    cands = [k for k in cands if score[k] == top]
    return cands[0] if len(cands) == 1 else None


# An API request a call addresses: a URL literal, or a variable whose name says it holds one
# (`$KIBANA_URL`, `${ES_URL}`), followed by a path. The method is the first one the call spells out
# (`-X POST`, `--request PUT`, `method="POST"`, `requests.post(`); else POST when it sends a body,
# else GET. Path segments that look like ids or variables become `{id}`.
_URL = re.compile(r"""(?:https?://[^/\s"'`]+|\$\{?[A-Za-z_]*(?i:url|host|endpoint)[A-Za-z_]*\}?)(/[^\s"'`?#;|&)<>\\]*)?""")
_METHOD = re.compile(r"""(?:-X\s*|--request[\s=]+)['"]?([A-Za-z]+)|method\s*[=:]\s*['"]([A-Za-z]+)"""
                     r"|requests\.(get|post|put|delete|patch|head)\(")
_BODY = re.compile(r"""(?:^|\s)(?:-d|--data(?:-raw|-binary|-urlencode)?|--json|-T|--upload-file|-F|--form)(?=[\s=@'"]|$)"""
                   r"|\bdata\s*=")
_ID = re.compile(r"\$\{?\w+\}?|[0-9a-fA-F-]{16,}|\d+")


def endpoints(command: str) -> list[str]:
    """The API request a call addresses, as ["METHOD /path"]; [] when it addresses none or more than
    one path, or has no program that could send it (only LOCAL_PROGRAMS)."""
    segs = segments(command)
    if not segs or all(_local(s) for s in segs):
        return []
    paths = set()
    for m in _URL.finditer(command):
        path = (m.group(1) or "/").rstrip("/") or "/"
        paths.add("/".join("{id}" if _ID.fullmatch(p) else p for p in path.split("/")))
    if len(paths) != 1:
        return []
    m = _METHOD.search(command)
    method = next(g for g in m.groups() if g).upper() if m else "POST" if _BODY.search(command) else "GET"
    return [f"{method} {paths.pop()}"]


def is_help(flags: frozenset[str]) -> bool:
    return "--help" in flags or "-h" in flags


def invocations(call: dict) -> list[dict]:
    """The invocations of one tool call that ran and exercised an instruction, in order:
    {instruction, flags, failed, error_class}. A failed call's failure belongs to the invocation
    `_blamed` names; with `&&` the ones after it did not run, with `||` the ones after it ran only
    if it failed, with `;`, `|`, `&` and newlines they ran. When no single invocation is named, none
    failed. Help invocations are queries and never appear. A call that addresses one API path also
    exercises that endpoint ("METHOD /path", see `endpoints`) as a last invocation with no flags; a
    request the server rejected fails the endpoint, not the program that sent it. Tier 0 calls
    carry no command: one invocation named after the tool."""
    segs = segments(call.get("command") or "")
    if not segs:
        return [{"instruction": call["tool"], "flags": frozenset(), "failed": call["exit_code"] != 0,
                 "error_class": call.get("error_class")}]
    rejected = call["exit_code"] != 0 and call.get("error_class") == "rejected"
    eps = endpoints(call["command"])
    blamed = _blamed(segs, call.get("error_names") or {"programs": [], "flags": []}, rejected) \
        if call["exit_code"] != 0 and not (rejected and eps) else None
    out, last_failed = [], False
    for k, s in enumerate(segs):
        if blamed is not None and k > blamed and ((s.op == "&&" and last_failed) or (s.op == "||" and not last_failed)):
            continue
        last_failed = k == blamed
        if not is_help(s.flags):
            out.append({"instruction": s.instruction, "flags": s.flags, "failed": last_failed,
                        "error_class": call.get("error_class") if last_failed else None})
    out += [{"instruction": e, "flags": frozenset(), "failed": rejected,
             "error_class": "rejected" if rejected else None} for e in eps]
    return out


def usage_error(first: dict, later: list[dict]) -> bool:
    """The CLI rejected the invocation itself (error_class set at assembly)."""
    return first.get("error_class") == "usage"


def corrected(first: dict, later: list[dict]) -> bool:
    """The agent re-issued the instruction with a different set of flags and that invocation
    succeeded. Needs no error text. A retry with the same flags or only a different argument value
    is not a correction (that is state, not the instruction); help invocations never get here."""
    return any(not c["failed"] and c["flags"] != first["flags"] for c in later)


def rejected_then_accepted(first: dict, later: list[dict]) -> bool:
    """The server rejected the request's own content (error_class "rejected", set at assembly) and
    a later invocation of the same instruction or endpoint was accepted. Any change counts (flags,
    a query string, a request body): a rejected request is not cluster state."""
    return first.get("error_class") == "rejected" and any(not c["failed"] for c in later)


# The rules under which a failed first invocation counts as the instruction's fault. Any one
# suffices. A failure none of them explains (e.g. index_not_found) is the cluster's, not scored.
ATTRIBUTABLE = (usage_error, corrected, rejected_then_accepted)


def evaluate(episode: dict) -> list[dict]:
    """first_attempt_success: share of distinct instructions whose first invocation did not fail
    because of the instruction itself (see `invocations` and ATTRIBUTABLE)."""
    calls: dict[str, list[dict]] = {}
    for call in episode["tool_calls"]:
        for inv in invocations(call):
            calls.setdefault(inv["instruction"], []).append(inv)
    first = {i: cs[0] for i, cs in calls.items()}
    failed = sorted(i for i, c in first.items()
                    if c["failed"] and any(rule(c, calls[i][1:]) for rule in ATTRIBUTABLE))
    value = 1.0 if not first else (len(first) - len(failed)) / len(first)
    return [{"kind": "score", "score_id": f"{episode['episode_id']}:{EVALUATOR['name']}",
             "subject": {"kind": "episode", "id": episode["episode_id"]},
             "skill": dict(episode["skill"]), "evaluator": dict(EVALUATOR), "value": value,
             "detail": {"groups": sorted(first), "failed_groups": failed}}]


def detect(episodes: list[dict], scores: list[dict], *, min_episodes: int, threshold: float) -> dict | None:
    """Worst instruction that fails on first attempt in at least `threshold` of the tier 1 episodes
    that exercised it, per (skill, content hash); None when nothing qualifies, which is the normal
    case. Tier 0 episodes never feed detection."""
    by_id = {s["subject"]["id"]: s for s in scores
             if s["evaluator"]["name"] == EVALUATOR["name"] and s["subject"]["kind"] == "episode"}
    seen: dict[tuple, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    for ep in episodes:
        sc = by_id.get(ep["episode_id"])
        if ep["tier"] != 1 or sc is None:
            continue
        key = (ep["skill"]["name"], ep["skill"]["content_hash"])
        for g in sc["detail"]["groups"]:
            seen[key][g].append((ep["episode_id"], g in sc["detail"]["failed_groups"]))
    best = None
    for (name, chash), groups in sorted(seen.items()):
        for instruction, rows in sorted(groups.items()):
            failing = [eid for eid, bad in rows if bad]
            rate = len(failing) / len(rows)
            if len(rows) < min_episodes or not failing or rate < threshold:
                continue
            if best is None or rate > best["failure_rate"]:
                best = {"skill_name": name, "content_hash": chash, "instruction": instruction,
                        "failure_rate": rate, "n_episodes": len(rows), "episode_ids": failing}
    return best
