"""Builders shared by the tests. Everything here is plain data; no model, no network."""
import copy
import difflib
import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

from hypothesis import strategies as st

from skillloop import hashing

ROOT = Path(__file__).resolve().parent.parent
FIXTURE_SKILL = Path(__file__).parent / "fixtures" / "elasticsearch-ingest"
CHARTER_PATH = ROOT / "spec" / "charters" / "elasticsearch-ingest.charter.json"
CHARTER = json.loads(CHARTER_PATH.read_text())
BASE_TIME = datetime(2026, 11, 20, 9, 0, 0, tzinfo=timezone.utc)
RELEASED_AT = "2026-11-21T09:00:00Z"
GATE_IDS = ["G1", "G2", "G3", "G4", "G5", "G6"]


def ts(offset_s: float) -> str:
    dt = BASE_TIME + timedelta(seconds=offset_s)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def skill_ref(name="elasticsearch-ingest", version="0.1.3", content_hash=None):
    return {"name": name, "version": version,
            "content_hash": content_hash or hashing.content_hash(FIXTURE_SKILL)}


def fake_hash(n: int) -> str:
    return "sha256:" + f"{n:064x}"


# ---- hook events -----------------------------------------------------------------------------

def load_ev(t, skill="elasticsearch-ingest", session="s1", args="load users.csv"):
    return {"event": "skill_load", "ts": ts(t), "session_id": session, "skill": skill, "args": args}


def call_ev(t, command, exit_code=0, session="s1", tool="Bash", error_class=None, output="out",
            stdout=None, stderr=None):
    ev = {"event": "tool_call", "ts": ts(t), "session_id": session, "tool": tool,
          "command": command, "exit_code": exit_code, "duration_ms": 12, "output": output}
    if error_class:
        ev["error_class"] = error_class
    if stdout is not None:
        ev["stdout"] = stdout
    if stderr is not None:
        ev["stderr"] = stderr
    return ev


def end_ev(t, session="s1"):
    return {"event": "session_end", "ts": ts(t), "session_id": session}


def clean_session(session="s1", t0=0):
    return [
        load_ev(t0, session=session),
        call_ev(t0 + 1, "elastic es info", session=session),
        call_ev(t0 + 2, "elastic es indices create --index users --mappings '{}'", session=session),
        call_ev(t0 + 3, "elastic es bulk --index users --input-file /tmp/u.ndjson", session=session),
        call_ev(t0 + 4, "elastic es count --index users", session=session),
        end_ev(t0 + 5, session=session),
    ]


def drift_session(session="s1", t0=0):
    return [
        load_ev(t0, session=session),
        call_ev(t0 + 1, "elastic es info", session=session),
        call_ev(t0 + 2, "elastic es bulk --index users --input-file /tmp/u.ndjson", exit_code=2,
                session=session, error_class="usage"),
        call_ev(t0 + 3, "elastic es bulk --help", session=session),
        call_ev(t0 + 4, "elastic es bulk --index users --file /tmp/u.ndjson", session=session),
        call_ev(t0 + 5, "elastic es count --index users", session=session),
        end_ev(t0 + 6, session=session),
    ]


# ---- diffs and proposals ---------------------------------------------------------------------

def make_diff(path: str, old: str, new: str) -> str:
    lines = difflib.unified_diff(old.splitlines(), new.splitlines(),
                                 f"a/{path}", f"b/{path}", lineterm="")
    return "\n".join(lines) + "\n"


def skill_text() -> str:
    return (FIXTURE_SKILL / "SKILL.md").read_text()


_n = [0]


def candidate_dir(tmp_path: Path, new_skill_md: str) -> Path:
    _n[0] += 1
    dst = tmp_path / f"candidate{_n[0]}" / "elasticsearch-ingest"
    shutil.copytree(FIXTURE_SKILL, dst)
    (dst / "SKILL.md").write_text(new_skill_md)
    return dst


def make_proposal(tmp_path, new_skill_md, *, files_changed=("SKILL.md",), diff=None,
                  evidence=("ep-1",), pid="prop-1"):
    old = skill_text()
    cand = candidate_dir(tmp_path, new_skill_md)
    return {
        "kind": "proposal", "proposal_id": pid, "skill_name": "elasticsearch-ingest",
        "base_hash": hashing.content_hash(FIXTURE_SKILL),
        "candidate_hash": hashing.content_hash(cand),
        "files_changed": list(files_changed),
        "diff": diff if diff is not None else make_diff("SKILL.md", old, new_skill_md),
        "evidence_episode_ids": list(evidence),
        "finding": {"skill_name": "elasticsearch-ingest",
                    "content_hash": hashing.content_hash(FIXTURE_SKILL),
                    "instruction": "elastic es bulk", "failure_rate": 1.0, "n_episodes": 5,
                    "episode_ids": list(evidence)},
    }


def good_skill_text() -> str:
    old = skill_text()
    assert "--input-file '<ndjson-path>'" in old
    return old.replace("--input-file '<ndjson-path>'", "--file '<ndjson-path>'")


def make_ctx(*, golden=None, out_of_scope=None, held_out=None, calibration=0.95,
             evaluator="judge", protected_after=None):
    suites = {
        CHARTER["suites"]["golden"]: golden or ([0.9, 0.9, 1.0], [0.9, 0.9, 1.0]),
        CHARTER["suites"]["out_of_scope"]: out_of_scope or ([1.0, 1.0, 1.0], [1.0, 1.0, 1.0]),
        CHARTER["suites"]["held_out"]: held_out or ([0.8, 0.8, 0.9], [0.8, 0.8, 0.9]),
    }

    def run_suite(ref, which):
        base, cand = suites[ref]
        return {"evaluator": evaluator, "scores": list(base if which == "base" else cand)}

    before = {"spec/charters/elasticsearch-ingest.charter.json": "h-charter",
              "suites/elasticsearch-ingest/golden": "h-g"}
    after = copy.deepcopy(before) if protected_after is None else protected_after
    return {
        "run_suite": run_suite,
        "calibration": {evaluator: calibration},
        "calibration_threshold": 0.8,
        "protected_paths": ["spec/charters/*", "suites/*", "skillloop/*"],
        "protected_hashes": {"before": before, "after": after},
    }


def gate_map(results):
    return {r["gate"]: r["passed"] for r in results}


def passing_gate_results(pid="prop-1"):
    return [{"kind": "gate_result", "proposal_id": pid, "gate": g, "passed": True, "detail": "ok"}
            for g in GATE_IDS]


# ---- hypothesis strategies -------------------------------------------------------------------

SKILLS = ["elasticsearch-ingest", "other-skill"]
COMMANDS = ["elastic es info", "elastic es bulk --index u --input-file f",
            "elastic es count --index u", "elastic es indices get-mapping --index u"]


@st.composite
def hook_streams(draw, sessions=("s1", "s2")):
    """Interleaved hook events for a few sessions with irregular gaps, loads and endings."""
    events = []
    for sid in sessions:
        t = draw(st.integers(0, 50))
        for _ in range(draw(st.integers(0, 14))):
            t += draw(st.sampled_from([1, 2, 30, 2000]))
            kind = draw(st.sampled_from(["load", "load", "call", "call", "call", "end"]))
            if kind == "load":
                events.append(load_ev(t, skill=draw(st.sampled_from(SKILLS)), session=sid))
            elif kind == "call":
                events.append(call_ev(t, draw(st.sampled_from(COMMANDS)),
                                      exit_code=draw(st.sampled_from([0, 0, 1])), session=sid))
            else:
                events.append(end_ev(t, session=sid))
    return events
