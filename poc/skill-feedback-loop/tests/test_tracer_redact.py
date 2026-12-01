"""Secrets never survive any level; literals never survive L1; L1v keeps only words the skill itself uses."""
import json

import pytest

from tracer import core, redact

API_KEY = "VnVhQ2ZHY0JDZGJrUXctN1R0eGQ6dWkybHAyYXhUTm1zeWFrdzl0dk5udw=="
SHORT_KEY = "abc123secret"
BEARER = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJl"
PASSWORD = "hunter2-Prod!"

SECRET_COMMANDS = [
    f'curl -s -H "Authorization: ApiKey {API_KEY}" https://es.corp.example:9200/web-logs/_search',
    f"curl -H 'Authorization: Bearer {BEARER}' https://kb.corp.example/api/dashboards",
    f"curl -u elastic:{PASSWORD} https://es.corp.example:9200/_cat/indices",
    f"curl https://elastic:{PASSWORD}@es.corp.example:9200/_cluster/health",
    f'curl -X POST https://es.corp.example/_security/user/bob -d \'{{"password": "{PASSWORD}", "roles": ["x"]}}\'',
    f"ES_API_KEY={SHORT_KEY} node scripts/kibana-dashboards.js dashboard create",
    f"elastic es search --api-key {SHORT_KEY} --index web-logs",
    f'python3 -c \'requests.post(u, headers={{"Authorization": "Basic {SHORT_KEY}"}})\'',
    f"export KIBANA_TOKEN={SHORT_KEY}; echo ok",
]
SECRETS = (API_KEY, SHORT_KEY, BEARER, PASSWORD, "hunter2")


@pytest.mark.parametrize("command", SECRET_COMMANDS)
@pytest.mark.parametrize("level", ["L1", "L1v", "L2"])
def test_secrets_never_survive_command(command, level):
    out = redact.command_at(level, command, vocab=frozenset({"web-logs", "bob", "elastic"}), keep=frozenset())
    for s in SECRETS:
        assert s not in out, (level, out)


@pytest.mark.parametrize("level", ["L1", "L1v", "L2"])
def test_secrets_never_survive_rejection_text(level):
    body = json.dumps({"error": {"type": "security_exception",
                                 "reason": f"unable to authenticate with provided credentials ApiKey {API_KEY}",
                                 "header": f"Bearer {BEARER}", "password": PASSWORD}, "status": 401})
    out = json.dumps(redact.error_at(level, body))
    for s in SECRETS:
        assert s not in out, (level, out)


def test_l2_keeps_the_request_and_body_apart_from_secrets():
    cmd = (f'curl -X POST -H "Authorization: ApiKey {API_KEY}" "$KIBANA_URL/api/dashboards" '
           '-d \'{"title": "Traffic total", "panels": [{"type": "lens"}]}\'')
    out = redact.command_at("L2", cmd, vocab=frozenset(), keep=frozenset())
    assert '"type": "lens"' in out and "Traffic total" in out and "$KIBANA_URL/api/dashboards" in out
    assert API_KEY not in out and "ApiKey [REDACTED]" in out


LITERAL_CMD = ('curl -X POST http://10.1.2.3:9200/acme-billing-2026/_search -H "Content-Type: application/json" '
               '-d \'{"query": {"term": {"customer.email": "jane.doe@acme.example"}}, "size": 42}\'')


def test_l1_replaces_hosts_index_names_and_values():
    out = redact.command_at("L1", LITERAL_CMD, vocab=frozenset(), keep=frozenset({"curl"}))
    for lit in ("10.1.2.3", "acme-billing-2026", "jane.doe", "acme.example", "42", "9200"):
        assert lit not in out, out
    assert "_search" in out and '"query"' in out and "-d" in out and "curl" in out


def test_l1_shapes_an_esql_query():
    cmd = """elastic es esql query --query 'FROM acme-logs | WHERE user.name == "jane" | STATS t = SUM(TO_LONG(bytes)) BY host.name | LIMIT 10'"""
    out = redact.command_at("L1", cmd, vocab=frozenset(), keep=frozenset({"elastic", "es", "esql", "query"}))
    assert "acme-logs" not in out and "jane" not in out and "10" not in out
    for kept in ("FROM", "WHERE", "STATS", "SUM(", "TO_LONG(", "LIMIT", "--query"):
        assert kept in out, out


def test_l1v_keeps_only_words_the_skill_uses():
    cmd = 'curl -X POST "$KIBANA_URL/api/dashboards" -d \'{"panels": [{"type": "lens", "uid": "my-secret-panel"}]}\''
    vocab = frozenset({"lens", "vis", "panels", "type", "uid", "api", "dashboards"})
    strict = redact.command_at("L1", cmd, vocab=vocab, keep=frozenset({"curl"}))
    loose = redact.command_at("L1v", cmd, vocab=vocab, keep=frozenset({"curl"}))
    assert '"lens"' not in strict and '"lens"' in loose
    assert "my-secret-panel" not in strict and "my-secret-panel" not in loose


def test_l1_error_keeps_type_status_and_named_fields_only():
    body = ('{"statusCode":400,"error":"Bad Request","message":"[request body.panels.0.0]: expected \\"type\\" '
            'to be one of [\\"vis\\"] but got [\\"lens\\"] for customer jane.doe@acme.example"}')
    e = redact.error_at("L1", body)
    assert e["status"] == 400 and e["type"] == "Bad Request"
    assert "panels.0.0" in e["names"] and "type" in e["names"]
    flat = json.dumps(e)
    assert "lens" not in flat and "jane" not in flat and "acme" not in flat


def test_l1v_error_keeps_skill_wording_not_user_values():
    body = ('{"statusCode":400,"message":"[request body.panels.0.0]: expected \\"type\\" to be one of [\\"vis\\"] '
            'but got [\\"lens\\"] for jane.doe@acme.example"}')
    vocab = frozenset({"expected", "type", "to", "be", "one", "of", "vis", "but", "got", "lens", "for", "request", "body"})
    e = redact.error_at("L1v", body, vocab=vocab)
    assert "got" in e["message"] and "lens" in e["message"]
    assert "jane" not in e["message"] and "acme" not in e["message"]


def test_expressions_named_like_secrets_are_not_scrubbed():
    q = "STATS input_tokens = SUM(attributes.gen_ai.usage.input_tokens) | EVAL api_token = abc123secret"
    out = redact.scrub(q)
    assert "SUM(attributes.gen_ai.usage.input_tokens)" in out and "abc123secret" not in out


def test_l0_records_no_text():
    ev = core.shape_call("L0", {"command": LITERAL_CMD, "output": "boom", "invocations": [
        {"key": "POST /{id}/_search", "flags": ["-X", "-H", "-d"], "failed": True, "class": "rejected", "first": True}],
        "exit": 1, "class": "rejected", "status": 400}, vocab=frozenset())
    flat = json.dumps(ev)
    assert "command" not in ev and "error" not in ev and "flags" not in flat
    assert "acme" not in flat and "10.1.2.3" not in flat
