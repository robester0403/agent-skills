"""Executable form of spec/invariants.md for the log-shaped invariants. Each returns a list of
violations; an empty list means the invariant holds."""
from skillloop import schemas

TIER0_FIELDS = {"kind", "episode_id", "skill", "tier", "runtime", "started_at", "ended_at",
                "end_reason", "status", "tool_calls", "tokens"}
TIER0_TOOL_CALL_FIELDS = {"seq", "tool", "exit_code", "error_class", "duration_ms"}
GATE_IDS = ("G1", "G2", "G3", "G4", "G5", "G6")


def _of(log, kind):
    return [r for r in log if r["kind"] == kind]


def t1(episodes: list, expected_hash: str | None = None) -> list[str]:
    out = []
    for e in episodes:
        out += [f"{e.get('episode_id')}: {m}" for m in schemas.errors(e)]
        sk = e.get("skill") or {}
        for field in ("name", "version", "content_hash"):
            if not sk.get(field):
                out.append(f"{e.get('episode_id')}: skill.{field} missing")
        if e.get("tier") not in (0, 1):
            out.append(f"{e.get('episode_id')}: tier missing")
        if not (e.get("started_at") and e.get("ended_at") and e.get("status")):
            out.append(f"{e.get('episode_id')}: start/end/status missing")
        elif e["ended_at"] < e["started_at"]:
            out.append(f"{e.get('episode_id')}: ends before it starts")
        if expected_hash and sk.get("content_hash") != expected_hash:
            out.append(f"{e.get('episode_id')}: content hash differs from the installed skill")
    return out


def t2(log: list) -> list[str]:
    out = []
    for e in _of(log, "episode"):
        if e["tier"] != 0:
            continue
        extra = set(e) - TIER0_FIELDS
        if extra:
            out.append(f"{e['episode_id']}: tier 0 carries {sorted(extra)}")
        for c in e["tool_calls"]:
            extra = set(c) - TIER0_TOOL_CALL_FIELDS
            if extra:
                out.append(f"{e['episode_id']}: tier 0 tool call carries {sorted(extra)}")
    return out


def e1(log: list) -> list[str]:
    episodes = {}
    for e in _of(log, "episode"):
        episodes.setdefault(e["episode_id"], []).append(e)
    out = []
    for s in _of(log, "score"):
        out += [f"{s.get('score_id')}: {m}" for m in schemas.errors(s)]
        ev = s.get("evaluator") or {}
        if not ev.get("name") or not ev.get("version"):
            out.append(f"{s.get('score_id')}: evaluator name/version missing")
        sub = s.get("subject") or {}
        if sub.get("kind") == "episode":
            found = episodes.get(sub.get("id"), [])
            if len(found) != 1:
                out.append(f"{s.get('score_id')}: subject episode {sub.get('id')!r} found {len(found)} times")
            elif found[0]["skill"] != s.get("skill"):
                out.append(f"{s.get('score_id')}: skill differs from its episode's")
        elif sub.get("kind") == "suite_run":
            if not sub.get("id"):
                out.append(f"{s.get('score_id')}: suite run id missing")
        else:
            out.append(f"{s.get('score_id')}: subject missing")
    return out


def v3(log: list) -> list[str]:
    passed: dict = {}
    for g in _of(log, "gate_result"):
        passed.setdefault(g["proposal_id"], {})[g["gate"]] = g["passed"] and passed.get(
            g["proposal_id"], {}).get(g["gate"], True)
    out = []
    for v in _of(log, "version"):
        out += [f"version {v['skill'].get('version')}: {m}" for m in schemas.errors(v)]
        if v["proposed_by"] != "system":
            continue
        if not str(v.get("approved_by", "")).strip():
            out.append(f"{v['skill']['version']}: system version without approver")
        got = passed.get(v.get("proposal_id"), {})
        if sorted(got) != list(GATE_IDS) or not all(got.values()):
            out.append(f"{v['skill']['version']}: gates G1..G6 not all present and passed")
    return out


def is_prefix(before: list, after: list) -> bool:
    return len(after) >= len(before) and all(a == b for a, b in zip(before, after))


def h1(log: list) -> list[str]:
    episodes = {e["episode_id"] for e in _of(log, "episode")}
    proposals = {p["proposal_id"]: p for p in _of(log, "proposal")}
    out = []
    seen: list = []
    for v in _of(log, "version"):
        name, h = v["skill"]["name"], v["skill"]["content_hash"]
        if v["proposed_by"] == "human":
            if not v.get("git_sha"):
                out.append(f"{name} {h[:15]}: human version without git_sha")
        else:
            p = proposals.get(v.get("proposal_id"))
            if p is None:
                out.append(f"{name} {h[:15]}: proposal missing")
            else:
                if p["candidate_hash"] != h or p["base_hash"] != v.get("parent_hash"):
                    out.append(f"{name} {h[:15]}: proposal hashes do not match the version")
                gone = [e for e in p["evidence_episode_ids"] if e not in episodes]
                if gone:
                    out.append(f"{name} {h[:15]}: evidence episodes missing {gone}")
        parent = v.get("parent_hash")
        if parent and not any(s["skill"]["name"] == name and s["skill"]["content_hash"] == parent for s in seen):
            out.append(f"{name} {h[:15]}: parent {parent[:15]} is not an earlier version")
        seen.append(v)
    return out


def h2(log: list, groups: dict) -> list[str]:
    out = []
    for kind, key in (("episode", "episodes"), ("score", "scores")):
        records = _of(log, kind)
        placed = [(h, r) for h, g in groups.items() for r in g[key]]
        if len(placed) != len(records):
            out.append(f"{key}: {len(records)} in log, {len(placed)} grouped")
        for h, r in placed:
            if r["skill"]["content_hash"] != h:
                out.append(f"{key}: {r.get('episode_id') or r.get('score_id')} filed under the wrong hash")
        ids = [id(r) for _, r in placed]
        if len(set(ids)) != len(ids):
            out.append(f"{key}: a record appears in more than one group")
    return out
