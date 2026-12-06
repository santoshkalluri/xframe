"""Conservative redaction of high-confidence secret shapes before anything is stored.

Applied to what goes into the database (the turn event log and the input history),
and to command labels. The recognized forms are:

  - private key blocks (-----BEGIN ... PRIVATE KEY----- ... -----END ...)
  - provider keys with known prefixes: sk-ant-, sk-proj-, sk-, ghp_/gho_/ghu_/ghs_/ghr_,
    github_pat_, glpat-, xoxb-/xoxp-/xoxa-/xoxr-/xoxs-, AKIA.../ASIA..., AIza...,
    sk_live_/sk_test_/rk_live_ (Stripe), npm_, hf_, pypi-, SG. (SendGrid), Slack
    webhook URLs, JSON web tokens (eyJ...)
  - a password inside a URL (scheme://user:password@host)
  - Authorization: Bearer <token>, Authorization: Basic <credentials>
  - Cookie: and Set-Cookie: header values
  - curl's -u / --user user:password (the password)
  - assignments of password/passwd/secret/api_key/apikey/token/access_key/auth_token
    to a value of at least 6 characters (e.g. API_KEY=..., "password": "...")
  - values of shell flags and environment assignments whose names contain key,
    token, secret, password, passwd or auth, including short values

Not redacted: secrets with no recognisable shape (a bare random string, a password in a
sentence), cookies passed other ways than a Cookie header (curl -b), credentials in a URL
query string, and anything in a format not listed.
"""

import re

from textsafe import clean

MARK = "[redacted: {}]"
_KEY_WORDS = r"(?:key|token|secret|password|passwd|auth)"
# These name input, attribution, and a model resource rather than a credential.
_FLAG = rf"--?(?!(?:keyboard|author|tokenizer-path)(?![\w.-]))(?=[\w.-]*{_KEY_WORDS})[\w][\w.-]*"
_ENV = rf"(?=[\w]*{_KEY_WORDS})[a-z_]\w*"
_MASKED = re.compile(r"\[redacted: [^\]\r\n]+\]")
_BACKTICK = "\x60"
_SECRET_HEAD = re.compile(
    rf"""(?<![\w-])(?:"""
    rf"""(?P<wrap>['"])(?:{_FLAG}|{_ENV})="""
    rf"""|(?P<quote>['"]?){_FLAG}(?P=quote)(?:=|(?:[ \t]+|\\\r?\n)+)"""
    rf"""|{_ENV}=)""",
    re.I)


def _value_end(value, start, wrap):
    if masked := _MASKED.match(value, start):
        return masked.end()
    closing = [wrap] if wrap else []
    index = start
    while index < len(value):
        char = value[index]
        top = closing[-1] if closing else None
        if char == "\\" and top != "'":
            index += 2
            continue
        if char == top:
            closing.pop()
            if wrap and not closing:
                break
        elif top not in ("'", _BACKTICK):
            if value.startswith("$(", index) or top != '"' and value.startswith(("<(", ">("), index):
                closing.append(")")
                index += 2
                continue
            if char == "$" and value[index + 1:index + 2] == "{":
                closing.append("}")
                index += 2
                continue
            if char == _BACKTICK or char in "'\"" and top != '"':
                if not closing and index > start and char not in value[index + 1:]:
                    break
                closing.append(char)
            elif char == "(" and top == ")":
                closing.append(")")
            elif not closing and (char.isspace() or char in ";&|<>()"):
                break
        index += 1
    return index


def _mask_shell_secrets(value):
    pieces, cursor = [], 0
    for match in _SECRET_HEAD.finditer(value):
        if match.start() < cursor:
            continue
        start = match.end()
        end = _value_end(value, start, match["wrap"])
        if end > start:
            pieces.extend((value[cursor:start], MARK.format("secret")))
            cursor = end
    return "".join((*pieces, value[cursor:]))


