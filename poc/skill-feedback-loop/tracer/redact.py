"""What a call's text becomes at each level, before anything is written.

  L0   no text at all (the caller keeps only keys, exit code and status class)
  L1   shape: secrets scrubbed, hosts become HOST, then every word is replaced by `x` and every
       number by `0` unless it is structure: a flag, a $VARIABLE, an ALL-CAPS keyword, a function
       name, a JSON key, an `_api` path word, a shell or text-tool word, or a word of the call's own
       instruction keys. Rejection text becomes {status, type, names}.
  L1v  L1, and a word the skill's own files contain is kept too (it is text the skill could have
       taught, not the user's data).
  L2   the raw command and rejection body with only secrets scrubbed.
"""
import re

LEVELS = ("L0", "L1", "L1v", "L2")
MASK = "[REDACTED]"
L2_MAX = 4000

# A value, unless it is an expression such as `SUM(x)` (`input_tokens = SUM(...)` is a query, not a secret).
_VALUE = r"""(?![\w.]*\()([^\s"'\\,;}&)]+)"""
_SECRETS = (
    # Authorization headers, in a header, a JSON object or a Python dict: keep the scheme, drop the value.
    (re.compile(r"""(?i)(authorization\\?["']?\s*[:=]\s*\\?["']?\s*(?:(?:bearer|basic|apikey|api-key|token)\s+)?)"""
                + _VALUE), r"\1" + MASK),
    # name=value and "name": "value" where the name says it holds a secret.
    (re.compile(r"""(?i)(\b[\w-]*(?:api[_-]?key|apikey|token|secret|passw(?:or)?d|pwd|credentials?)[\w-]*\\?["']?"""
                r"""\s*[:=]\s*\\?["']?)""" + _VALUE), r"\1" + MASK),
    # --api-key VALUE, --password=VALUE, curl -u user:pass
    (re.compile(r"""(?i)((?<![\w-])--?(?:api[_-]?key|token|password|passwd|secret|user|u)(?:\s+|=)['"]?)([^\s'"]+)"""),
     r"\1" + MASK),
    # credentials inside a URL
    (re.compile(r"""(?i)(\b[a-z][\w+.-]*://)[^/\s:@"']+:[^/\s@"']+@"""), r"\1" + MASK + "@"),
    # token shapes: JWT, AWS access key, sk- keys, and any long mixed letter-digit run
    (re.compile(r"eyJ[\w-]+\.[\w-]+(?:\.[\w-]+)?"), MASK),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), MASK),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"), MASK),
    (re.compile(r"(?<![\w+/=-])(?=[A-Za-z0-9+/=_-]*\d)(?=[A-Za-z0-9+/=_-]*[A-Za-z])[A-Za-z0-9+/=_-]{32,}(?![\w+/=-])"),
     MASK),
)


def scrub(text: str) -> str:
    for pattern, repl in _SECRETS:
        text = pattern.sub(repl, text)
    return text


_HOST = re.compile(r"(?i)\b(https?)://[^\s/\"'`$]+")
_TOKEN = re.compile(r"""(?P<flag>(?<![\w-])--?[A-Za-z][\w-]*)|(?P<var>\$\{?[A-Za-z_]\w*\}?)"""
                    r"""|(?P<num>(?<![\w.])\d+(?:\.\d+)*(?!\w))|(?P<word>[A-Za-z_@][\w.@-]*)""")
_ALLCAPS = re.compile(r"[A-Z][A-Z0-9_]+\Z")
_FUNC = re.compile(r"\s*\(")
_JSON_KEY = re.compile(r"""\\?"\s*:""")
SHELL_WORDS = frozenset({
    "cat", "echo", "printf", "grep", "egrep", "head", "tail", "sed", "awk", "jq", "sort", "uniq", "wc", "cut", "tr",
    "tee", "ls", "cd", "pwd", "mkdir", "rm", "cp", "mv", "touch", "env", "export", "set", "true", "false", "null",
    "sleep", "date", "base64", "which", "test", "if", "then", "else", "elif", "fi", "for", "in", "do", "done", "while",
    "until", "case", "esac", "EOF", "http", "https", "curl", "node", "python", "python3", "bash", "sh", "npx", "elastic"})


def words(text: str) -> set[str]:
    """The words `shape` would see in `text` (used for instruction keys and skill vocabularies)."""
    return {m.group("word") for m in _TOKEN.finditer(text) if m.group("word")}


