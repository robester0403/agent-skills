"""Paths and environment. Secrets are read here and never printed.

  LINT_ES_URL       local Elasticsearch for the ES|QL check (default http://127.0.0.1:9200)
  LINT_ES_PASSWORD  password of the `elastic` user, or LINT_ES_ENV_FILE naming a file with ELASTIC_PASSWORD=
  LINT_DOCS_CLONES  folder of partial clones of the docs repos, for --docs-review
  LINT_CACHE_DIR    cache for CLI help, docs chunks and model answers (default $TMPDIR/lint-cache)
"""
import os
import tempfile
from pathlib import Path

ES_URL = os.environ.get("LINT_ES_URL", "http://127.0.0.1:9200")
DOCS_CLONES = Path(os.environ.get("LINT_DOCS_CLONES") or Path(tempfile.gettempdir()) / "docs-clones")


def cache_dir() -> Path:
    d = Path(os.environ.get("LINT_CACHE_DIR") or Path(tempfile.gettempdir()) / "lint-cache")
    d.mkdir(parents=True, exist_ok=True)
    return d


def tmp_root() -> Path:
    return Path(os.environ.get("TMPDIR") or tempfile.gettempdir())


def elastic_password() -> str:
    if os.environ.get("LINT_ES_PASSWORD"):
        return os.environ["LINT_ES_PASSWORD"]
    env_file = os.environ.get("LINT_ES_ENV_FILE")
    for line in (Path(env_file).read_text().splitlines() if env_file else []):
        if line.startswith("ELASTIC_PASSWORD="):
            return line.split("=", 1)[1].strip().strip("\'\"")
    raise RuntimeError("set LINT_ES_PASSWORD or LINT_ES_ENV_FILE")
