# Skill feedback loop (proof of concept)

This folder holds a small set of tools that find mistakes in the skills of this repository and propose fixes. A person approves every fix. Nothing here edits a released skill by itself.

There are two parts:

- **Checks before a skill ships.** They run each `elastic` CLI command and each ES|QL query in a skill, and they can optionally compare the skill with the reference docs.
- **A loop after a skill ships.** A Claude Code hook records what happens after an agent loads a skill. When the same instruction keeps failing on its first try, the loop shows the evidence to a proposer agent. The proposer edits a copy of the skill. Test agents then run the copy, and the loop checks whether the error stopped. The result waits for a named person to approve it.

Everything else that was tried and dropped is listed under [Results](#results), with its numbers.

## The loop in five steps

1. **Record.** The tracer hook writes NDJSON on the user's machine, only while a tracked skill is loaded. Redaction happens before anything is written.
2. **Detect.** The scorer (`first_attempt_success` v5, frozen) marks each instruction whose first call failed because of the instruction itself. The detector reports an instruction that fails first in at least half of at least 3 episodes of one skill version.
3. **Propose.** A `claude -p` agent with read and edit tools only, and no shell or network, gets the failing calls and the later calls that worked. It edits a copy of the skill.
4. **Verify.** Test agents run the edited copy with the tracer on. The loop scores those traces. It checks whether the instruction still fails, whether any run opened a changed file, and whether other rejections remain.
5. **Approve.** The loop writes a pending bundle. A person reads it and records their name with `approve`. Approval applies nothing. The diff goes through the normal pull request.

## What is in this folder

| Path | What it is |
|---|---|
| `tracer/hook.py`, `core.py`, `redact.py`, `skills.py` | The Claude Code hook and its redaction levels |
| `tracer/adapter.py` | Turns tracer NDJSON back into the event log the scorer reads |
| `tracer/loop.py` | `python -m tracer.loop`: detect, propose, verify, approve |
| `skillloop/` | Episode assembly and the frozen scorer and detector |
| `pilot/proposer.py`, `capture.py`, `agent.py` | The proposer and the hook-event reader |
| `lint/check.py` | `python -m lint.check`: the checks before a skill ships |
| `lint/detectors/` | `cli_commands` and `esql_queries` |
| `lint/docs_review.py`, `docs.py`, `prompts/` | The optional docs reviewer |
| `spec/schemas/` | JSON Schemas for episodes and scores |
| `tests/`, `lint/tests/` | 121 tests. None of them call a model or a cluster |

The code was copied from a larger private experiment repository. Some comments name modules that are not in this folder.

## Run it

You need Python 3.12 or later and [uv](https://docs.astral.sh/uv/). Run every command from this folder.

```sh
uv run pytest -q
```

### Check a skill before it ships

```sh
LINT_ES_PASSWORD=... uv run python -m lint.check ../../skills/elasticsearch/elasticsearch-esql
```

By default this runs `cli_commands` and `esql_queries` on every Markdown file in the skill.

- `cli_commands` installs the `@elastic/cli` release that was current on `--date` (default today) under `$TMPDIR`. It checks each command against `--help` and runs it with `--dry-run`.
- `esql_queries` sends each query to a local Elasticsearch at `LINT_ES_URL` (default `http://127.0.0.1:9200`) with `| LIMIT 0` added. It signs in as the `elastic` user with `LINT_ES_PASSWORD`. It refuses queries that write.

The exit code is 1 when anything is flagged. Use `--json` for machine output.

Add the docs reviewer with `--docs-review`. It spends model money, and it stops starting new calls once spend reaches `--spend-cap-usd` (default 1.0). It needs partial clones of the docs repositories in `LINT_DOCS_CLONES`. Its findings are labelled `unconfirmed until executed`. Run a flagged line before you change anything.

### Record usage with the tracer

Add the hook to a Claude Code `settings.json` for the `PostToolUse`, `PostToolUseFailure`, `Stop` and `UserPromptExpansion` events:

```json
{"type": "command", "command": "python3 /path/to/poc/skill-feedback-loop/tracer/hook.py /path/to/tracer-config.json"}
```

The config names the level, the skills to track, and where to write:

```json
{"level": "L1v", "skills": {"kibana-dashboards": {}}, "out": "/path/to/traces.ndjson", "state_dir": "/path/to/tracer-state"}
```

The hook prints nothing and always exits 0. A broken config or bad input is ignored, so the hook cannot block or steer the agent.

### Find, propose and verify from traces

```sh
uv run python -m tracer.loop run --skill path/to/kibana-dashboards --traces traces/ --out bundle/
```

This reads the traces and keeps only the ones whose skill hash matches the directory you point at. It then writes `bundle/pending.json` when the detector finds something.

To also propose and verify in one command, add these flags:

```sh
uv run python -m tracer.loop run --skill path/to/kibana-dashboards --traces traces/ --out bundle/ \
	--propose --cap-usd 1.0 --rerun './run-test-agents.sh'
```

- `--propose` runs the proposer once, with `claude -p --max-budget-usd` set to `--cap-usd`.
- `--rerun` runs your command with `LOOP_CANDIDATE_DIR` (the edited copy), `LOOP_TRACE_DIR` (where to write traces) and `LOOP_BUDGET_USD`. The loop does not include a test-agent runner. Your command must install the copy, run agents with the tracer on, and write traces to `LOOP_TRACE_DIR`.

You can run the last two steps on their own:

```sh
uv run python -m tracer.loop verify --bundle bundle/ --traces after-traces/
uv run python -m tracer.loop approve --bundle bundle/ --by "Your Name"
```

`pending.json` holds the finding, the failing calls, the diff, the verify result and these warnings:

- `feature_removal`: an added line says that something is not supported, is not accepted, or should not be used. This is a wording heuristic. A fix can stop an error by removing the feature the user asked for.
- `residual_rejections`: after the change, runs still had rejected or misused calls that the finding does not name. The counts from before the change are shown beside them.

`verify` reports `stopped`, `still_failing`, `not_exercised`, `no_episodes` or `no_runs_on_candidate`. It reports `inconclusive` when no run opened any changed file. In that case the old runs and the new runs read the same text, so a difference between them is noise. The tracer does not record which files an agent reads. For traces, a changed reference file is therefore `unknown`. `SKILL.md` counts as opened whenever the skill loaded.

## Results

The numbers come from a history of 98 fixes that maintainers made by hand across 12 releases (v0.1.0 to v0.8.0). Agent runs used Sonnet, Elasticsearch and Kibana 9.4.0 on a local machine, and `@elastic/cli` 0.7.0.

### Kept

| Approach | Result | Cost |
|---|---|---|
| Execution checks: `cli_commands`, `esql_queries` | Backtest on all 98 fixes: 3 of 7 CLI fixes and 1 ES\|QL fix caught. Two of the CLI catches shaped the check. Sealed blind test on the 35 newest fixes: 2 caught. These were the only static catches that held up. | $0, about 25 s for the 98-item backtest |
| Docs reviewer, must quote the docs word for word (opt-in) | Sealed blind test: 3 of 35 fixes found again (5 of 63 on the tuning set). Its flags on lines nobody had fixed gave 76 claims that are still in v0.8.0. Of those, 17 were confirmed as bugs by running them, 18 more by the docs alone, 30 were false alarms and 11 could not be checked. | $0.38 for the 35-fix test, about $0.01 per file, using Haiku |
| Telemetry loop (tracer at L1v, adapter, scorer v5, proposer, rerun) | Held out: 15 of 16 historical mistakes that caused a real rejection were detected, through 11 distinct findings. Each finding got a proposal. The error stopped for 10 of 11 findings. The fix matched or was equivalent to the maintainers' fix for 8 of 11 findings (10 of 15 mistakes). 24 runs on the already-fixed skills gave 0 false alarms. | $17.38 for 102 agent runs and 11 proposer runs |
| Gate: did a run open the changed file | In the golden-task test, 2 of 150 runs opened the reference file that held the mistakes, both only to search it for one word. The two arms read the same text, and 2 of 20 tasks still moved by 2 of 3 answers. | $0 |

Some notes on these numbers:

- The 15 of 16 count is generous. A finding for an endpoint counts for every mistake on that task that used curl. Counted per finding, there are 11 signals, not 15.
- The 0 false alarms cover only 8 of the 15 tasks. The other 7 had no fixed-skill runs.
- `tracer.loop` was checked against the experiment code that produced these numbers, using the same recorded runs. It gave the same finding and evidence on all 15 tasks. Its verify result agreed with the recorded patched runs on all 11 findings.
- On those 11 real proposals, `feature_removal` fired on 4: the 2 donut cases (true) and 2 correct fixes that tell agents to leave out a rejected property. `residual_rejections` fired on 9. On 6 it named the skill's own script, which is probably the unfixed script header described below (inferred). On 7 it named Kibana's console proxy, which the test stack turns off.
- `esql_queries` checks against Elasticsearch 9.4.0. Syntax added after 9.4 is flagged as an error. On `elasticsearch-esql` at v0.8.0 it flags 29 queries. From the error messages, most use newer commands or functions (`SET`, `DEDUP`, `IP_LOCATION`, `MATCH_PHRASE`, `DECAY`) or need a license. They were not checked one by one.

### Tried and dropped

| Approach | Result | Why it was dropped |
|---|---|---|
| Reviewer that reads upstream release notes and must quote them | 0 of 35 in the sealed blind test, 0 of 63 on the tuning set | Most fixed text was wrong when it was written, so no release note covers it |
| The model's own knowledge, no documents (a control) | 1 of 35, plus 1 noisy | No better than the free checks |
| `rest_paths` and `json_examples` detectors (API paths and request bodies checked against the OpenAPI specs) | 2 backtest catches, both checked against today's Kibana spec, so they may be hindsight. The unmatched findings that were read looked like false alarms from the wrong spec, such as Cloud API paths checked against the Elasticsearch spec. | No catch that held up |
| Golden-task suites for quiet mistakes (a known answer, nothing errors) | 0 of 5 mistakes caught in 150 runs. No run opened the file that held them, and the model answered correctly from its own knowledge. | $14.70 for nothing. Only 5 of the 98 fixes could be tested this way on local data |

### Later results (not yet in this folder's code)

- **Agent self-report.** One line in a team `CLAUDE.md` asks the agent to log a skill instruction that turns out wrong. 15 of 15 reports named a real problem, with 0 false reports on fixed skills and no measurable extra cost. It reported 8 of 13 loud past mistakes and 0 of 3 quiet ones. It also found a new problem: Kibana silently drops an ES\|QL mosaic panel that uses `group_breakdown_by`.
- **Consensus deviation.** This flags skill lines that most agents change in the same way. 15 of 19 flags were real, covering 3 problems, among them the reversed `LOCATE` and a skill script that agents abandon for curl. Its rules were revised on the same runs, so this is not a held-out result.
- **Reading references and accuracy.** 20 blind tasks on v0.8.0 (ES\|QL and dashboards), 150 runs. Shipped skills scored 97–100% and routed references 95–100%, a difference of −0.8 points (95% interval −7.5 to +5.0). Having the skill at all added +33 points over no skill.
- **A "read this before X" line** raised opens of a linked reference from 2 of 15 to 15 of 15, at about 40% more cost per run. Splitting the file and adding a routing table kept 8 of 10 opens at about a third less cost. Correctness stayed at the ceiling throughout.

## What it does not do

- **Quiet mistakes.** The loop sees only calls that fail. A wrong field, a stale version claim or a wrong default that runs without error is invisible to it. About 42 of the 98 historical fixes were quiet.
- **Mistakes that agents route around.** In one dashboard task, the skill's script sent the wrong API version header. The agent got a rejection, gave up on the script and used curl with the right header. The scorer counts a rejection only when a later call to the same place succeeds, so the script's rejection did not count, and the finding named the endpoint. The proposer only saw the curl calls, which were already right, and the script stayed broken.
- **One skill dominates the evidence.** 13 of the 16 rejections and 9 of the 11 findings come from `kibana-dashboards`. Its v0.2.x releases shared one schema change. The loop works best on that case: a 400 response with a JSON path, one endpoint, and an agent that retries until the call works.
- **Fixes can trade an error for a missing feature.** For the donut chart mistakes, the proposal said donut holes are not accepted. The real fix nests them under `styling`. Every patched run then made a plain pie chart, and the scorer counted the change as fixed. `feature_removal` warns about this wording. It is a heuristic and it also fires on correct fixes.
- **The scorer rules were written after the fact.** Version 5 of `first_attempt_success` was written after reading the first replay's runs. It was then tested once on held-out runs, which gave the numbers above. That is one held-out test, not a track record.
- **Narrow conditions.** Sonnet only. Elasticsearch and Kibana 9.4.0 only. 3 runs per item, so a mistake counts as rejected when it happens in 1 of 3 runs, and stopped allows a rate of about 1 in 3.
- **No test-agent runner.** `--rerun` calls your command. This folder does not include the harness that ran the experiments.

## Privacy

The tracer records nothing until a tracked skill loads. A load is a `Skill` tool call or a typed `/skill` command. An episode ends at the next skill load, at `Stop`, or after 30 minutes of quiet. Inside an episode, it looks only at Bash calls.

It never records user prompts, the assistant's replies, file contents, file paths that agents read or write, tools other than Bash, or the output of calls that worked. Redaction runs in the hook, on the user's machine, before anything is written to disk.

| Recorded | L0 | L1 | L1v | L2 |
|---|---|---|---|---|
| Skill name, version and content hash | yes | yes | yes | yes |
| Program or `METHOD /path` of a failed call | yes, words that are not in the skill's files become `x` | same as L0 | same as L0 | raw |
| Exit code, HTTP status, failure class | yes | yes | yes | yes |
| Flag names | no | yes | yes | yes, with values |
| Command or request body | no | shape only: values become `x` and `0` | L1, plus words that also appear in the skill's files | raw, with secrets removed |
| Rejection text | no | status, error type, field names | L1, plus the message shaped like the command | raw, with secrets removed, 4 KB cap |

**Use L1v as the default.** In replay, every level kept all 11 detections. Fixing needs more:

- L0 kept the detections but cannot support a fix. With no request and no rejection, the proposer guessed and wrote a wrong fix.
- L1 missed the dashboard fix, because the wrong value (`"lens"`) was blanked.
- L1v gave the same proposals as the full capture on 3 of 3 findings. That is one run per finding, so the result could change on a rerun.

Known leaks and limits:

- L1v keeps any word that also appears in the skill's files. The skill text covers much ordinary English, so a host named `error` would survive.
- Secret removal uses patterns. It is tested on the listed forms only: Authorization headers, `api_key`, `token`, `secret` and `password` assignments, `--api-key` and `-u` arguments, credentials in URLs, JWTs, AWS and `sk-` keys, and long mixed letter and digit runs. At L2, a short secret in an unlabelled position would pass.
- Sessions can contain customer data and secrets, even inside a single tracked episode.

This proof of concept ran only on local test agents. No staff data was collected.

Claude Code's built-in telemetry on managed machines already goes to a company collector. That channel is separate from this tracer and was not changed.

**Open question for the owner.** Collecting traces from staff needs sign-off from the data owner and from InfoSec before anyone installs the hook. Depending on where staff work, GDPR or works-council requirements may apply. This README does not answer that and is not legal advice.

## Mistakes found in the current skills

These come from the docs reviewer's flags on lines that no maintainer had fixed. Each one was checked against the skills at v0.8.0, which is the same as `main` at c0a85e3. Paths are relative to `skills/`. Nothing was reported upstream.

### Confirmed by running them (17)

Each one was run against a local Elasticsearch and Kibana 9.4.0 with a basic license.

| Severity | Path:line | What is wrong | Fix |
|---|---|---|---|
| high | `elasticsearch/elasticsearch-esql/SKILL.md:251`, `references/esql-reference.md:1706`, `references/query-patterns.md:259` | `LOCATE` is shown with the substring first. In that order it returns 0 | Use `LOCATE(string, substring)` in all three places |
| high | `elasticsearch/elasticsearch-esql/references/generation-tips.md:123` | Says ES\|QL has no `SUBSTRING` or `SPLIT`. Both exist | Keep only `STRPOS` and `INSTR` in the list of missing functions |
| high | `elasticsearch/elasticsearch-esql/references/generation-tips.md:142`, `:144` | `DATE_EXTRACT` parts `quarter` and `week` are rejected | Use `aligned_week_of_year`. Drop the quarter row |
| high | `elasticsearch/elasticsearch-onboarding/references/keyword-search/keyword-search.md:273` | Says ES\|QL has no full-text, match or fuzzy queries | Point to `MATCH`, `QSTR` and `KQL`, and to the `MATCH` fuzziness option |
| medium | `elasticsearch/elasticsearch-esql/references/esql-version-history.md:360` | Says `DATE_PARSE` takes no time zone | `DATE_PARSE` accepts a `time_zone` option. Only `DATE_FORMAT` lacks one |
| medium | `kibana/kibana-dashboards/references/chart-types-reference.md:330` | Says the partition chart schema is the same for all types | Mosaic takes one `metric` object, not a `metrics` array |
| low | `observability/sre-triage/references/apm-signals.md:32` | Says `COUNT(*) WHERE ...` returns null when nothing matches | It returns 0. `COALESCE` is still needed for `SUM` and `AVG` |
| low | `elasticsearch/elasticsearch-esql/references/esql-search.md:117` | `MATCH` table gives no default for `max_expansions` | Default is 50 |
| low | `elasticsearch/elasticsearch-esql/references/esql-search.md:119` | `MATCH` table gives no default for `prefix_length` | Default is 0 |
| low | `elasticsearch/elasticsearch-esql/references/esql-reference.md:206` | Says queries without `LIMIT` return 1000 rows | Add that `TS` aggregations return up to 10,000 rows |
| low | `elasticsearch/elasticsearch-esql/references/time-series-queries.md:193` | Says a `TS` window must be a multiple of the `TBUCKET` interval | Add "9.2 and 9.3 only". 9.4 accepts any window |
| low | `kibana/kibana-dashboards/references/dashboard-api-reference.md:7` | Says Kibana 9.4+ (SNAPSHOT) | Write "Kibana 9.4+", as `SKILL.md` does |
| low | `kibana/kibana-dashboards/references/dashboard-api-reference.md:153` | Marks the panel `id` as required | Mark it optional. The server generates one |
| low | `elasticsearch/elasticsearch-onboarding/references/use-case-library/use-case-library.md:217` | Says Elasticsearch supports product quantization | Name scalar quantization (int8, int4) and BBQ |
| low | `elasticsearch/elasticsearch-cluster-health/SKILL.md:158` | Shows `last_allocation_status` at the top level of allocation explain | Write `unassigned_info.last_allocation_status` |
| low | `cloud/onboarding/references/api-reference.md:516` | Says `GET /_security/role` needs `manage_security` | `read_security` is enough to read. Writes need `manage_security` |
| nit | `elasticsearch/elasticsearch-reindex/references/tuning.md:43` | Says a data stream timestamp is "commonly" `@timestamp` | Drop "commonly". It must be `@timestamp` |

### Confirmed by the docs only (18)

These were read against the official docs from `main` on 2026-10-28. They were not run.

| Severity | Path:line | What is wrong | Fix |
|---|---|---|---|
| high | `cloud/onboarding/SKILL.md:97`, `references/api-reference.md:235`, `:286` | Serverless project `role_id`s have no project-type prefix | Use `elasticsearch-admin`, `observability-editor`, `security-viewer` and so on |
| medium | `kibana/kibana-anomaly-detection/SKILL.md:57` | `record_score` 50 to 75 is labelled warning | 75 and up critical, 50 to 75 major, 25 to 50 minor, 3 to 25 warning |
| medium | `kibana/kibana-anomaly-detection/references/job-creation-recipes.md:52`, `references/troubleshooting-reference.md:59` | Datafeed `frequency` default given as a function of `query_delay` | The default depends on the bucket span, not on `query_delay` |
| medium | `elasticsearch/elasticsearch-onboarding/references/search-ui/search-ui.md:414`, `references/rag-chatbot/rag-chatbot.md:170` | Names Jina v3 as the default EIS embedding model | `.jina-embeddings-v5-text-small` on ECH 9.4+ and Serverless |
| medium | `elasticsearch/elasticsearch-search-relevance/references/query-rules-reference.md:98` | Rule query uses the deprecated `ruleset_id` | Use `"ruleset_ids": [...]` |
| medium | `security/detection-rule-management/references/endpoint-exceptions-guide.md:5`, `references/endpoint-behavior-tuning-workflow.md:4` | Endpoint exceptions placed under Security > Exceptions | From 9.4 they are on the Artifacts page. Keep the old path for 9.3 and earlier |
| medium | `cloud/onboarding/SKILL.md:34`, `:83` | Only organization owners can create Cloud API keys | A user with "manage workload credentials" can create their own |
| low | `elasticsearch/elasticsearch-esql/references/esql-search.md:118` | `MATCH` table gives no default for `fuzzy_rewrite` | `top_terms_blended_freqs_${max_expansions}` when fuzziness is not 0 |
| low | `elasticsearch/elasticsearch-esql/references/esql-version-history.md:158`, `references/time-series-queries.md:12` | `TRANGE` described as preview | GA from 9.3 |
| low | `elasticsearch/elasticsearch-esql/references/esql-version-history.md:194` | `MV_INTERSECTION` listed as new in 9.4 | Preview in 9.3 |
| low | `elasticsearch/elasticsearch-esql/references/esql-version-history.md:196` | `MV_CONTAINS` listed as new in 9.4 | Preview in 9.2 |
| low | `elasticsearch/elasticsearch-esql/references/esql-version-history.md:498` | `INLINE STATS` tip filed under 9.1+ | Preview 9.2, GA 9.3 |
| low | `elasticsearch/elasticsearch-esql/references/esql-version-history.md:405` | Multi-field `LOOKUP JOIN` called a 9.2 tech preview | GA in 9.2 |
| low | `elasticsearch/elasticsearch-esql/references/promql-command.md:405` | `topk` listed as unavailable on 9.5 | GA in 9.5. Keep it in the 9.4 list |
| low | `elasticsearch/elasticsearch-onboarding/references/cluster-access/cluster-access.md:151` | Says "Copy MCP Server URL" includes the Kibana space | Not on 9.2 in a custom space. Add `/s/<space>` by hand |
| low | `elasticsearch/elasticsearch-onboarding/references/cluster-access/cluster-access.md:137` | Says the MCP server exposes only read-only built-in tools | It exposes built-in and custom tools |
| low | `cloud/onboarding/SKILL.md:82` | Only organization owners can assign or remove roles | Admin-role members can, within their scope |
| low | `cloud/onboarding/SKILL.md:159`, `references/api-reference.md:317` | Says admin, developer and viewer roles exist in every project | `developer` exists only in Search projects |

The `topk` item treats 9.5 as released because the skill's own table does. The Cloud `role_id` item rests on the official request examples, not on a complete list.
