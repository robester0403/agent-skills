"""The telemetry fix loop in one command. Nothing is released or applied by it.

    python -m tracer.loop run --skill DIR --traces PATH... --out BUNDLE
                              [--propose --cap-usd 1.0 [--model sonnet]] [--rerun CMD]
    python -m tracer.loop verify  --bundle BUNDLE --traces PATH...
    python -m tracer.loop approve --bundle BUNDLE --by NAME

run
  1. read     tracer NDJSON (or the pilot's full `events.jsonl` captures); traces whose skill hash
              differs from DIR's are left out, so a finding always names the version on disk
  2. detect   the frozen scorer: `evaluation.evaluate`, then `evaluation.detect` (3 episodes, rate 0.5)
  3. propose  with --propose: the existing proposer edits a copy of the skill, capped by --cap-usd
  4. verify   with --rerun: CMD runs test agents on the candidate (env LOOP_CANDIDATE_DIR,
              LOOP_TRACE_DIR, LOOP_BUDGET_USD) and the loop scores the traces it leaves
  5. bundle   BUNDLE/pending.json: finding, evidence, diff, verify result, warnings. Status stays
              pending until a named person runs `approve`, which records the name and applies nothing.

verify scores traces from runs on the candidate. "stopped" means the finding's instruction ran and
failed its first attempt in none of them. It is "inconclusive" when no run opened any changed file
(the old and new runs then read the same text). The tracer does not record file reads, so
for traces a changed reference file is "unknown"; the pilot's full captures do record them.

Warnings for the human:
  feature_removal      an added line says something is not supported, not accepted, no longer
                       available, or should not be used. A wording heuristic: a fix can stop an
                       error by dropping the feature the user asked for.
  residual_rejections  after the change, runs still had rejected or usage-error calls to
                       instructions the finding does not name.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from pilot import capture, proposer
from skillloop import evaluation, hashing

from tracer import adapter

# The pilot's detector settings (pilot/flows.py) and its failed-call rule for real CLIs
# (pilot/esql_eval.py ERROR_LINE); pilot/tests/test_pilot_loop_parity.py checks they still match.
MIN_EPISODES, THRESHOLD = 3, 0.5
FINDING_FIELDS = ("skill_name", "content_hash", "instruction", "failure_rate", "n_episodes", "episode_ids")
ERROR_LINE = re.compile(r"(?m)^Error: ([a-z][a-z0-9_]*): ?")
REJECTED_CLASSES = ("rejected", "usage")
PENDING, APPROVED = "pending_human_approval", "approved_not_applied"
BUNDLE = "pending.json"
NEGATION = re.compile(
    r"(?i)\b(?:is|are)\s+not\s+(?:supported|accepted|available|allowed|possible|valid|a valid)\b"
    r"|\bnot\s+(?:supported|accepted|possible|available)\b|\bunsupported\b|\bno longer\b"
    r"|\bdo not (?:add|use|set|send|include)\b|\bcannot\b|\bcan't\b|\bimpossible\b")


@dataclass(frozen=True)
class ProposeOptions:
    cap_usd: float
    model: str = "sonnet"
    launch: Callable | None = None  # stand-in for `pilot.agent.launch` in tests


@dataclass
class Pool:
    """One input file's episodes and scores, and the raw-event log they were built from."""
    path: Path
    episodes: list
    scores: list
    reads: set | None  # basenames of files read; None when the input does not record reads (traces)


# ---- reading ------------------------------------------------------------------------------------

def skill_ref(skill_dir: Path, name: str | None = None) -> dict:
    m = re.search(r"(?m)^\s*version:\s*['\"]?([\w.+-]+)", (skill_dir / "SKILL.md").read_text(errors="ignore")[:4000])
    return {"name": name or skill_dir.name, "version": m.group(1) if m else "unknown",
            "content_hash": hashing.content_hash(skill_dir)}


def input_files(paths: list[Path]) -> list[Path]:
    out = []
    for p in map(Path, paths):
        out += sorted(x for x in p.rglob("*") if x.suffix in (".ndjson", ".jsonl") and x.is_file()) if p.is_dir() else [p]
    return out


def _first(path: Path) -> dict:
    for line in path.read_text().splitlines():
        if line.strip():
            return json.loads(line)
    return {}


