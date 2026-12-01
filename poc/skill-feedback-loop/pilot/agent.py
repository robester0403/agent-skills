"""Launching `claude -p` and reading its stream. The task agents' command is `workspace.run_command`."""
import json
import subprocess
import time
from pathlib import Path
from typing import Callable

TIMEOUT_S = 900


def claude_version() -> str:
    return subprocess.run(["claude", "--version"], capture_output=True, text=True).stdout.strip()


def launch(cmd: list[str], env: dict, cwd: Path, stream_path: Path, *,
           follow: Path | None = None, on_line: Callable[[str], None] | None = None,
           timeout: float = TIMEOUT_S) -> int | None:
    """Run to completion with stdout going straight to `stream_path`. While it runs, new lines of
    `follow` (the CLI's audit log) are passed to `on_line`. Returns the exit code, None on timeout."""
    seen = 0

    def drain():
        nonlocal seen
        if follow is None or on_line is None or not follow.exists():
            return
        lines = follow.read_text().splitlines()
        for line in lines[seen:]:
            on_line(line)
        seen = len(lines)

    with open(stream_path, "w") as out, open(stream_path.with_suffix(".stderr"), "w") as err:
        p = subprocess.Popen(cmd, env=env, cwd=cwd, stdout=out, stderr=err, stdin=subprocess.DEVNULL)
        deadline = time.monotonic() + timeout
        while p.poll() is None:
            if time.monotonic() > deadline:
                p.kill()
                p.wait()
                drain()
                return None
            drain()
            time.sleep(0.2)
        drain()
        return p.returncode


def stream_events(stream_path: Path) -> list[dict]:
    out = []
    for line in stream_path.read_text().splitlines():
        if line.startswith("{"):
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


def model_of(events: list[dict]) -> str | None:
    init = next((e for e in events if e.get("subtype") == "init"), None)
    return init.get("model") if init else None


def result_event(events: list[dict]) -> dict | None:
    return next((e for e in reversed(events) if e.get("type") == "result"), None)
