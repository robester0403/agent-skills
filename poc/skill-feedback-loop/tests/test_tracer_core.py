"""The tracer records only skill-scoped failures and recoveries, and what it records scores like the
full capture it came from."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from pilot import capture
from skillloop import evaluation
from tracer import adapter, core

REPO = Path(__file__).resolve().parents[1]
SKILL = "kibana-dashboards"
VOCAB = frozenset({"scripts", "kibana-dashboards.js", "dashboard", "create", "api", "dashboards", "lens", "vis",
                   "es", "bulk", "type"})
REF = {"name": SKILL, "version": "0.1.0", "content_hash": "sha256:x"}


def info(name, payload, known=None):
    return {"version": "0.1.0", "hash": "sha256:x", "vocab": VOCAB}


def ts(i):
    return f"2026-12-01T10:00:{i:02d}.000000Z"


def bash(cmd, stdout="", stderr="", fail=None, sid="s1"):
    p = {"session_id": sid, "tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": "/w"}
    if fail is not None:
        return {**p, "hook_event_name": "PostToolUseFailure", "error": f"Exit code {fail}\n{stderr}"}
    return {**p, "hook_event_name": "PostToolUse", "tool_response": {"stdout": stdout, "stderr": stderr}}


def skill(name, sid="s1"):
    return {"session_id": sid, "hook_event_name": "PostToolUse", "tool_name": "Skill", "tool_input": {"skill": name},
            "tool_response": {"success": True}}


STOP = {"session_id": "s1", "hook_event_name": "Stop", "last_assistant_message": "secret reply"}
REJECT = '{"statusCode":400,"error":"Bad Request","message":"[request body.panels.0]: expected \\"type\\" ... got [\\"lens\\"]"}'
OK = '{"id":"b5b935c7-0e7c-464c-91d5-e4027e9d0204"}'
POST = 'curl -s -X POST "$KIBANA_URL/api/dashboards" -H "Authorization: ApiKey $KIBANA_API_KEY" -d @/tmp/acme-d.json'

SESSION = [
    bash("ls -la"),                                                  # before the skill: never recorded
    {"session_id": "s1", "hook_event_name": "UserPromptExpansion", "expansion_type": "slash_command",
     "command_name": "other-skill", "prompt": "my private prompt"},
    skill(SKILL),
    bash("cat SKILL.md | head -5", stdout="# skill"),
    bash(POST, stdout=REJECT),
    bash("grep -n lens SKILL.md", stdout="12: lens"),
    bash(POST, stdout=REJECT),
    bash(POST.replace("acme-d", "acme-e"), stdout=OK),
    bash(POST, stdout=OK),                                           # accepted again: nothing new
    bash("elastic es bulk --input-file /data/acme.ndjson", stderr="usage: elastic stack es bulk [-h]\n"
         "error: --input-file: invalid JSON", fail=2),
    bash("elastic es bulk --operations '[]'", stdout='{"errors":false}'),
    STOP,
    bash("echo after stop"),                                         # after the episode: never recorded
]


def trace(level, payloads=SESSION):
    state, out = {}, []
    for i, p in enumerate(payloads):
        evs, state = core.observe(p, ts(i), state, {"level": level, "skills": {SKILL: {}}}, info)
        out += evs
    return out


@pytest.mark.parametrize("level", ["L0", "L1", "L1v", "L2"])
def test_records_only_inside_the_episode_and_never_prompts(level):
    evs = trace(level)
    flat = json.dumps(evs)
    assert [e["type"] for e in evs][0] == "skill_load" and evs[-1]["type"] == "end"
    assert "ls -la" not in flat and "after stop" not in flat and "my private prompt" not in flat
    assert "secret reply" not in flat and "other-skill" not in flat
    keys = [i["key"] for e in evs if e["type"] == "call" for i in e["invocations"]]
    assert keys.count(core.norm_key("POST /api/dashboards", VOCAB) if level != "L2" else "POST /api/dashboards") == 3


def test_failed_and_recovery_carry_text_first_successes_do_not():
    evs = [e for e in trace("L1") if e["type"] == "call"]
    by_cmd = [("command" in e, [(i["key"], i["failed"], i["first"]) for i in e["invocations"]]) for e in evs]
    assert by_cmd[0] == (False, [("cat x", False, True), ("head", False, True)])
    assert by_cmd[1][0] and ("POST /api/dashboards", True, True) in by_cmd[1][1]
    rejected = evs[1]
    assert rejected["error"]["status"] == 400 and "panels.0" in rejected["error"]["names"]
    assert "acme" not in json.dumps(evs)


def scored(records):
    events = [capture.normalize(r["ts"], r["payload"]) for r in records]
    events = [e for e in events if e is not None]
    eps = capture.episodes(events, REF)
    return [s["detail"] for ep in eps for s in evaluation.evaluate(ep)]


def originals():
    return [{"ts": ts(i), "payload": p} for i, p in enumerate(SESSION)]


@pytest.mark.parametrize("level", ["L0", "L1", "L1v", "L2"])
def test_adapter_scores_the_same_failures_as_the_full_capture(level):
    full = scored(originals())
    reduced = scored(adapter.records(trace(level)))
    assert len(full) == len(reduced) == 1
    norm = (lambda k: k) if level == "L2" else (lambda k: core.norm_key(k, VOCAB))
    assert {norm(g) for g in full[0]["failed_groups"]} == set(reduced[0]["failed_groups"])
    assert "POST /api/dashboards" in full[0]["failed_groups"] and "elastic es bulk" in full[0]["failed_groups"]



def test_hook_is_silent_and_never_fails(tmp_path):
    hook = REPO / "tracer" / "hook.py"
    for stdin, cfg in (("not json", "{}"), ("{}", "not json"), (json.dumps(skill(SKILL)), '{"level": "L9"}')):
        (tmp_path / "c.json").write_text(cfg)
        r = subprocess.run([sys.executable, str(hook), str(tmp_path / "c.json")], input=stdin,
                           capture_output=True, text=True)
        assert (r.returncode, r.stdout, r.stderr) == (0, "", "")


def test_keys_keep_skill_words_after_the_agent_cds_into_the_skill(tmp_path):
    from tracer import skills
    sd = tmp_path / "project" / ".claude" / "skills" / SKILL
    (sd / "scripts").mkdir(parents=True)
    (sd / "SKILL.md").write_text("version: 0.2.2\nRun `node scripts/kibana-dashboards.js dashboard create`.\n")
    (sd / "scripts" / "kibana-dashboards.js").write_text("// dashboard create\n")
    cfg = {"level": "L1", "skills": {SKILL: {}}}
    load = {**skill(SKILL), "cwd": str(tmp_path / "project")}
    run = {**bash("node scripts/kibana-dashboards.js dashboard create --file x.json", stderr="usage: node", fail=2),
           "cwd": str(sd)}
    state, evs = {}, []
    for i, p in enumerate((load, run)):
        got, state = core.observe(p, ts(i), state, cfg, lambda n, pl, d=None: skills.info(n, pl, cfg, d))
        evs += got
    assert evs[0]["hash"] and evs[1]["hash"] == evs[0]["hash"]
    assert evs[1]["invocations"][0]["key"] == "node scripts/kibana-dashboards.js dashboard create"


def test_hook_writes_ndjson_across_processes(tmp_path):
    cfg = {"level": "L1", "skills": {SKILL: {}}, "out": str(tmp_path / "t.ndjson"), "state_dir": str(tmp_path / "st")}
    (tmp_path / "c.json").write_text(json.dumps(cfg))
    for p in SESSION:
        subprocess.run([sys.executable, str(REPO / "tracer" / "hook.py"), str(tmp_path / "c.json")],
                       input=json.dumps(p), capture_output=True, text=True, check=True)
    evs = adapter.read(tmp_path / "t.ndjson")
    assert [e["type"] for e in evs][:1] == ["skill_load"] and evs[-1] == {**evs[-1], "type": "end", "reason": "stop"}
    assert sum(e["type"] == "call" for e in evs) == sum(e["type"] == "call" for e in trace("L1"))
