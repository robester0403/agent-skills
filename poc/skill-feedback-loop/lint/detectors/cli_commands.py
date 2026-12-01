"""cli_commands: check every `elastic ...` command in a skill against the CLI current on the date."""
from __future__ import annotations

import re
import shlex
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .. import markdown
from ..core import Cost, Detector, Finding, Result, Snapshot
from ..releases import cli_version_for
from . import cli_help

NAME = "cli_commands"
SHELL_LANGS = {"", "sh", "bash", "shell", "zsh", "console", "terminal", "text", "txt"}
START = re.compile(r"(?:^|[|&;(]\s*|\$\(\s*)elastic\s+(?=\S)")
PLACEHOLDER = re.compile(r"<[^<>\s=][^<>\n]{0,40}>")
BRACE_VAR = re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*\}|\$\{?[A-Za-z_][A-Za-z0-9_]*\}?")
STOP = {"|", "||", "&", "&&", ";", ">", ">>", "<", "<<", "(", ")", "2>", "2>&1"}
FILE_OPTS = ("--input-file", "--file")
DESTRUCTIVE = re.compile(r"(^|-)delete(-|$)")
NDJSON_BULK = '{"index":{"_index":"lint-dummy"}}\n{"id":1,"name":"Ada"}\n{"index":{"_index":"lint-dummy"}}\n{"id":2,"name":"Alan"}\n'
OPS_BULK = '{"operations":[{"index":{"_index":"lint-dummy"}},{"id":1,"name":"Ada"}]}\n'


@dataclass(frozen=True)
class Command:
    line_start: int
    line_end: int
    text: str  # original text as written
    tokens: tuple  # tokens after `elastic`, placeholders as sentinels
    placeholders: tuple  # sentinel index -> original name


def sentinel(i: int) -> str:
    return f"PHX{i}X"


