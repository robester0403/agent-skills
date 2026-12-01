"""Calling a model from the reviewers: headless `claude -p` with no tools, and reading its answer."""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile

ISOLATION = ["--tools", "", "--setting-sources", "project", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
             "--disable-slash-commands", "--no-session-persistence"]


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def numbered(text: str, max_lines: int) -> tuple:
    lines = text.split("\n")
    body = "\n".join(f"{i}: {l}" for i, l in enumerate(lines[:max_lines], 1))
    return body, min(len(lines), max_lines)


def parse_findings(result_text: str) -> list:
    s = result_text.strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s)
    for cand in (s, s[s.find("["): s.rfind("]") + 1] if "[" in s else ""):
        try:
            v = json.loads(cand)
        except ValueError:
            continue
        if isinstance(v, list):
            return [x for x in v if isinstance(x, dict)]
    return []


def claude_runner(prompt: str, model: str) -> tuple:
    """(result text, cost_usd, raw stdout). Headless claude with no tools, in a neutral directory."""
    with tempfile.TemporaryDirectory(prefix="lintrev-") as cwd:
        env = {**os.environ, "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
        p = subprocess.run(["claude", "-p", "--model", model, "--output-format", "json", *ISOLATION],
                           input=prompt, capture_output=True, text=True, cwd=cwd, env=env, timeout=600)
    try:
        j = json.loads(p.stdout)
    except ValueError:
        return "", 0.0, p.stdout + p.stderr
    return j.get("result", ""), float(j.get("total_cost_usd") or 0.0), p.stdout