def _matching(events: list[dict], ref: dict) -> tuple[list[dict], set]:
    """The trace events of this skill version. A load of another version closes the episode like a
    load of another skill, and its calls are dropped."""
    out, other = [], set()
    for e in events:
        # calls written before the tracer stamped them carry no hash; their episode's load decides
        if (e.get("skill") == ref["name"] and e["type"] in ("skill_load", "call")
                and (e["type"] == "skill_load" or "hash" in e) and e.get("hash") != ref["content_hash"]):
            other.add(e.get("hash"))
            if e["type"] == "skill_load":
                out.append({"v": 1, "ts": e["ts"], "session": e["session"], "level": e["level"], "type": "end",
                            "reason": "other_skill"})
            continue
        out.append(e)
    return out, other


def _reads(path: Path) -> set:
    names = set()
    for line in path.read_text().splitlines():
        if line.strip():
            pl = json.loads(line).get("payload", {})
            ti = pl.get("tool_input") or {}
            if pl.get("tool_name") in ("Read", "Grep", "Glob"):
                names.add(Path(str(ti.get("file_path") or ti.get("path") or "")).name)
            elif pl.get("tool_name") == "Bash":
                names |= set(re.findall(r"[\w.-]+\.md\b", str(ti.get("command") or "")))
    return names


def load(paths: list[Path], ref: dict, work: Path) -> tuple[list[Pool], dict]:
    """Every input file as a pool of scored episodes of `ref`. Trace files go through the adapter
    into raw-event logs under `work`; the pilot's captures are read as they are."""
    pools, other, n_trace = [], set(), 0
    for i, p in enumerate(input_files(paths)):
        first = _first(p)
        if "payload" in first:
            log, reads = p, _reads(p)
        elif "type" in first and "session" in first:
            n_trace += 1
            kept, seen = _matching(adapter.read(p), ref)
            other |= seen
            log = work / f"{i:04d}-{p.stem}.events.jsonl"
            log.parent.mkdir(parents=True, exist_ok=True)
            adapter.write_records(kept, log)
            reads = None
        else:
            continue
        eps = capture.episodes(capture.load_events(log), ref)
        pools.append(Pool(log, eps, [s for ep in eps for s in evaluation.evaluate(ep)], reads))
    info = {"files": len(pools), "trace_files": n_trace, "episodes": sum(len(p.episodes) for p in pools),
            "other_versions_left_out": sorted(h for h in other if h)}
    return pools, info


# ---- scoring ------------------------------------------------------------------------------------

def call_failed(call: dict) -> bool:
    return call["exit_code"] != 0 or ERROR_LINE.search(f"{call['stdout']}\n{call['stderr']}") is not None


def detect(pools: list[Pool]) -> dict | None:
    f = evaluation.detect([e for p in pools for e in p.episodes], [s for p in pools for s in p.scores],
                          min_episodes=MIN_EPISODES, threshold=THRESHOLD)
    return {k: f[k] for k in FINDING_FIELDS} if f else None


def evidence(pools: list[Pool], finding: dict) -> list[dict]:
    results = [{"episodes": p.episodes, "_log": p.path} for p in pools]
    return proposer.evidence_for(results, lambda r: r["_log"], finding, call_failed, True)


def rejections(pools: list[Pool]) -> dict:
    """instruction -> {episodes that called it, episodes where a call to it was rejected or misused},
    attributed by the scorer or not."""
    out: dict = {}
    for p in pools:
        for ep in p.episodes:
            called, bad = set(), set()
            for tc in ep["tool_calls"]:
                for inv in evaluation.invocations(tc):
                    called.add(inv["instruction"])
                    if inv["failed"] and inv["error_class"] in REJECTED_CLASSES:
                        bad.add(inv["instruction"])
            for i in called:
                row = out.setdefault(i, {"episodes": 0, "rejected": 0})
                row["episodes"] += 1
                row["rejected"] += i in bad
    return dict(sorted(out.items()))


def removal_lines(diff: str) -> list[str]:
    return [line[1:] for line in diff.splitlines()
            if line.startswith("+") and not line.startswith("+++") and NEGATION.search(line)]


# ---- the bundle ---------------------------------------------------------------------------------