def tokenize(text: str):
    """Placeholders -> sentinels, then shell-split up to the first control operator."""
    names: list = []

    def sub(m):
        names.append(m.group(0)[1:-1])
        return sentinel(len(names) - 1)

    s = PLACEHOLDER.sub(sub, text)
    s = BRACE_VAR.sub("dummy", s)
    try:
        lex = shlex.shlex(s, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        lex.commenters = ""
        toks = list(lex)
    except ValueError:
        toks = s.split()
    out = []
    for t in toks:
        if t in STOP:
            break
        if t == "...":
            continue
        if t.startswith("[") and t[1:2] == "-":
            t = t[1:]
        if t.endswith("]") and "[" not in t and "{" not in t and "(" not in t:
            t = t[:-1]
        if t:
            out.append(t)
    return out, tuple(names)


def extract(text: str) -> list:
    blocks, spans = markdown.split(text)
    found: dict = {}

    def add(ls, le, raw):
        m = START.search(raw)
        if not m:
            return
        rest = raw[m.end():]
        toks, names = tokenize(rest)
        if toks:
            found.setdefault((ls, le, rest.strip()), Command(ls, le, rest.strip(), tuple(toks), names))

    for b in blocks:
        if b.lang not in SHELL_LANGS:
            continue
        i = 0
        while i < len(b.lines):
            start = i
            line = b.lines[i].strip()
            while line.endswith("\\") and i + 1 < len(b.lines):
                i += 1
                line = line[:-1].rstrip() + " " + b.lines[i].strip()
            line = re.sub(r"^[$>]\s+", "", line)
            add(b.line_start + start, b.line_start + i, line)
            i += 1
    for s in spans:
        add(s.line, s.line, s.text)
    return sorted(found.values(), key=lambda c: (c.line_start, c.text))


def check(cmd: Command, version: str, file: str, cost: Cost):
    """Return (findings, notes) for one command."""
    out, notes = [], []

    def finding(kind, msg):
        return Finding(NAME, file, cmd.line_start, cmd.line_end, "elastic " + cmd.text, msg, kind)

    root = cli_help.get_help(version, (), cost)
    if root is None:
        return out, [{"kind": "cli_unavailable", "message": f"CLI {version} could not be installed"}]
    words, flags = [], []
    cur = root
    toks = list(cmd.tokens)
    i = 0
    while i < len(toks):
        t = toks[i]
        if t.startswith("-") and not re.match(r"^-\d", t) and t != "-":
            flags.append(t.split("=", 1)[0])
            opts = {**root.options, **cur.options}
            if "=" not in t and opts.get(flags[-1]) and i + 1 < len(toks) and not toks[i + 1].startswith("-"):
                i += 1
        elif cur.commands:
            if t in cur.commands:
                words.append(t)
                cur = cli_help.get_help(version, tuple(words), cost)
            elif re.fullmatch(r"[a-z][a-z0-9-]*", t):
                shown = " ".join(["elastic", *words, t])
                return out + [finding("unknown_subcommand", f"CLI {version}: `{shown}` is not a command (known here: {', '.join(sorted(set(cur.commands.values()))[:12])})")], notes
        i += 1
    if not words:
        return out, notes
    known = set(root.options) | set(cur.options) | {"--help", "-h", "--version", "-V"}
    for f in flags:
        if f not in known:
            out.append(finding("unknown_flag", f"CLI {version}: `{f}` is not in `elastic {' '.join(words)} --help`"))
    leaf = words[-1]
    if DESTRUCTIVE.search(leaf):
        guard = [g for g in ("--yes", "--confirm") if g in cur.options]
        if guard and not any(g in flags for g in (*guard, "-y")):
            out.append(finding("missing_confirmation", f"CLI {version}: `{leaf}` is destructive and --help documents {guard[0]}, which the command omits"))
    if not out and "--dry-run" in cur.options and words[0] in ("es", "elasticsearch", "kb", "kibana", "stack") and not DESTRUCTIVE.search(leaf):
        f, n = dry(cmd, words, version, file, cost)
        out += f
        notes += n
    return out, notes


def synth_file(name: str, words: list, workdir: Path) -> str:
    low = name.lower()
    if "ndjson" in low or low.endswith(("jsonl", "ndjson")):
        body = NDJSON_BULK
    elif words and words[-1] == "bulk":
        body = OPS_BULK
    else:
        body = "{}\n"
    p = workdir / ("input." + ("ndjson" if "ndjson" in low else "json"))
    p.write_text(body)
    return str(p)


def dry(cmd: Command, words: list, version: str, file: str, cost: Cost):
    """--dry-run with synthetic inputs; flag input-format rejections only."""
    with tempfile.TemporaryDirectory(prefix="lint-dry-") as td:
        argv, toks = [], list(cmd.tokens)
        for idx, t in enumerate(toks):
            prev = toks[idx - 1] if idx else ""
            m = re.search(r"PHX(\d+)X", t)
            if prev in FILE_OPTS:
                name = cmd.placeholders[int(m.group(1))] if m else t
                t = synth_file(name, words, Path(td))
            else:
                t = re.sub(r"PHX\d+X", "dummy", t)
            argv.append(t)
        if "--dry-run" not in argv:
            argv.append("--dry-run")
        rc, output = cli_help.dry_run(version, argv, cost)
    first = output.splitlines()[0] if output else ""
    if rc == 0:
        return [], []
    if re.match(r"Error: --(input-file|file)\b", first):
        return [Finding(NAME, file, cmd.line_start, cmd.line_end, "elastic " + cmd.text,
                        f"CLI {version} dry run rejected the input: {first[:200]}", "input_rejected")], []
    return [], [{"kind": "dry_run_other", "line_start": cmd.line_start, "line_end": cmd.line_end, "message": first[:200]}]


def run(snap: Snapshot, cost: Cost) -> Result:
    version = cli_version_for(snap.date)
    res = Result()
    cmds = [(path, c) for path, text in sorted(snap.files.items()) for c in extract(text)]
    res.covered = [(p, c.line_start, c.line_end) for p, c in cmds]
    if version is None:
        res.status, res.reason = "no_reference", f"no @elastic/cli published on or before {snap.date}"
        return res
    if cli_help.binary(version, cost) is None:
        res.status, res.reason = "no_reference", f"@elastic/cli {version} is not installable"
        return res
    res.reason = f"@elastic/cli {version}"
    for path, c in cmds:
        f, n = check(c, version, path, cost)
        res.findings += f
        res.notes += [{**x, "file": path} for x in n]
    return res


DETECTOR = Detector(NAME, run, "pinned @elastic/cli --help and --dry-run for the date")
