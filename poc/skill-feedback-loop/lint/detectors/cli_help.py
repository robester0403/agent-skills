"""Run a pinned @elastic/cli and parse its --help output. No cluster contact."""
from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass, field

from .. import config
from ..core import Cost

OPT = re.compile(r"^\s+(?:-\w,\s+)?(--[\w][\w-]*)(?:\s+(<[^>]*>|\[[^\]]*\]))?")
CMD = re.compile(r"^  (\S+)")
_installed: dict = {}


@dataclass
class Help:
    commands: dict = field(default_factory=dict)  # name or alias -> canonical name
    options: dict = field(default_factory=dict)  # --flag -> takes_value
    raw: str = ""


def parse_help(text: str) -> Help:
    h = Help(raw=text)
    section = ""
    for line in text.split("\n"):
        if line and not line[0].isspace():
            head = line.strip().rstrip(":").lower()
            section = "" if line.startswith("Usage:") else head
            continue
        if not line.strip():
            continue
        if section.startswith("options"):
            m = OPT.match(line)
            if m:
                h.options[m.group(1)] = bool(m.group(2) and m.group(2).startswith("<"))
            continue
        if section and not section.startswith(("arguments", "examples")):
            m = CMD.match(line)
            if m and not line.startswith("   "):
                names = m.group(1).split("|")
                for n in names:
                    h.commands[n] = names[0]
    return h


def binary(version: str, cost: Cost):
    """Path to the pinned CLI binary, installing under $TMPDIR/elastic-cli-<ver> if needed."""
    if version in _installed:
        return _installed[version]
    prefix = config.tmp_root() / f"elastic-cli-{version}"
    exe = prefix / "node_modules" / ".bin" / "elastic"
    if not exe.exists():
        cost.cli_installs += 1
        subprocess.run(
            ["npm", "install", "--prefix", str(prefix), "--no-audit", "--no-fund", f"@elastic/cli@{version}"],
            capture_output=True, text=True, timeout=300,
        )
    _installed[version] = exe if exe.exists() else None
    return _installed[version]


def sandbox_env(version: str) -> dict:
    """Temp config pointing at a dead port, proxies pointed at nothing: dry runs cannot reach a cluster."""
    d = config.tmp_root() / f"lint-cfg-{version}"
    d.mkdir(exist_ok=True)
    rc = d / "rc.yml"
    if not rc.exists():
        rc.write_text(
            "current_context: local\ncontexts:\n  local:\n    elasticsearch:\n"
            "      url: http://127.0.0.1:1\n      auth:\n        api_key: dummy\n"
            "    kibana:\n      url: http://127.0.0.1:1\n      auth:\n        api_key: dummy\n"
        )
        rc.chmod(0o600)
    env = {k: v for k, v in os.environ.items() if not k.upper().endswith("_PROXY")}
    env.update(ELASTIC_CLI_CONFIG_FILE=str(rc), HTTP_PROXY="http://127.0.0.1:1",
               HTTPS_PROXY="http://127.0.0.1:1", NO_COLOR="1", CI="1")
    return env


_help_cache: dict = {}


def get_help(version: str, words: tuple, cost: Cost):
    key = (version, words)
    if key in _help_cache:
        cost.cache_hits += 1
        return _help_cache[key]
    exe = binary(version, cost)
    if exe is None:
        return None
    cost.cli_help_calls += 1
    p = subprocess.run([str(exe), *words, "--help"], capture_output=True, text=True,
                       timeout=30, env=sandbox_env(version), stdin=subprocess.DEVNULL)
    _help_cache[key] = parse_help(p.stdout or p.stderr)
    return _help_cache[key]


def dry_run(version: str, argv: list, cost: Cost):
    """Run `<cli> argv` (which includes --dry-run) with sandboxed config. Returns (rc, output)."""
    exe = binary(version, cost)
    cost.cli_dry_runs += 1
    p = subprocess.run([str(exe), *argv], capture_output=True, text=True, timeout=30,
                       env=sandbox_env(version), stdin=subprocess.DEVNULL)
    return p.returncode, (p.stdout + p.stderr).strip()


def dumps(h: Help) -> str:
    return json.dumps({"commands": h.commands, "options": h.options})