def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write(out: Path, b: dict) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    tmp = out / (BUNDLE + ".tmp")
    tmp.write_text(json.dumps(b, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, out / BUNDLE)
    return b


def _read(out: Path) -> dict:
    p = out / BUNDLE
    if not p.exists():
        raise SystemExit(f"no {BUNDLE} in {out}")
    return json.loads(p.read_text())


def _warn(b: dict, kind: str, **fields) -> None:
    b["warnings"] = [w for w in b["warnings"] if w["kind"] != kind] + [{"kind": kind, **fields}]


def run(skill_dir: Path, traces: list[Path], out: Path, *, propose: ProposeOptions | None = None,
        rerun: str | None = None, name: str | None = None) -> dict | None:
    """Detect, and optionally propose and verify. Returns the bundle, or None when nothing qualifies."""
    if (out / BUNDLE).exists():
        raise SystemExit(f"{out / BUNDLE} already exists; use `verify` or `approve`, or choose another --out")
    skill_dir = Path(skill_dir).resolve()
    ref = skill_ref(skill_dir, name)
    pools, info = load(traces, ref, out / "work" / "before")
    if info["trace_files"] and not info["episodes"] and info["other_versions_left_out"]:
        raise SystemExit(f"no trace matches {ref['name']} {ref['content_hash']}; traces hold "
                         f"{', '.join(info['other_versions_left_out'])}. Point --skill at the version the traces came from.")
    finding = detect(pools)
    if finding is None:
        print(f"no finding: {info['episodes']} episodes of {ref['name']}, nothing fails first in "
              f"{THRESHOLD:.0%} of at least {MIN_EPISODES} episodes")
        return None
    b = {"status": PENDING, "approval": None, "created_at": _now(), "skill": ref, "skill_dir_name": skill_dir.name,
         "scorer": dict(evaluation.EVALUATOR), "params": {"min_episodes": MIN_EPISODES, "threshold": THRESHOLD},
         "inputs": info, "finding": finding, "evidence": evidence(pools, finding), "rejections_before": rejections(pools),
         "proposal": None, "verify": {"status": "not_run"}, "warnings": [], "spent_usd": 0.0}
    _write(out, b)
    if propose is not None:
        b = _propose(out, b, skill_dir, propose)
    if rerun and b["proposal"]:
        b = _rerun(out, b, rerun, propose.cap_usd - b["spent_usd"] if propose else None)
    return b


def _propose(out: Path, b: dict, skill_dir: Path, opt: ProposeOptions) -> dict:
    res = proposer.run(skill_dir, {"finding": b["finding"], "evidence": b["evidence"]}, out / "proposer", opt.model,
                       max_budget_usd=opt.cap_usd, **({"launch": opt.launch} if opt.launch else {}))
    b["spent_usd"] = round(b["spent_usd"] + (res["cost_usd"] or 0.0), 4)
    if not res["files_changed"]:
        b["proposal"] = {"files_changed": [], "reply": res["reply"], "cost_usd": res["cost_usd"], "exit": res["exit"]}
        return _write(out, b)
    cand = out / "candidate" / skill_dir.name
    if cand.exists():
        shutil.rmtree(cand)
    shutil.copytree(out / "proposer" / "candidate" / skill_dir.name, cand)
    (out / "proposal.diff").write_text(res["diff"])
    b["proposal"] = {"files_changed": res["files_changed"], "diff_file": "proposal.diff",
                     "candidate_dir": f"candidate/{skill_dir.name}", "candidate_hash": hashing.content_hash(cand),
                     "reply": res["reply"], "cost_usd": res["cost_usd"], "exit": res["exit"], "model": opt.model}
    lines = removal_lines(res["diff"])
    if lines:
        _warn(b, "feature_removal", heuristic=True, lines=lines,
              message="The change tells agents something is not supported or should not be used. Check that the "
                      "feature still exists in another form before approving; stopping the error by dropping the "
                      "feature still scores as fixed.")
    return _write(out, b)


def _rerun(out: Path, b: dict, cmd: str, budget: float | None) -> dict:
    traces = out / "work" / "rerun-traces"
    traces.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "LOOP_CANDIDATE_DIR": str((out / b["proposal"]["candidate_dir"]).resolve()),
           "LOOP_TRACE_DIR": str(traces.resolve()), "LOOP_BUDGET_USD": "" if budget is None else f"{max(budget, 0):.2f}"}
    r = subprocess.run(cmd, shell=True, env=env)
    if r.returncode != 0:
        b["verify"] = {"status": "rerun_failed", "exit": r.returncode}
        return _write(out, b)
    return verify(out, [traces])


