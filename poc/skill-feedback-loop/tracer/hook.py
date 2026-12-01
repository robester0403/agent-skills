#!/usr/bin/env python3
"""Claude Code hook entry: `python3 <dir>/tracer/hook.py <config.json>` on PostToolUse,
PostToolUseFailure, Stop and UserPromptExpansion. Reads one payload on stdin, appends trace events
to the configured NDJSON file. Prints nothing, always exits 0, and swallows every error, so it can
never block or steer the agent.

config.json: {"level": "L0" | "L1" | "L1v" | "L2", "skills": {"<name>": {"dir"?: path}},
              "out": "<file.ndjson>", "state_dir": "<dir>"}
"""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main(argv: list[str]) -> int:
    try:
        import fcntl

        from tracer import core, skills
        cfg = json.loads(Path(argv[1]).read_text())
        if cfg.get("level") not in ("L0", "L1", "L1v", "L2"):
            return 0
        payload = json.loads(sys.stdin.read())
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        state_dir = Path(cfg["state_dir"])
        state_dir.mkdir(parents=True, exist_ok=True)
        ref = core.session_ref(payload.get("session_id"))
        sp = state_dir / f"{ref}.json"
        with open(state_dir / f"{ref}.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = json.loads(sp.read_text()) if sp.exists() else {}
            events, new = core.observe(payload, ts, state, cfg, lambda n, p, d=None: skills.info(n, p, cfg, d))
            if new != state:
                sp.write_text(json.dumps(new))
            if events:
                out = Path(cfg["out"])
                out.parent.mkdir(parents=True, exist_ok=True)
                with open(out, "a") as f:
                    f.write("".join(json.dumps(e, separators=(",", ":")) + "\n" for e in events))
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
