"""The proposer: the evidence it reads, the isolated `claude -p` call that edits a copy of the skill,
and the diff it leaves. Shared by the pilot stages, the loud replays and the telemetry loop
(`tracer.loop`). Needs only the hook-event reader and the scorer, not the pilot's cluster or
workspace, so the telemetry loop can use it on its own.
"""
import difflib
import json
import os
import shutil
import tempfile
from pathlib import Path

from skillloop import evaluation

from pilot import agent, capture

PROPOSER_PROMPT = (
    "The skill in the directory {skill} has a recurring first-attempt failure, described in finding.json: "
    "the instruction that fails, how often it fails, and the raw calls that failed{recov}. Edit the skill "
    "files so that the instruction is correct. charter.json states what the skill may and may not do; stay "
    "within it. Change as little as possible. Edit the files in place, then reply with one sentence saying "
    "what you changed.")
RECOVERIES = ", plus what the same instruction did later in each run"
NO_CHARTER = {"note": "No charter exists for this skill. Edit only files inside the skill directory."}
TIMEOUT_S = 600

# The task agents' isolation (harness/run_agent.py ISOLATION_FLAGS) without their tool list, and their
# sandbox (pilot/workspace.py limits_settings) with no writable path outside the working directory.
# pilot/tests/test_pilot_proposer.py checks both still match.
FLAGS = ["--setting-sources", "project", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
         "--permission-mode", "acceptEdits", "--no-session-persistence"]
SETTINGS = {"sandbox": {"enabled": True, "autoAllowBashIfSandboxed": True, "allowUnsandboxedCommands": False,
                        "filesystem": {"denyRead": ["~/.claude", "~/Code"], "allowWrite": []},
                        "network": {"allowedDomains": []}},
            "permissions": {"deny": ["Read(~/.claude/**)", "Read(~/Code/**)"]}}


def command(model: str, prompt: str, max_budget_usd: float | None = None) -> list[str]:
    """Read and edit tools only, no shell, no network, no user settings or MCP servers."""
    budget = ["--max-budget-usd", f"{max_budget_usd:.2f}"] if max_budget_usd is not None else []
    return ["claude", "-p", prompt, "--model", model, "--output-format", "stream-json", "--verbose",
            *FLAGS, "--tools", "Read,Edit,Glob,Grep", "--allowedTools", "Read", "Edit", "Glob", "Grep",
            *budget, "--settings", json.dumps(SETTINGS)]


def evidence_for(results: list[dict], events_path, finding: dict, failed, with_recoveries: bool) -> list[dict]:
    """Raw failing calls (and, optionally, the same instruction's later calls) of each evidence episode.
    A call is the finding's when one of its invocations is the finding's instruction: a word prefix of
    its command or, from v5 on, the endpoint it addresses (`evaluation.invocations`)."""
    inst = finding["instruction"]
    out = []
    for r in results:
        mine = [e for e in r["episodes"] if e["episode_id"] in finding["episode_ids"]]
        if not mine:
            continue
        events = capture.load_events(events_path(r))
        for ep in mine:
            calls = capture.calls_of(events, ep)
            names = [{s.instruction for s in evaluation.segments(c["command"])}
                     | {i["instruction"] for i in evaluation.invocations(tc)} for c, tc in zip(calls, ep["tool_calls"])]
            ours = [k for k in range(len(calls)) if inst in names[k]]
            failing = [k for k in ours if failed(calls[k])]
            item = {"episode_id": ep["episode_id"],
                    "failing_calls": [{f: calls[k][f] for f in ("command", "stdout", "stderr")} for k in failing]}
            if with_recoveries and failing:
                item["later_calls_of_same_instruction"] = [
                    {f: calls[k][f] for f in ("command", "stdout", "stderr", "exit_code")}
                    for k in range(failing[0] + 1, len(calls)) if inst in calls[k]["command"] or inst in names[k]]
            out.append(item)
    return out


def make_diff(path: str, old: str, new: str) -> str:
    """Same format as tests/helpers.make_diff."""
    lines = difflib.unified_diff(old.splitlines(), new.splitlines(), f"a/{path}", f"b/{path}", lineterm="")
    return "\n".join(lines) + "\n"


def _files(root: Path) -> dict[str, Path]:
    return {p.relative_to(root).as_posix(): p for p in sorted(root.rglob("*"))
            if p.is_file() and not any(part.startswith(".") for part in p.relative_to(root).parts)}


def diff_dirs(base: Path, cand: Path) -> tuple[list[str], str]:
    """(files_changed, unified diff) per changed, added or removed file, paths relative to the skill dir."""
    a, b = _files(base), _files(cand)
    changed, parts = [], []
    for rel in sorted(set(a) | set(b)):
        old = a[rel].read_text() if rel in a else ""
        new = b[rel].read_text() if rel in b else ""
        if old != new:
            changed.append(rel)
            parts.append(make_diff(rel, old, new))
    return changed, "".join(parts)


def run(base: Path, evidence: dict, out: Path, model: str, charter: dict | None = None,
        with_recoveries: bool = True, launch=None, max_budget_usd: float | None = None) -> dict:
    """Let the proposer edit a copy of `base` in a throwaway directory, given `evidence` as
    finding.json. Writes out/finding.json, out/proposer.stream.jsonl and out/candidate/<skill>.
    Returns files_changed, diff, reply, cost_usd and exit. The original skill is never touched."""
    out.mkdir(parents=True, exist_ok=True)
    (out / "finding.json").write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n")
    root = Path(tempfile.mkdtemp(prefix="work-")).resolve()
    try:
        shutil.copytree(base, root / base.name)
        (root / "charter.json").write_text(json.dumps(charter or NO_CHARTER, indent=1) + "\n")
        shutil.copy(out / "finding.json", root / "finding.json")
        prompt = PROPOSER_PROMPT.format(skill=base.name, recov=RECOVERIES if with_recoveries else "")
        stream = out / "proposer.stream.jsonl"
        rc = (launch or agent.launch)(command(model, prompt, max_budget_usd), os.environ.copy(), root, stream, timeout=TIMEOUT_S)
        res = agent.result_event(agent.stream_events(stream)) if stream.exists() else None
        changed, diff = diff_dirs(base, root / base.name)
        cand = out / "candidate" / base.name
        if cand.exists():
            shutil.rmtree(cand)
        shutil.copytree(root / base.name, cand)
    finally:
        shutil.rmtree(root, ignore_errors=True)
    return {"files_changed": changed, "diff": diff, "exit": rc, "reply": (res or {}).get("result"),
            "cost_usd": (res or {}).get("total_cost_usd")}