def verify(out: Path, traces: list[Path]) -> dict:
    """Score runs on the candidate and record whether the finding's instruction still fails."""
    b = _read(out)
    p = b.get("proposal") or {}
    if not p.get("files_changed"):
        raise SystemExit("the bundle has no proposal to verify")
    cand = out / p["candidate_dir"]
    ref = {**b["skill"], "content_hash": hashing.content_hash(cand)}
    if ref["content_hash"] != p["candidate_hash"]:
        raise SystemExit(f"{cand} changed after it was proposed")
    pools, info = load(traces, ref, out / "work" / "after")
    inst = b["finding"]["instruction"]
    eps = [e for pl in pools for e in pl.episodes]
    scored = {s["subject"]["id"]: s["detail"] for pl in pools for s in pl.scores}
    ran = [e for e in eps if inst in scored[e["episode_id"]]["groups"]]
    failed = [e for e in ran if inst in scored[e["episode_id"]]["failed_groups"]]
    opened = {f: ("yes" if eps else "no") if f == "SKILL.md"
              else "unknown" if any(pl.reads is None for pl in pools)
              else ("yes" if any(Path(f).name in pl.reads for pl in pools if pl.episodes) else "no")
              for f in p["files_changed"]}
    if not eps:
        status = "no_runs_on_candidate" if info["other_versions_left_out"] or not info["files"] else "no_episodes"
    elif "no" in opened.values() and "yes" not in opened.values():
        status = "inconclusive"  # no run read any changed text: old and new runs saw the same skill
    elif not ran:
        status = "not_exercised"
    else:
        status = "still_failing" if failed else "stopped"
    rej = rejections(pools)
    b["verify"] = {"status": status, "at": _now(), "inputs": info, "episodes": len(eps), "finding_episodes": len(ran),
                   "finding_failed_episodes": len(failed), "finding_rejected": rej.get(inst, {"episodes": 0, "rejected": 0}),
                   "changed_files_opened": opened}
    before = b.get("rejections_before", {})
    residual = {i: {**v, "before": before.get(i, {"episodes": 0, "rejected": 0})}
                for i, v in rej.items() if i != inst and v["rejected"]}
    b["warnings"] = [w for w in b["warnings"] if w["kind"] != "residual_rejections"]
    if residual:
        _warn(b, "residual_rejections", instructions=residual,
              message="Runs on the candidate still had rejected or misused calls that this finding does not name, "
                      "with the counts before the change beside them. Many are the agent's own detours; one rejected "
                      "as often before as after may be a second mistake in the skill.")
    return _write(out, b)


def approve(out: Path, by: str) -> dict:
    """Record who approved. Applies nothing: the diff goes through the normal review and release path."""
    b = _read(out)
    if not (by or "").strip():
        raise SystemExit("approve needs the approver's name (--by)")
    if not (b.get("proposal") or {}).get("files_changed"):
        raise SystemExit("the bundle has no proposal to approve")
    b["status"] = APPROVED
    b["approval"] = {"by": by.strip(), "at": _now(), "verify_status": b["verify"]["status"],
                     "warnings": [w["kind"] for w in b["warnings"]]}
    return _write(out, b)


def _summary(b: dict | None) -> str:
    if b is None:
        return "no bundle written"
    f, p, v = b["finding"], b["proposal"], b["verify"]
    lines = [f"finding: {f['instruction']} failed first in {f['failure_rate']:.0%} of {f['n_episodes']} episodes "
             f"({f['skill_name']} {b['skill']['version']})",
             f"proposal: {', '.join(p['files_changed']) or 'no change'}" if p else "proposal: not run (--propose)",
             f"verify: {v['status']}", *(f"warning: {w['kind']}" for w in b["warnings"]), f"status: {b['status']}"]
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="tracer.loop", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--skill", type=Path, required=True, help="the skill directory the traces came from")
    r.add_argument("--name", help="skill name in the traces, when it differs from the directory name")
    r.add_argument("--traces", type=Path, nargs="+", required=True, help="NDJSON files or folders")
    r.add_argument("--out", type=Path, required=True)
    r.add_argument("--propose", action="store_true", help="run the proposer (spends model money)")
    r.add_argument("--cap-usd", type=float, default=1.0, help="most the proposer may spend; also the rerun's budget")
    r.add_argument("--model", default="sonnet")
    r.add_argument("--rerun", help="shell command that runs test agents on $LOOP_CANDIDATE_DIR and writes traces to $LOOP_TRACE_DIR")
    v = sub.add_parser("verify")
    v.add_argument("--bundle", type=Path, required=True)
    v.add_argument("--traces", type=Path, nargs="+", required=True)
    a_ = sub.add_parser("approve")
    a_.add_argument("--bundle", type=Path, required=True)
    a_.add_argument("--by", required=True)
    a = ap.parse_args(argv)
    if a.cmd == "run":
        opt = ProposeOptions(cap_usd=a.cap_usd, model=a.model) if a.propose else None
        if a.rerun and not a.propose:
            ap.error("--rerun needs --propose")
        b = run(a.skill, a.traces, a.out, propose=opt, rerun=a.rerun, name=a.name)
    elif a.cmd == "verify":
        b = verify(a.bundle, a.traces)
    else:
        b = approve(a.bundle, a.by)
        print(f"approved by {b['approval']['by']}; nothing was applied. Apply {b['proposal']['diff_file']} "
              "through the normal review and release path.")
    print(_summary(b), file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
