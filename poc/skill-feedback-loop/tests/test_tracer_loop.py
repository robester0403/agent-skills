"""`python -m tracer.loop`: tracer NDJSON in, a pending proposal bundle out. Synthetic traces made by
the tracer's own logic from made-up hook payloads; the proposer is a stand-in, so no agent runs."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from tracer import core, loop, skills

SKILL = "kibana-dashboards"
SKILL_MD = ("---\nname: kibana-dashboards\nversion: 0.2.2\n---\n"
            "Create a dashboard with curl -X POST \"$KIBANA_URL/api/dashboards\" and panels of type lens.\n"
            "Use a donut chart with donut_hole for ratios.\n"
            "Load data with elastic es bulk --operations.\n")
REF_MD = "# Panels\nPanel types: lens, markdown.\n"
REJECT = '{"statusCode":400,"error":"Bad Request","message":"[request body.panels.0]: expected \\"type\\" to be one of [\\"vis\\"] but got [\\"lens\\"]"}'
OK = '{"id":"b5b935c7-0e7c-464c-91d5-e4027e9d0204"}'
POST_LENS = 'curl -s -X POST "$KIBANA_URL/api/dashboards" -H "Authorization: ApiKey $KIBANA_API_KEY" -d \'{"panels":[{"type":"lens"}]}\''
POST_VIS = POST_LENS.replace('"lens"', '"vis"')
BULK_BAD = "elastic es bulk --input-file /data/acme.ndjson"
T0 = datetime(2026, 12, 1, 10, tzinfo=timezone.utc)


def bash(cmd, stdout="", stderr="", fail=None):
    p = {"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": "/w"}
    if fail is not None:
        return {**p, "hook_event_name": "PostToolUseFailure", "error": f"Exit code {fail}\n{stderr}"}
    return {**p, "hook_event_name": "PostToolUse", "tool_response": {"stdout": stdout, "stderr": stderr}}


LOAD = {"hook_event_name": "PostToolUse", "tool_name": "Skill", "tool_input": {"skill": SKILL}, "tool_response": {}}
STOP = {"hook_event_name": "Stop"}
BEFORE = [LOAD, bash(POST_LENS, stdout=REJECT), bash(POST_VIS, stdout=OK), STOP]
AFTER_CLEAN = [LOAD, bash(POST_VIS, stdout=OK), STOP]
AFTER_RESIDUAL = [LOAD, bash(POST_VIS, stdout=OK),
                  bash(BULK_BAD, stderr="usage: elastic stack es bulk [-h]\nerror: --input-file: unknown option", fail=2), STOP]
AFTER_STILL = BEFORE


def make_skill(root, skill_md=SKILL_MD):
    d = root / SKILL
    (d / "references").mkdir(parents=True)
    (d / "SKILL.md").write_text(skill_md)
    (d / "references" / "panels.md").write_text(REF_MD)
    return d


def write_traces(path, skill_dir, payloads, sessions=3, level="L1v"):
    """What the hook would have written for `sessions` sessions that each sent `payloads`."""
    cfg = {"level": level, "skills": {SKILL: {"dir": str(skill_dir)}}}
    lines, t = [], T0
    for s in range(sessions):
        state = {}
        for p in payloads:
            t += timedelta(seconds=5)
            got, state = core.observe({**p, "session_id": f"session-{s}"}, t.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), state, cfg,
                                      lambda n, pl, d=None: skills.info(n, pl, cfg, d))
            lines += [json.dumps(e) + "\n" for e in got]
    path.write_text("".join(lines))
    return path


def stand_in_proposer(new_skill_md):
    def launch(cmd, env, cwd, stream, timeout):
        assert "--max-budget-usd" in cmd
        assert json.loads((cwd / "finding.json").read_text())["finding"]["instruction"] == "POST /api/dashboards"
        (cwd / SKILL / "SKILL.md").write_text(new_skill_md)
        stream.write_text(json.dumps({"type": "result", "result": "changed the panel type", "total_cost_usd": 0.2}) + "\n")
        return 0
    return launch


FIXED_MD = SKILL_MD.replace("panels of type lens", "panels of type vis")
DROPPED_MD = FIXED_MD.replace("Use a donut chart with donut_hole for ratios.",
                              "Donut charts are not supported: do not add donut_hole, use a plain pie.")


@pytest.fixture
def base(tmp_path):
    d = make_skill(tmp_path / "skills")
    return d, write_traces(tmp_path / "before.ndjson", d, BEFORE)


def bundle(out):
    return json.loads((out / "pending.json").read_text())


def test_detects_from_traces_and_writes_a_pending_bundle_without_proposing(tmp_path, base):
    skill_dir, traces = base
    out = tmp_path / "bundle"
    b = loop.run(skill_dir, [traces], out)
    assert b["status"] == loop.PENDING and b["approval"] is None
    f = b["finding"]
    assert (f["instruction"], f["failure_rate"], f["n_episodes"]) == ("POST /api/dashboards", 1.0, 3)
    assert f["content_hash"] == skills.info(SKILL, {}, {"skills": {SKILL: {"dir": str(skill_dir)}}})["hash"]
    calls = [c for e in b["evidence"] for c in e["failing_calls"]]
    assert len(calls) == 3 and "lens" in calls[0]["command"]
    # L1v keeps the rejection's field path and the skill's own words; "vis" is not one, so it is masked
    text = calls[0]["stdout"] + calls[0]["stderr"]
    assert "panels.0" in text and "lens" in text and '"vis"' not in text
    assert b["proposal"] is None and b["verify"] == {"status": "not_run"}
    assert bundle(out) == b


def test_no_finding_writes_no_bundle(tmp_path):
    d = make_skill(tmp_path / "skills")
    traces = write_traces(tmp_path / "t.ndjson", d, AFTER_CLEAN)
    assert loop.run(d, [traces], tmp_path / "out") is None
    assert not (tmp_path / "out" / "pending.json").exists()


def test_traces_of_another_skill_version_are_not_scored_against_this_one(tmp_path, base):
    skill_dir, traces = base
    (skill_dir / "SKILL.md").write_text(FIXED_MD)
    with pytest.raises(SystemExit, match="no trace matches"):
        loop.run(skill_dir, [traces], tmp_path / "out")


def test_propose_edits_a_copy_and_flags_a_removed_feature(tmp_path, base):
    skill_dir, traces = base
    out = tmp_path / "bundle"
    b = loop.run(skill_dir, [traces], out, propose=loop.ProposeOptions(cap_usd=0.5, launch=stand_in_proposer(DROPPED_MD)))
    assert (skill_dir / "SKILL.md").read_text() == SKILL_MD
    p = b["proposal"]
    assert p["files_changed"] == ["SKILL.md"] and p["cost_usd"] == 0.2
    assert (out / p["diff_file"]).read_text().count("+") >= 1
    assert (out / p["candidate_dir"] / "SKILL.md").read_text() == DROPPED_MD
    w = {x["kind"]: x for x in b["warnings"]}
    assert "not supported" in w["feature_removal"]["lines"][0] and w["feature_removal"]["heuristic"] is True


def test_a_plain_fix_raises_no_feature_removal_warning(tmp_path, base):
    skill_dir, traces = base
    b = loop.run(skill_dir, [traces], tmp_path / "b", propose=loop.ProposeOptions(cap_usd=0.5, launch=stand_in_proposer(FIXED_MD)))
    assert b["warnings"] == []


def test_removal_heuristic_reads_added_lines_only():
    diff = "--- a/SKILL.md\n+++ b/SKILL.md\n-Donut holes are not supported.\n+Set styling.donut_hole.\n+Use `vis`, not `lens`.\n"
    assert loop.removal_lines(diff) == []
    assert loop.removal_lines("+This option is no longer accepted.\n+Do not add `anchor`.\n") == [
        "This option is no longer accepted.", "Do not add `anchor`."]


def proposed(tmp_path, base, new_md=FIXED_MD):
    skill_dir, traces = base
    out = tmp_path / "bundle"
    b = loop.run(skill_dir, [traces], out, propose=loop.ProposeOptions(cap_usd=0.5, launch=stand_in_proposer(new_md)))
    return out, out / b["proposal"]["candidate_dir"]


def test_verify_says_stopped_when_the_finding_no_longer_fails(tmp_path, base):
    out, cand = proposed(tmp_path, base)
    v = loop.verify(out, [write_traces(tmp_path / "after.ndjson", cand, AFTER_CLEAN)])["verify"]
    assert v["status"] == "stopped" and v["finding_failed_episodes"] == 0 and v["finding_episodes"] == 3
    assert v["changed_files_opened"] == {"SKILL.md": "yes"}


def test_verify_says_still_failing(tmp_path, base):
    out, cand = proposed(tmp_path, base)
    v = loop.verify(out, [write_traces(tmp_path / "after.ndjson", cand, AFTER_STILL)])["verify"]
    assert v["status"] == "still_failing" and v["finding_failed_episodes"] == 3


def test_verify_names_rejections_no_finding_covers(tmp_path, base):
    out, cand = proposed(tmp_path, base)
    b = loop.verify(out, [write_traces(tmp_path / "after.ndjson", cand, AFTER_RESIDUAL)])
    assert b["verify"]["status"] == "stopped"
    w = {x["kind"]: x for x in b["warnings"]}
    assert list(w["residual_rejections"]["instructions"]) == ["elastic es bulk"]
    assert w["residual_rejections"]["instructions"]["elastic es bulk"] == {
        "episodes": 3, "rejected": 3, "before": {"episodes": 0, "rejected": 0}}


def test_verify_ignores_traces_of_the_old_skill(tmp_path, base):
    skill_dir, traces = base
    out, _ = proposed(tmp_path, base)
    v = loop.verify(out, [traces])["verify"]
    assert v["status"] == "no_runs_on_candidate"


def raw_capture(path, payloads, sessions=3):
    """The pilot's full capture format: one {"ts", "payload"} line per hook event."""
    lines, t = [], T0
    for s in range(sessions):
        for p in payloads:
            t += timedelta(seconds=5)
            lines.append(json.dumps({"ts": t.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "payload": {**p, "session_id": f"s{s}"}}) + "\n")
    path.write_text("".join(lines))
    return path