PATTERNS = [
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)", re.S),
     lambda m: MARK.format("private key")),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}"), lambda m: MARK.format("api key")),
    (re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_\-]{20,}"), lambda m: MARK.format("api key")),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"), lambda m: MARK.format("github token")),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), lambda m: MARK.format("github token")),
    (re.compile(r"\bglpat-[A-Za-z0-9_\-]{20,}"), lambda m: MARK.format("gitlab token")),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}"), lambda m: MARK.format("slack token")),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), lambda m: MARK.format("aws key")),
    (re.compile(r"\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{16,}"), lambda m: MARK.format("stripe key")),
    (re.compile(r"\bnpm_[A-Za-z0-9]{36}\b"), lambda m: MARK.format("npm token")),
    (re.compile(r"\bhf_[A-Za-z0-9]{30,}\b"), lambda m: MARK.format("hugging face token")),
    (re.compile(r"\bpypi-[A-Za-z0-9_\-]{50,}"), lambda m: MARK.format("pypi token")),
    (re.compile(r"\bSG\.[A-Za-z0-9_\-]{16,}\.[A-Za-z0-9_\-]{16,}"), lambda m: MARK.format("sendgrid key")),
    (re.compile(r"\bASIA[0-9A-Z]{16}\b"), lambda m: MARK.format("aws key")),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"), lambda m: MARK.format("github token")),
    (re.compile(r"https://hooks\.slack\.com/services/[A-Za-z0-9/]+"), lambda m: MARK.format("slack webhook")),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"),
     lambda m: MARK.format("token")),                                   # a JSON web token
    # A password inside a URL: scheme://user:PASSWORD@host
    (re.compile(r"(?<![a-zA-Z0-9+.\-])([a-zA-Z][a-zA-Z0-9+.\-]{0,30}://[^\s:/@]{1,200}:)([^\s@/]{1,200})(@)"),
     lambda m: m.group(1) + MARK.format("password") + m.group(3)),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b"), lambda m: MARK.format("google api key")),
    (re.compile(r"(?i)(authorization[\"']?\s*[:=]\s*[\"']?bearer\s+)[A-Za-z0-9._~+/=\-]+"),
     lambda m: m.group(1) + MARK.format("token")),
    (re.compile(r"(?i)(authorization[\"']?\s*[:=]\s*[\"']?basic\s+)[A-Za-z0-9+/=]+"),
     lambda m: m.group(1) + MARK.format("credentials")),
    # Cookie and Set-Cookie headers: the whole value (every cookie in it).
    (re.compile(r"(?i)\b((?:set-)?cookie\s*:\s*)([^\r\n\"']{1,4000})"),
     lambda m: m.group(1) + MARK.format("cookie")),
    # curl -u user:password, -uuser:password, --user user:password, --user=user:password
    (re.compile(r"(?<![^\s\"'])(-u\s*|--user[=\s]\s*)([\"']?)([^\s:\"']{1,200}):([^\s\"']{1,200})"),
     lambda m: m.group(1) + m.group(2) + m.group(3) + ":" + MARK.format("password")),
    (re.compile(r"(?i)((?:password|passwd|secret|api[_-]?key|auth[_-]?token|access[_-]?key|token)"
                r"[\"']?\s*[:=]\s*[\"']?)([^\s\"',;]{6,})"),
     lambda m: m.group(1) + (m.group(2) if m.group(2).startswith("[redacted") else MARK.format("secret"))),
]


def text(value):
    if not isinstance(value, str) or not value:
        return value
    value = _mask_shell_secrets(value)
    for pattern, replace in PATTERNS:
        value = pattern.sub(replace, value)
    return value


def terminal(value):
    """Mask terminal text while it is still whole, keeping newlines and tabs."""
    masked = text(value)
    cleaned = clean(masked, tab=None)
    return masked if cleaned == masked else text(cleaned)


def deep(value):
    """Redact every string inside lists and dicts."""
    if isinstance(value, str):
        return text(value)
    if isinstance(value, list):
        return [deep(item) for item in value]
    if isinstance(value, dict):
        return {
            key: MARK.format("credentials")
            if isinstance(key, str) and key.lower() in {"authorization", "proxy-authorization", "x-api-key"}
            else deep(item)
            for key, item in value.items()
        }
    return value
