import re

from lint.detectors import cli_commands as cc
from lint.detectors.cli_help import parse_help

SKILL = """# Skill

Intro with inline `elastic es info` and a bare `elastic`.

| REST | CLI |
|---|---|
| `POST /_bulk` | `elastic es bulk --index '<index>' --input-file '<ndjson-path>'` |
| `GET /{index}/_count` | `elastic es count --index '{index}'` |

```bash
$ elastic kb dashboards delete-dashboard \\
    --id '<id>' --yes
elastic es indices get --index logs | jq .
```

```json
{"cmd": "elastic es nope"}
```
"""


def by_line(cmds):
    return {c.line_start: c for c in cmds}


def test_extracts_inline_table_and_fenced():
    cmds = cc.extract(SKILL)
    texts = [c.text for c in cmds]
    assert "es info" in texts
    assert any(t.startswith("es bulk --index") for t in texts)  # table row
    assert any(t.startswith("es count") for t in texts)
    assert any(t.startswith("kb dashboards delete-dashboard") for t in texts)
    assert any(t.startswith("es indices get") for t in texts)
    assert not any("nope" in t for t in texts)  # json block is not a shell block


def test_table_row_keeps_its_line_number():
    cmds = by_line(cc.extract(SKILL))
    assert cmds[7].text.startswith("es bulk")


def test_continuation_lines_join_and_report_range():
    c = next(c for c in cc.extract(SKILL) if "delete-dashboard" in c.text)
    assert (c.line_start, c.line_end) == (11, 12)
    assert "--yes" in c.tokens and "--id" in c.tokens


def test_shell_operators_end_the_command():
    c = next(c for c in cc.extract(SKILL) if "indices get" in c.text)
    assert c.tokens == ("es", "indices", "get", "--index", "logs")


def test_placeholders_become_sentinels_with_names():
    toks, names = cc.tokenize("es bulk --index '<index>' --input-file '<ndjson-path>' [--refresh wait_for] ...")
    assert names == ("index", "ndjson-path")
    assert "PHX0X" in toks and "PHX1X" in toks
    assert "--refresh" in toks and "wait_for" in toks and "..." not in toks


def test_brace_and_env_placeholders_become_dummy():
    toks, _ = cc.tokenize("kb dashboards get-dashboard --id {id} --space $SPACE")
    assert "dummy" in toks and "{id}" not in toks and "$SPACE" not in toks


HELP = """Usage: elastic stack es|elasticsearch [options] [command]

Interact with the Elasticsearch API

Options:
  -h, --help                  display help for command

API namespaces
  cat                         Elasticsearch cat API commands
  indices                     Elasticsearch indices API commands

Documents
  bulk                        Bulk index or delete documents.
  es|elasticsearch            alias row
"""


def test_parse_help_sections_without_colons():
    h = parse_help(HELP)
    assert {"cat", "indices", "bulk"} <= set(h.commands)
    assert h.commands["elasticsearch"] == "es"
    assert "--help" in h.options


LEAF = """Usage: elastic stack es bulk [options]

Bulk index or delete documents.

Options:
  --refresh <value>     If true
                        wrapped --not-an-option text
  --require-alias [value]  optional value
  --input-file <path>   path to a JSON file
  --yes                 confirm destructive action without prompting
  -h, --help            display help for command
"""


def test_parse_help_options_and_value_arity():
    h = parse_help(LEAF)
    assert h.options["--refresh"] is True and h.options["--yes"] is False
    assert "--not-an-option" not in h.options
    assert not h.commands