def test_a_change_in_a_file_no_run_opened_makes_verify_inconclusive(tmp_path, base):
    skill_dir, traces = base

    def launch(cmd, env, cwd, stream, timeout):
        (cwd / SKILL / "references" / "panels.md").write_text("# Panels\nPanel types: vis, markdown.\n")
        stream.write_text(json.dumps({"type": "result", "result": "ok", "total_cost_usd": 0.1}) + "\n")
        return 0
    out = tmp_path / "bundle"
    loop.run(skill_dir, [traces], out, propose=loop.ProposeOptions(cap_usd=0.5, launch=launch))
    v = loop.verify(out, [raw_capture(tmp_path / "events.jsonl", AFTER_CLEAN)])["verify"]
    assert v["changed_files_opened"] == {"references/panels.md": "no"} and v["status"] == "inconclusive"
    read = {"hook_event_name": "PostToolUse", "tool_name": "Read", "tool_input": {"file_path": "/w/.claude/skills/x/references/panels.md"},
            "tool_response": {}}
    v = loop.verify(out, [raw_capture(tmp_path / "events2.jsonl", [LOAD, read, *AFTER_CLEAN[1:]])])["verify"]
    assert v["changed_files_opened"] == {"references/panels.md": "yes"} and v["status"] == "stopped"
    v = loop.verify(out, [write_traces(tmp_path / "after.ndjson", out / "candidate" / SKILL, AFTER_CLEAN)])["verify"]
    assert v["changed_files_opened"] == {"references/panels.md": "unknown"} and v["status"] == "stopped"


