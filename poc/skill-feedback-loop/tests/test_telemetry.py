import json
import time

from hypothesis import given, strategies as st

from helpers import (call_ev, clean_session, drift_session, end_ev, hook_streams, load_ev, skill_ref,
                     ts)
from skillloop import invariants, schemas, telemetry

SKILL = skill_ref()


def episodes_of(events, tier=1, **kw):
    return telemetry.assemble(events, SKILL, tier, **kw)


# ---- T1 ----------------------------------------------------------------------------------------

def test_T1_clean_session_episode_is_complete():
    (ep,) = episodes_of(clean_session())
    assert invariants.t1([ep], SKILL["content_hash"]) == []
    assert ep["status"] == "ok" and ep["end_reason"] == "session_end"
    assert [c["seq"] for c in ep["tool_calls"]] == [0, 1, 2, 3]
    assert ep["skill"] == SKILL


@given(hook_streams(), st.sampled_from([0, 1]))
def test_T1_every_assembled_episode_is_complete(events, tier):
    eps = episodes_of(events, tier)
    assert invariants.t1(eps, SKILL["content_hash"]) == []


def test_T1_predicate_rejects_incomplete_episode():
    (ep,) = episodes_of(clean_session())
    del ep["skill"]["content_hash"]
    assert invariants.t1([ep], SKILL["content_hash"]) != []


# ---- T2 ----------------------------------------------------------------------------------------

LEAKS = ["/tmp/u.ndjson", "load users.csv", '"s1"', "out"]


def test_T2_tier0_episode_carries_only_allowlisted_fields():
    (ep,) = episodes_of(clean_session(), tier=0)
    assert invariants.t2([ep]) == []
    blob = json.dumps(ep)
    for leak in LEAKS:
        assert leak not in blob
    assert all("command" not in c for c in ep["tool_calls"])


@given(hook_streams())
def test_T2_all_tier0_episodes_are_allowlisted(events):
    assert invariants.t2(episodes_of(events, tier=0)) == []


def test_T2_tier1_keeps_detail_so_the_check_is_not_vacuous():
    (ep,) = episodes_of(clean_session(), tier=1)
    assert ep["session_id"] == "s1" and ep["tool_calls"][2]["command"].startswith("elastic es bulk")
    assert invariants.t2([ep]) == []


def test_T2_schema_rejects_tier0_with_forbidden_fields():
    (ep,) = episodes_of(clean_session(), tier=0)
    assert schemas.errors(ep) == []
    for field, value in [("args", "x"), ("output", "x"), ("session_id", "s1")]:
        bad = {**ep, field: value}
        assert schemas.errors(bad) != [], field
    bad = json.loads(json.dumps(ep))
    bad["tool_calls"][0]["command"] = "elastic es info"
    assert schemas.errors(bad) != []


def test_T2_predicate_rejects_leaky_tier0():
    (ep,) = episodes_of(clean_session(), tier=0)
    ep["tool_calls"][0]["command"] = "elastic es info"
    assert invariants.t2([ep]) != []


# ---- T3 ----------------------------------------------------------------------------------------

class Boom(BaseException):
    pass


def sinks():
    def raising(_):
        raise RuntimeError("sink down")

    def raising_value(_):
        raise ValueError("bad")

    def slow(_):
        time.sleep(1.0)

    return st.sampled_from([raising, raising_value, slow, lambda e: None])


@given(st.one_of(st.none(), st.integers(), st.text(), st.dictionaries(st.text(), st.integers())), sinks())
def test_T3_capture_never_raises_or_blocks(event, sink):
    start = time.monotonic()
    result = telemetry.capture(event, consent=True, sink=sink, timeout=0.05)
    assert isinstance(result, bool)
    assert time.monotonic() - start < 0.05 + 0.25


def test_T3_fast_sink_receives_event():
    got = []
    assert telemetry.capture({"a": 1}, consent=True, sink=got.append, timeout=0.5) is True
    assert got == [{"a": 1}]


# ---- T4 ----------------------------------------------------------------------------------------

@given(st.one_of(st.none(), st.just(False), st.integers(), st.text(), st.just(1.0)))
def test_T4_no_consent_means_zero_events(consent):
    calls = []
    assert telemetry.capture({"a": 1}, consent=consent, sink=calls.append, timeout=0.2) is False
    assert calls == []


def test_T4_explicit_consent_delivers():
    calls = []
    assert telemetry.capture({"a": 1}, consent=True, sink=calls.append, timeout=0.5) is True
    assert calls == [{"a": 1}]


# ---- boundary rule (supporting, not an invariant) -----------------------------------------------

def test_boundary_next_skill_ends_episode_at_next_load():
    evs = [load_ev(0), call_ev(1, "elastic es info"), load_ev(2, skill="other-skill"),
           call_ev(3, "other"), load_ev(4), call_ev(5, "elastic es count --index u"), end_ev(6)]
    a, b = episodes_of(evs)
    assert (a["end_reason"], a["ended_at"], len(a["tool_calls"])) == ("next_skill", ts(2), 1)
    assert (b["end_reason"], b["ended_at"], len(b["tool_calls"])) == ("session_end", ts(6), 1)


def test_boundary_reload_of_same_skill_starts_new_episode():
    evs = [load_ev(0), call_ev(1, "elastic es info"), load_ev(2), call_ev(3, "elastic es info"), end_ev(4)]
    assert len(episodes_of(evs)) == 2


def test_boundary_idle_gap_ends_episode_and_orphans_later_calls():
    evs = [load_ev(0), call_ev(1, "elastic es info"), call_ev(1 + 2000, "elastic es count --index u"),
           end_ev(2005)]
    (ep,) = episodes_of(evs)
    assert (ep["end_reason"], ep["ended_at"], ep["status"], len(ep["tool_calls"])) == (
        "idle", ts(1), "abandoned", 1)


def test_boundary_unterminated_episode_is_open_unless_now_is_past_idle():
    evs = [load_ev(0), call_ev(1, "elastic es info")]
    assert episodes_of(evs) == []
    assert episodes_of(evs, now=ts(100)) == []
    (ep,) = episodes_of(evs, now=ts(5000))
    assert ep["end_reason"] == "idle"


def test_boundary_sessions_do_not_mix():
    evs = clean_session("s1", 0) + drift_session("s2", 0)
    evs.sort(key=lambda e: e["ts"])
    by_session = {e["session_id"]: e for e in episodes_of(evs)}
    assert [c["exit_code"] for c in by_session["s1"]["tool_calls"]] == [0, 0, 0, 0]
    assert 2 in [c["exit_code"] for c in by_session["s2"]["tool_calls"]]


def test_boundary_error_status_when_last_call_fails():
    evs = [load_ev(0), call_ev(1, "elastic es bulk --index u", exit_code=2), end_ev(2)]
    (ep,) = episodes_of(evs)
    assert ep["status"] == "error"


@given(hook_streams())
def test_boundary_episodes_never_overlap_and_calls_attributed_once(events):
    eps = episodes_of(events)
    for sid in {e["session_id"] for e in eps}:
        mine = sorted((e for e in eps if e["session_id"] == sid), key=lambda e: e["started_at"])
        for earlier, later in zip(mine, mine[1:]):
            assert earlier["ended_at"] <= later["started_at"]
    calls = sum(len(e["tool_calls"]) for e in eps)
    assert calls <= sum(1 for ev in events if ev["event"] == "tool_call")
    for e in eps:
        assert e["started_at"] <= e["ended_at"]