def shape(text: str, keep: frozenset, vocab: frozenset | None) -> str:
    """L1 shape of any text; `vocab` is None for strict L1."""
    text = _HOST.sub(r"\1://HOST", scrub(text))
    out, last = [], 0
    for m in _TOKEN.finditer(text):
        out.append(text[last:m.start()])
        last = m.end()
        tok = m.group(0)
        if m.group("flag") or m.group("var"):
            out.append(tok)
        elif m.group("num"):
            out.append("0")
        elif (tok in keep or tok in SHELL_WORDS or tok.startswith("_") or _ALLCAPS.match(tok)
              or _FUNC.match(text, m.end()) or (text[m.start() - 1:m.start()] == '"' and _JSON_KEY.match(text, m.end()))
              or (vocab is not None and tok in vocab)):
            out.append(tok)
        else:
            out.append("x")
    out.append(text[last:])
    return "".join(out)


def command_at(level: str, command: str, *, vocab: frozenset, keep: frozenset) -> str | None:
    if level == "L0":
        return None
    if level == "L2":
        return scrub(command)
    return shape(command, keep, vocab if level == "L1v" else None)


_STATUS = re.compile(r"""(?i)["']?(?:statusCode|status|status_code)\\?["']?\s*:\s*(\d{3})\b|\bHTTP/[\d.]+ (\d{3})\b""")
_EXC = re.compile(r"\b([a-z][a-z_]*_exception)\b")
_ERROR_WORDS = re.compile(r"""(?i)\\?"error\\?"\s*:\s*\\?"([A-Za-z][A-Za-z ]{2,40})\\?\"""")
_LINE_ERROR = re.compile(r"(?im)^\s*(?:error|fatal)\s*:\s*([A-Za-z][A-Za-z ]{2,40}?)\s*(?:[.:(\[]|$)")
_SHELL_ERRORS = re.compile(r"(?i)command not found|no such file or directory|cannot find module|permission denied"
                           r"|syntax error|timed out|connection refused")
_NAMES = (
    re.compile(r"\[(?:request body\.)?([A-Za-z_@][\w.@]*)\]"),            # [request body.panels.0], Unknown column [x]
    re.compile(r"""(?i)expected \\?["']([A-Za-z_][\w.]*)\\?["']"""),     # expected "type" to be ...
    re.compile(r"""\(\\?'([A-Za-z_][\w.]*)\\?'"""),                     # properties are not allowed ('uid' ...
    re.compile(r"(?<![\w-])(--?[A-Za-z][\w-]*)"),                        # flags a parser names
    re.compile(r"\b(line \d+:\d+)"),                                     # ES|QL parse position
)
MAX_NAMES = 12


def summary(text: str) -> dict:
    """{status, type, names}: the HTTP status, the error's type, and the fields, paths and flags it
    names. No value, message, host or id survives."""
    text = scrub(text)
    m = _STATUS.search(text)
    status = int(m.group(1) or m.group(2)) if m else None
    kind = None
    for rx in (_EXC, _ERROR_WORDS, _LINE_ERROR):
        hit = rx.search(text)
        if hit:
            kind = hit.group(1).strip()
            break
    if kind is None:
        hit = _SHELL_ERRORS.search(text) or (re.search(r"(?im)^usage:", text))
        kind = hit.group(0).lower().rstrip(":") if hit else None
    names: list[str] = []
    for rx in _NAMES:
        for n in rx.findall(text):
            if n not in names and n != MASK.strip("[]"):
                names.append(n)
    return {"status": status, "type": kind, "names": names[:MAX_NAMES]}


L1V_MESSAGE_MAX = 1500


def error_at(level: str, text: str, *, vocab: frozenset = frozenset()):
    """L1: {status, type, names}. L1v adds `message`, the text shaped with the skill's words kept
    (skill prose covers most English, so the server's wording mostly survives and the user's values
    do not). L2: the scrubbed text."""
    if level == "L0":
        return None
    if level == "L2":
        t = scrub(text)
        return t if len(t) <= L2_MAX else t[:3000] + "\n[...]\n" + t[-1000:]
    out = summary(text)
    if level == "L1v":
        out["message"] = shape(text, frozenset(), vocab)[:L1V_MESSAGE_MAX]
    return out