def test_approve_needs_a_name_and_applies_nothing(tmp_path, base):
    skill_dir, _ = base
    out, cand = proposed(tmp_path, base)
    with pytest.raises(SystemExit):
        loop.approve(out, " ")
    b = loop.approve(out, "A. Maintainer")
    assert b["status"] == loop.APPROVED and b["approval"]["by"] == "A. Maintainer"
    assert b["approval"]["verify_status"] == "not_run"
    assert (skill_dir / "SKILL.md").read_text() == SKILL_MD


def test_approve_refuses_a_bundle_with_no_proposal(tmp_path, base):
    skill_dir, traces = base
    loop.run(skill_dir, [traces], tmp_path / "b")
    with pytest.raises(SystemExit, match="no proposal"):
        loop.approve(tmp_path / "b", "A. Maintainer")


def test_run_refuses_to_overwrite_a_bundle(tmp_path, base):
    skill_dir, traces = base
    loop.run(skill_dir, [traces], tmp_path / "b")
    with pytest.raises(SystemExit, match="already"):
        loop.run(skill_dir, [traces], tmp_path / "b")


def test_cli_runs_the_whole_loop_with_a_rerun_command(tmp_path, base, monkeypatch):
    """One command: detect, propose (stand-in), rerun through the user's command, verify."""
    skill_dir, traces = base
    monkeypatch.setattr(loop.proposer.agent, "launch", stand_in_proposer(FIXED_MD))
    out = tmp_path / "bundle"
    # the rerun command gets the candidate and a trace folder; here it copies traces made in advance
    cand_copy = make_skill(tmp_path / "cand", FIXED_MD)
    ready = write_traces(tmp_path / "ready.ndjson", cand_copy, AFTER_CLEAN)
    rc = loop.main(["run", "--skill", str(skill_dir), "--traces", str(traces), "--out", str(out), "--propose",
                    "--cap-usd", "0.5", "--rerun", f'cp {ready} "$LOOP_TRACE_DIR/"'])
    assert rc == 0
    b = bundle(out)
    assert b["verify"]["status"] == "stopped" and b["status"] == loop.PENDING
    assert loop.main(["approve", "--bundle", str(out), "--by", "A. Maintainer"]) == 0


def test_one_opened_changed_file_is_enough_to_compare(tmp_path, base):
    skill_dir, traces = base

    def launch(cmd, env, cwd, stream, timeout):
        (cwd / SKILL / "SKILL.md").write_text(FIXED_MD)
        (cwd / SKILL / "references" / "panels.md").write_text("# Panels\nPanel types: vis, markdown.\n")
        stream.write_text(json.dumps({"type": "result", "result": "ok", "total_cost_usd": 0.1}) + "\n")
        return 0
    out = tmp_path / "bundle"
    loop.run(skill_dir, [traces], out, propose=loop.ProposeOptions(cap_usd=0.5, launch=launch))
    v = loop.verify(out, [raw_capture(tmp_path / "events.jsonl", AFTER_CLEAN)])["verify"]
    assert v["changed_files_opened"] == {"SKILL.md": "yes", "references/panels.md": "no"} and v["status"] == "stopped"
