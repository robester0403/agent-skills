from hypothesis import given

from helpers import call_ev, clean_session, drift_session, end_ev, hook_streams, load_ev, skill_ref
from skillloop import evaluation, invariants, telemetry

SKILL = skill_ref()


def scored(events, tier=1):
    eps = telemetry.assemble(events, SKILL, tier)
    scores = [s for e in eps for s in evaluation.evaluate(e)]
    return eps, scores


def test_first_attempt_success_is_one_for_clean_episode():
    (ep,), (sc,) = scored(clean_session())
    assert sc["evaluator"] == {"name": "first_attempt_success", "version": "5", "kind": "code"}
    assert sc["value"] == 1.0 and sc["detail"]["failed_groups"] == []


def test_first_attempt_success_counts_first_failure_even_when_task_recovers():
    (ep,), (sc,) = scored(drift_session())
    assert ep["status"] == "ok"
    assert sc["value"] < 1.0
    assert sc["detail"]["failed_groups"] == ["elastic es bulk"]


def test_first_attempt_success_ignores_later_retry_failures():
    evs = [load_ev(0), call_ev(1, "elastic es bulk --index u --file f"),
           call_ev(2, "elastic es bulk --index u --file f", exit_code=1), end_ev(3)]
    _, (sc,) = scored(evs)
    assert sc["value"] == 1.0


# ---- E1 ----------------------------------------------------------------------------------------

@given(hook_streams())
def test_E1_every_score_is_attributable(events):
    eps, scores = scored(events)
    assert invariants.e1(eps + scores) == []


def test_E1_predicate_rejects_orphan_and_mismatched_scores():
    (ep,), (sc,) = scored(clean_session())
    assert invariants.e1([sc]) != []                       # episode missing from log
    other = {**sc, "skill": {**sc["skill"], "version": "9.9.9"}}
    assert invariants.e1([ep, other]) != []                # skill differs from the episode's
    nameless = {**sc, "evaluator": {"name": "x", "version": "", "kind": "code"}}
    assert invariants.e1([ep, nameless]) != []
    suite = {**sc, "subject": {"kind": "suite_run", "id": "run-1"}}
    assert invariants.e1([ep, suite]) == []


# ---- detect ------------------------------------------------------------------------------------

def sessions(builder, n):
    evs = []
    for i in range(n):
        evs += builder(f"s{i}", i * 100)
    return scored(evs)


def test_detect_needs_min_episodes():
    eps, scores = sessions(drift_session, 2)
    assert evaluation.detect(eps, scores, min_episodes=3, threshold=0.5) is None


def test_detect_threshold():
    evs = drift_session("a", 0) + clean_session("b", 100) + clean_session("c", 200) + clean_session("d", 300)
    eps, scores = scored(evs)
    assert evaluation.detect(eps, scores, min_episodes=3, threshold=0.5) is None
    f = evaluation.detect(eps, scores, min_episodes=3, threshold=0.25)
    assert f["instruction"] == "elastic es bulk" and f["failure_rate"] == 0.25


def test_detect_ignores_tier0():
    evs = []
    for i in range(5):
        evs += drift_session(f"s{i}", i * 100)
    eps, scores = scored(evs, tier=0)
    assert evaluation.detect(eps, scores, min_episodes=3, threshold=0.5) is None
