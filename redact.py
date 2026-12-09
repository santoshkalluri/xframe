"""Conservative redaction of high-confidence secret shapes before anything is stored.

Applied to what goes into the database (the turn event log and the input history),
and to command labels. The recognized forms are:

  - private key blocks (-----BEGIN ... PRIVATE KEY----- ... -----END ...)
  - provider keys with known prefixes: sk-ant-, sk-proj-, sk-, ghp_/gho_/ghu_/ghs_/ghr_,
    github_pat_, glpat-, xoxb-/xoxp-/xoxa-/xoxr-/xoxs-, AKIA.../ASIA..., AIza...,
    sk_live_/sk_test_/rk_live_ (Stripe), npm_, hf_, pypi-, SG. (SendGrid), Slack
    webhook URLs, JSON web tokens (eyJ...)
  - a password inside a URL (scheme://user:password@host)
  - Authorization: Bearer <token>, Authorization: Basic <credentials>, and standalone
    Bearer or Basic credential lines
  - Cookie:, Set-Cookie:, API key and token header values, including folded headers
    and quoted fields in plain or escaped JSON
  - curl's -u / --user user:password (the password)
  - assignments of password/passwd/secret/api_key/apikey/token/access_key/auth_token
    to a bare value of at least 6 characters, or to a quoted value of any length
    (e.g. API_KEY=..., "password": "..."), including joined shell values
  - values of shell flags and environment assignments whose names contain key,
    token, secret, password, passwd or auth, including short values

Not redacted: secrets with no recognisable shape (a bare random string, a password in a
sentence), cookies passed other ways than a Cookie header (curl -b), credentials in a URL
query string, and anything in a format not listed.
"""

from base64 import b64decode
import re

from textsafe import StreamCleaner, clean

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


def _already_masked(value, start, end):
    match = _MASKED.match(value, start, end)
    return match and (match.end() == end or value[match.end():end].isspace())


def _value_end(value, start, wrap=None, *, stop_at_line=False):
    if masked := _MASKED.match(value, start):
        return masked.end()
    closing = [wrap] if wrap else []
    index = start
    while index < len(value):
        char = value[index]
        if stop_at_line and char in "\r\n":
            break
        top = closing[-1] if closing else None
        if char == "\\" and top != "'" and not (stop_at_line and value[index + 1:index + 2] in ("\r", "\n")):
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
                if not closing and index > start and not stop_at_line and value.find(char, index + 1) == -1:
                    after = value[index + 1:index + 2]
                    if not (after.isalnum() or after == "_"):
                        break
                    index += 1          # a stray quote inside a bare value (first`second): still the value
                    continue
                closing.append(char)
            elif char == "(" and top == ")":
                closing.append(")")
            elif not closing and (char.isspace() or char in ";&|<>()"):
                break
        index += 1
    return min(index, len(value))


# The mark inside its quotes, or after an opening quote that was never closed on that line.
_KEPT_QUOTED = re.compile(r"""(["'\x60])\[redacted: [^\]\r\n]+\](?:\1|\\?(?=[\r\n]|\Z))""")
_KEPT_TRIPLE = re.compile(r"""("{3}|'{3})\s*\[redacted: secret\]\s*\1""")


def _mask_shell_secrets(value):
    pieces, cursor = [], 0
    for match in _SECRET_HEAD.finditer(value):
        if match.start() < cursor:
            continue
        start = match.end()
        end = _value_end(value, start, match["wrap"])
        if _already_masked(value, start, end):
            continue
        if value[start:start + 1] in ("$", '"') and _shell_reference(value[start:end]):
            continue
        if quote := _ESCAPED_VALUE.match(value, start):
            closing = _closing_quote(value, quote.end(), quote["quote"], quote["escape"])
            if _already_masked(value, quote.end(), closing):
                continue
        if (kept := _KEPT_QUOTED.match(value, start)) and (
                kept.end() == end or value[kept.end():kept.end() + 1] in ("\r", "\n")):
            continue
        if (kept := _KEPT_TRIPLE.match(value, start)) and kept.end() == end:
            continue
        if end > start:
            pieces.extend((value[cursor:start], MARK.format("secret")))
            cursor = end
    return "".join((*pieces, value[cursor:]))


_ASSIGNMENT_KEY = r"(?:password|passwd|secret|api[ _-]?key|auth[_-]?token|access[_-]?key|token)"
_QUOTED_ASSIGNMENT = re.compile(
    rf"""(?i)(?P<key>{_ASSIGNMENT_KEY}"""
    r"""["'\x60]?[^\S\r\n]*[:=][^\S\r\n]*)(?P<quote>["'\x60])"""
    r"""(?:\\[^\r\n]|(?!(?P=quote))[^\\\r\n])*(?:(?P<closing>(?P=quote))|\\?(?=[\r\n]|\Z))"""
)
_TRIPLE_PASSWORD = re.compile(
    r"""(?i)(?P<key>(?:password|passwd)["']?[ \t]*[:=][ \t]*)"""
    r"""(?P<quote>"{3}|'{3})(?P<body>(?:\\.|(?!(?P=quote))[^\\])*)(?P=quote)""", re.S)
_ESCAPED_QUOTE = r"""(?P<escape>\\{1,3})(?P<quote>["'])"""
_ESCAPED_ASSIGNMENT = re.compile(
    rf"""(?i){_ASSIGNMENT_KEY}(?:\\{{1,3}}["'])?[ \t]*[:=][ \t]*{_ESCAPED_QUOTE}""")
_ESCAPED_VALUE = re.compile(_ESCAPED_QUOTE)
_SPLIT_JSON = re.compile(
    rf"""(?i)("{_ASSIGNMENT_KEY}"[ \t]*:[ \t]*\r?\n[ \t]*")(?:\\[^\r\n]|[^"\\\r\n])*(")""")
_JOINED_BARE = re.compile(rf"""=[^\s="'\\{_BACKTICK},;&|<>()]{{1,256}}(?=["']|\\[ \t])""")
_COMPACT_KEY = re.compile(rf"{_ASSIGNMENT_KEY}\Z", re.I)
_WRAPPED_KEY = re.compile(r"""["'][\w.-]*\Z""")
_LINE_END = re.compile(r"[\r\n]")


def _line_end(value, start):
    match = _LINE_END.search(value, start)
    return match.start() if match else len(value)


def _replace_spans(value, pattern, replacement):
    """Allow a replacement to consume more than its initial match."""
    parts, cursor = [], 0
    for match in pattern.finditer(value):
        if match.start() >= cursor and (change := replacement(match)) is not None:
            end, masked = change
            parts.extend((value[cursor:match.start()], masked))
            cursor = end
    return "".join((*parts, value[cursor:])) if parts else value


def _mask_quoted_assignment(match):
    value, end = match.string, match.end()
    if triple := _TRIPLE_PASSWORD.match(value, match.start()):
        body = triple["body"]
        first = re.match(r"\r?\n[ \t]*", body)
        last = re.search(r"\r?\n[ \t]*\Z", body[first.end() if first else 0:])
        prefix, suffix = (first[0] if first else ""), (last[0] if last else "")
        quote = triple["quote"]
        return triple.end(), triple["key"] + quote + prefix + MARK.format("secret") + suffix + quote
    key, quote, closing = match["key"], match["quote"], match["closing"] or ""
    if (closing and quote != _BACKTICK and key.endswith("=") and not any(c.isspace() for c in key)
            and value[end:end + 1] and value[end] not in "\r\n \t,;&|<>()]}"
            and not _WRAPPED_KEY.search(value, max(0, match.start() - 64), match.start())):
        end = _value_end(value, end, stop_at_line=True)
    if end == match.end():
        start, stop = match.end("quote"), end - len(closing)
        if _already_masked(value, start, stop) or (
                closing == '"' and key.rstrip().endswith("=") and _HEADER_REF.fullmatch(value, start, stop)):
            return None
    return end, key + quote + MARK.format("secret") + closing


def _mask_escaped_assignment(match):
    value, start = match.string, match.end()
    end = _closing_quote(value, start, match["quote"], match["escape"])
    if not _already_masked(value, start, end):
        return end, match[0] + MARK.format("secret")
    return None


def _mask_joined_bare(match):
    value, start = match.string, match.end()
    if (not _COMPACT_KEY.search(value, max(0, match.start() - 16), match.start())
            or _WRAPPED_KEY.search(value, max(0, match.start() - 64), match.start())):
        return None
    end = _value_end(value, start, stop_at_line=True)
    return (end, "=" + MARK.format("secret")) if end > start else None


def _mask_assignments(value):
    if '\\"' in value or "\\'" in value:
        value = _replace_spans(value, _ESCAPED_ASSIGNMENT, _mask_escaped_assignment)
    if "\n" in value:
        value = _SPLIT_JSON.sub(lambda m: m[1] + MARK.format("secret") + m[2], value)
    value = _replace_spans(value, _QUOTED_ASSIGNMENT, _mask_quoted_assignment)
    if "\\" in value or '"' in value or "'" in value:
        value = _replace_spans(value, _JOINED_BARE, _mask_joined_bare)
    return value


# In a reply, a file or a diff, `password = input()` and `token=self.token` are code, not secrets.
# Keep assignment-shaped source references while still masking bare shell assignments.
_CODE_CALL = re.compile(r"[A-Za-z_][\w.]*[(\[]")
_CODE_NAME = re.compile(r"[A-Za-z_]+(?:\.[A-Za-z_]+)+[)\]}:]*\Z")
_SPACED_ASSIGNMENT = re.compile(r"[a-z_]+[ \t⇥]+=[ \t⇥]+\Z")
_CODE_REFERENCE = re.compile(r"\w+(?:\.\w+)*[)\]}:]*\Z")
_DIGIT_INSIDE_WORD = re.compile(r"\d[^\W\d_]")
_LONG_DIGIT_SUFFIX = re.compile(r"[A-Za-z_]+_[0-9]{12,}[)\]}:]*")
_KEY_WORD = re.compile(r"[A-Za-z][A-Za-z_-]*")
_SHELL_REF = r"\$(?:[A-Za-z_]\w*|\{[A-Za-z_]\w*\})"
_HEADER_REF = re.compile(_SHELL_REF, re.A)
_COOKIE_REF = re.compile(rf"(?:[A-Za-z0-9!#$%&*+.^_~|-]+=)?{_SHELL_REF}", re.A)


def _shell_reference(value):
    if value.startswith('"') and value.endswith('"'):
        value = value[1:-1]
    return _HEADER_REF.fullmatch(value)


def _code_value(match):
    value = match.group(2)
    if _CODE_CALL.match(value) or _CODE_NAME.match(value):
        return True
    if _HEADER_REF.fullmatch(value) and (
            "=" in match[1] or re.fullmatch(r"(?i)api-key[ \t⇥]*:[ \t⇥]*", match[1])):
        return True
    if (_SPACED_ASSIGNMENT.fullmatch(match.group(1)) and _CODE_REFERENCE.fullmatch(value)
            and (value[0].isalpha() or "_" in value or "." in value)
            and not _DIGIT_INSIDE_WORD.search(value) and not _LONG_DIGIT_SUFFIX.fullmatch(value)):
        return True
    return value.rstrip(")]}:") == _KEY_WORD.match(match.group(1)).group()


# A quoted credential can contain spaces or an escaped quote. Stay on this line.
_HEADER_QUOTED = (r"""(?P<quote>\\?["'])(?:(?!(?P=quote))(?:\\[^\r\n]|[^\\\r\n]))*"""
                  r"""(?:(?P<closing>(?P=quote))|\\?(?=[\r\n]|\Z))""")
# Keep a shell quote around the whole header so the next argument is left alone.
_COOKIE_HEADER = re.compile(
    r"""(?i)(?P<outer>["'](?=(?:set-)?cookie[ \t]*:))?"""
    r"""(?<![A-Za-z0-9_-])(?P<head>(?:set-)?cookie[ \t]*:[ \t]*)"""
    r"""(?(outer)(?:(?!(?P=outer))(?:\\[^\r\n]|[^\\\r\n]))*|[^\r\n↵]*)""")


def _mask_header_value(match, kind):
    quote, closing = match["quote"] or "", match["closing"] or ""
    start, end = match.end(1) + len(quote), match.end() - len(closing)
    if _already_masked(match.string, start, end) or _header_reference(match.string[start:end], kind):
        return match[0]
    return match[1] + quote + MARK.format(kind) + closing


_HEADER_NAME = r"authorization|proxy-authorization|(?:set-)?cookie|(?:x-)?api-key|x-(?:auth|access|api)-token"
_JSON_HEADER = re.compile(
    rf"""(?P<quote>["'])(?P<header>{_HEADER_NAME}|(?:x-)?(?:(?:auth|access|api)-)?token)"""
    r"""(?P<escape>\\{0,3})(?P=quote)"""
    r"""[ \t]{0,64}:[ \t]{0,64}(?P=escape)(?P=quote)""", re.I | re.A)
_QUOTES_OR_EOL = re.compile(r"""["'\r\n]""")
_AUTH_SCHEME = re.compile(r"(bearer|basic)[ \t]+", re.I | re.A)
_FOLDED_BREAK = re.compile(r":[ \t]{0,64}\r?\n[ \t]{0,64}")
_FOLDED_HEAD = re.compile(
    rf"""(?<![A-Za-z0-9_-])(?P<outer>["']?)(?P<header>{_HEADER_NAME})[ \t]{{0,64}}\Z""", re.I | re.A)
_COOKIE_PAIR = re.compile(r"[A-Za-z0-9!#$%&*+.^_~|-]{1,128}=")
_BARE_SCHEME = re.compile(r"(?im)^[ \t]{0,64}(bearer|basic)[ \t]{1,64}", re.A)
_BEARER_TOKEN = re.compile(r"[A-Za-z0-9._~+/=-]{12,}")
_SPLIT_BEARER = re.compile(
    r"""(?i)(\bauthorization[ \t]*:[ \t]*bearer["']?[ \t]*\r?\n[ \t]*)"""
    r"""[A-Za-z0-9._~+/=-]+(?=[ \t]*(?:["']|\r?\n|\Z))""")
_BASIC_TOKEN = re.compile(r"[A-Za-z0-9+/]{2,}={0,2}")
_ESCAPED_AUTH = re.compile(
    r"(:(?<=(?i:authorization):)(?<![A-Za-z0-9](?i:authorization):)"
    r"(?:\\[ \t]|[ \t]{0,64})(?i:(bearer|basic))\\[ \t])"
    r"[A-Za-z0-9._~+/=-]+")


def _scheme_kind(scheme):
    return "token" if scheme.lower() == "bearer" else "credentials"


def _header_kind(header, value, start):
    if header.endswith("authorization"):
        scheme = _AUTH_SCHEME.match(value, start)
        return (scheme.end(), _scheme_kind(scheme[1])) if scheme else (start, None)
    return start, "cookie" if header.endswith("cookie") else "secret"


def _header_reference(value, kind):
    pattern = _COOKIE_REF if kind == "cookie" else _HEADER_REF if kind == "secret" else None
    return pattern is not None and pattern.fullmatch(value.rstrip(" \t"))


def _closing_quote(value, start, quote, escape=""):
    """Find a quote at the field's escaping level, stopping at a physical newline."""
    level = len(escape)
    for match in _QUOTES_OR_EOL.finditer(value, start):
        char = match[0]
        if char in "\r\n":
            return match.start()
        if char == quote:
            stop = match.start()
            run = stop
            while run > start and value[run - 1] == "\\":
                run -= 1
            slashes = stop - run
            # Each JSON string layer doubles preceding backslashes and adds one to the quote.
            delimiter = slashes == level if level == 2 else (slashes - level) % (2 * (level + 1)) == 0
            if delimiter:
                return stop - level
    return len(value)


def _mask_json_header(match):
    value, escape = match.string, match["escape"]
    start = match.start() - len(escape)
    if start < 0 or value[start:match.start()] != escape or value[start - 1:start] == "\\":
        return None
    start, kind = _header_kind(match["header"].lower(), value, match.end())
    if not kind:
        return None
    end = _closing_quote(value, match.end(), match["quote"], escape)
    if start < end and not (_already_masked(value, start, end) or _header_reference(value[start:end], kind)):
        return end, value[match.start():start] + MARK.format(kind)
    return None


def _mask_folded_header(match):
    value, start = match.string, match.end()
    head = _FOLDED_HEAD.search(value, max(0, match.start() - 96), match.start())
    if not head or start == len(value):
        return None
    quote = head["outer"]
    if not quote and value[start] in "\"'":
        quote = value[start]
        start += 1
    start, kind = _header_kind(head["header"].lower(), value, start)
    if not kind or start == len(value) or value[start] in "\r\n":
        return None
    if not quote and value[start] in "\"'":
        quote = value[start]
        start += 1
    if kind == "cookie" and not (_COOKIE_PAIR.match(value, start) or _MASKED.match(value, start)):
        return None
    if kind == "secret" and not (quote or match[0].endswith((" ", "\t"))):
        return None
    end = _closing_quote(value, start, quote) if quote else _line_end(value, start)
    if start < end and not (_already_masked(value, start, end) or _header_reference(value[start:end], kind)):
        return end, value[match.start():start] + MARK.format(kind)
    return None


def _mask_bare_scheme(match):
    value, start = match.string, match.end()
    end = _line_end(value, start)
    token = value[start:end].rstrip(" \t")
    kind = _scheme_kind(match[1])
    if kind == "token":
        valid = _BEARER_TOKEN.fullmatch(token)
    else:
        valid = len(token) % 4 == 0 and _BASIC_TOKEN.fullmatch(token)
        if valid and len(token) < 12:
            valid = b":" in b64decode(token)
    if valid:
        return start + len(token), match[0] + MARK.format(kind)
    return None


def _mask_cookie(match):
    start, end = match.end("head"), match.end()
    if (start == end or _already_masked(match.string, start, end)
            or _header_reference(match.string[start:end], "cookie")):
        return match[0]
    return (match["outer"] or "") + match["head"] + MARK.format("cookie")


_OUTPUT_KEYS = []


def _provider_pattern(prefix, body, kind):
    _OUTPUT_KEYS.append((re.compile(prefix + body), MARK.format(kind)))
    # Put the fixed-width check after the prefix so the regex can search for the prefix directly.
    return re.compile(rf"{prefix}(?<![A-Za-z0-9](?:{prefix})){body}"), lambda m: MARK.format(kind)


# Check the tail once per run of token characters before trying any prefixes inside it.
_JWT_TAIL = r"\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
_JWT = re.compile(rf"(?<![A-Za-z0-9_-])(?=[A-Za-z0-9_-]+{_JWT_TAIL})"
                  rf"([A-Za-z0-9_-]*?)eyJ(?<![A-Za-z0-9]eyJ)[A-Za-z0-9_-]{{8,}}{_JWT_TAIL}")


# Expanded command labels use ↵ and ⇥ for line breaks and tabs.
PATTERNS = [
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)", re.S),
     lambda m: MARK.format("private key")),
    _provider_pattern("sk-ant-", r"[A-Za-z0-9_-]{20,}", "api key"),
    _provider_pattern("sk-", r"(?:proj-)?[A-Za-z0-9_-]{20,}", "api key"),
    _provider_pattern("gh[pousr]_", r"[A-Za-z0-9]{30,}", "github token"),
    _provider_pattern("github_pat_", r"[A-Za-z0-9_]{20,}", "github token"),
    _provider_pattern("glpat-", r"[A-Za-z0-9_-]{20,}", "gitlab token"),
    _provider_pattern("xox[baprs]-", r"[A-Za-z0-9-]{10,}", "slack token"),
    _provider_pattern("(?:AKIA|ASIA)", r"[0-9A-Z]{16}(?![A-Za-z0-9])", "aws key"),
    _provider_pattern("[srp]k_", r"(?:live|test)_[A-Za-z0-9]{16,}", "stripe key"),
    _provider_pattern("npm_", r"[A-Za-z0-9]{36}(?![A-Za-z0-9])", "npm token"),
    _provider_pattern("hf_", r"[A-Za-z0-9]{30,}(?![A-Za-z0-9])", "hugging face token"),
    _provider_pattern("pypi-", r"[A-Za-z0-9_-]{50,}", "pypi token"),
    _provider_pattern(r"SG\.", r"[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}", "sendgrid key"),
    (re.compile(r"https://hooks\.slack\.com/services/[A-Za-z0-9/]+"), lambda m: MARK.format("slack webhook")),
    # A password inside a URL: scheme://user:PASSWORD@host
    (re.compile(r"(?<![a-zA-Z0-9+.\-])([a-zA-Z][a-zA-Z0-9+.\-]{0,30}://[^\s:/@]{1,200}:)([^\s@/]{1,200})(@)"),
     lambda m: m.group(1) + MARK.format("password") + m.group(3)),
    _provider_pattern("AIza", r"[0-9A-Za-z_-]{35}(?![A-Za-z0-9])", "google api key"),
    (re.compile(r"""(?i)(\bauthorization["']?[ \t]*[:=][ \t]*(?:\\?["'])?bearer[ \t]+)"""
                rf"(?:{_HEADER_QUOTED}|[A-Za-z0-9._~+/=\-]+)"),
     lambda m: _mask_header_value(m, "token")),
    (re.compile(r"""(?i)(\bauthorization["']?[ \t]*[:=][ \t]*(?:\\?["'])?basic[ \t]+)"""
                rf"(?:{_HEADER_QUOTED}|[A-Za-z0-9+/=]+)"),
     lambda m: _mask_header_value(m, "credentials")),
    # Cookie and Set-Cookie headers: the whole value (every cookie in it).
    (re.compile(rf"""(?i)(["'](?:set-)?cookie["'][ \t]*:[ \t]*){_HEADER_QUOTED}"""),
     lambda m: _mask_header_value(m, "cookie")),
    (_COOKIE_HEADER, _mask_cookie),
    (re.compile(r"""(?i)(\b(?:(?:x-)?api-key|x-(?:auth|access|api)-token)["']?[ \t]*:[ \t]*)"""
                rf"""(?:{_HEADER_QUOTED}|(?!\[redacted:)[^\s"',;↵⇥]+)"""),
     lambda m: _mask_header_value(m, "secret")),
    # curl -u user:password, -uuser:password, --user user:password, --user=user:password
    (re.compile(r"(?<![^\s\"'])(-u\s*|--user[=\s]\s*)([\"']?)([^\s:\"']{1,200}):(?!\[redacted:)[^\s\"']{1,200}"),
     lambda m: m.group(1) + m.group(2) + m.group(3) + ":" + MARK.format("password")),
    (re.compile(r"(?i)((?:password|passwd|secret|api[_-]?key|auth[_-]?token|access[_-]?key|token)"
                r"[\"']?[\s⇥]*[:=][\s⇥]*)((?!\x60)[^\s\"',;↵⇥]{6,})"),
     lambda m: m.group(1) + (m.group(2) if m.group(2).startswith("[redacted") or _code_value(m)
                             else MARK.format("secret"))),
]


def provider_key(value, secret):
    """Mask the configured value in provider output, including keys without a known prefix."""
    if not secret:
        return value
    if isinstance(value, str):
        return value.replace(secret, MARK.format("provider key"))
    if isinstance(value, list):
        return [provider_key(item, secret) for item in value]
    if isinstance(value, dict):
        return {key: provider_key(item, secret) for key, item in value.items()}
    return value


def _mask_text(value):
    if '"' in value or "'" in value:
        value = _replace_spans(value, _JSON_HEADER, _mask_json_header)
    if "\n" in value:
        value = _SPLIT_BEARER.sub(lambda m: m[1] + MARK.format("token"), value)
        value = _replace_spans(value, _FOLDED_BREAK, _mask_folded_header)
    if "\\ " in value or "\\\t" in value:
        value = _ESCAPED_AUTH.sub(lambda m: m[1] + MARK.format(_scheme_kind(m[2])), value)
    if ".eyJ" in value:
        value = _JWT.sub(lambda m: m[1] + MARK.format("token"), value)
    for pattern, replace in PATTERNS:
        value = pattern.sub(replace, value)
    lower = value.lower()
    if "bearer" in lower or "basic" in lower:
        value = _replace_spans(value, _BARE_SCHEME, _mask_bare_scheme)
    return value


def text(value):
    if not isinstance(value, str) or not value or not _may_mask(value):
        return value
    return _mask_text(_mask_assignments(value))


def terminal(value):
    """Mask terminal text while it is still whole, keeping newlines and tabs."""
    masked = text(value)
    cleaned = clean(masked, tab=None)
    return masked if cleaned == masked else text(cleaned)


def saved_output(value):
    # Shell commands like printf can join a key to the preceding word.
    value = terminal(value)
    for pattern, mark in _OUTPUT_KEYS:
        value = pattern.sub(mark, value)
    return value


def command(value):
    """Mask a shell command line. On top of terminal(): the value of every key-like flag or
    assignment (--api-key x, DB_PASSWORD=z), short ones too. Only for command lines: in a reply,
    a file or a diff the same shapes are ordinary code (sorted(rows, key=len))."""
    if not isinstance(value, str) or not value:
        return value

    def mask(part):
        return _mask_text(_mask_shell_secrets(_mask_assignments(part)))

    masked = mask(value)
    cleaned = clean(masked, tab=None)
    return masked if cleaned == masked else mask(cleaned)


_PATH_ASSIGNMENT = re.compile(rf"(?i){_ASSIGNMENT_KEY}=")


def path(value):
    """Mask each component of a file name while preserving its directory separators."""
    parts = value.split("/")
    for index, part in enumerate(parts):
        if "=" in part and (match := _PATH_ASSIGNMENT.search(part)) and match.end() < len(part):
            parts[index] = text(part[:match.end()]) + MARK.format("secret")
        else:
            parts[index] = text(part)
    return "/".join(parts)


def deep(value):
    """Redact every string inside lists and dicts."""
    if isinstance(value, str):
        return text(value)
    if isinstance(value, list):
        return [deep(item) for item in value]
    if isinstance(value, dict):
        return {
            key: MARK.format("credentials")
            if isinstance(key, str) and key.lower() in {
                "authorization", "proxy-authorization", "x-api-key", "api-key",
                "x-auth-token", "x-access-token", "x-api-token", "cookie", "set-cookie"}
            else deep(item)
            for key, item in value.items()
        }
    return value


# The possible unfinished forms. Match only a suffix that can still take on a
# different meaning as more input arrives. terminal() makes every masking decision.
_PROVIDER_PREFIXES = (
    "sk-", "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_", "glpat-",
    "xoxb-", "xoxp-", "xoxa-", "xoxr-", "xoxs-", "AKIA", "ASIA", "AIza",
    "sk_live_", "sk_test_", "rk_live_", "rk_test_", "pk_live_", "pk_test_", "npm_",
    "hf_", "pypi-", "SG.", "https://hooks.slack.com/services/", "eyJ",
)
_ASSIGNMENT_WORDS = ("password", "passwd", "secret", "api_key", "api-key", "apikey",
                     "auth_token", "auth-token", "authtoken", "access_key", "access-key",
                     "accesskey", "token")
_HEADER_WORDS = ("authorization", "proxy-authorization", "cookie", "set-cookie",
                 "api-key", "x-api-key", "x-auth-token", "x-access-token", "x-api-token")
_PROVIDER_HEAD = "|".join(map(re.escape, _PROVIDER_PREFIXES))
_MASK_CUES = (*_PROVIDER_PREFIXES, "-----BEGIN ", "://", "--user", "-u")
_LABEL_CUES = ("password", "passwd", "secret", "key", "token", "authorization", "cookie")


def _may_mask(value):
    lower = value.lower()
    if "bearer" in lower or "basic" in lower:
        return True
    if (":" in value or "=" in value) and any(label in lower for label in _LABEL_CUES):
        return True
    return any(prefix in value for prefix in _MASK_CUES)


_STREAM_ASSIGNMENT = re.compile(rf"""(?i){_ASSIGNMENT_KEY}(?:\\{{1,3}}["']|["'`])?\s*[:=]\s*""")
_STREAM_HEADER = re.compile(
    rf"(?i)(?:(?P<escape>\\{{0,3}})[\"'])?(?P<name>{_HEADER_NAME}|token)"
    r"""[\\"']*[ 	]*[:=][ 	]*(?:
[ 	]*)?""")
_STREAM_VALUE = re.compile(
    rf"(?<![A-Za-z0-9])(?:{_PROVIDER_HEAD})[A-Za-z0-9_.~/=-]*\Z"
    r"|(?im:^[ \t]{0,64}(?:bearer|basic)[ \t]+[A-Za-z0-9._~+/=-]*[ \t]*)\Z"
    r"|(?:^|(?<=[\s\"']))(?:-u[ \t]*|--user[=\s]+)[\"']?[^\s\"']*\Z"
    r"|(?<![a-zA-Z0-9+.\-])[a-zA-Z][a-zA-Z0-9+.\-]{0,30}://[^\s/@]{0,402}\Z"
)
_PRIVATE_START = "-----BEGIN "
_PRIVATE_OPEN = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|-----BEGIN (?:[A-Z0-9 ]*PRIVATE KEY-{1,4}|[A-Z0-9 ]*)\Z")
_PRIVATE_END = re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY-----")
_PREFIXES = {
    word[:length]
    for word in (*_PROVIDER_PREFIXES, _PRIVATE_START, "-u", "--user")
    for length in range(1, len(word))
} | {"-u", "--user"}
_FOLDED_PREFIXES = {
    word[:length]
    for word in (*_ASSIGNMENT_WORDS, *_HEADER_WORDS, "bearer", "basic")
    for length in range(1, len(word) + 1)
}
_STREAM_WORD = re.compile(r"""[\\"']*[A-Za-z0-9_.:/-]*(?:[\\"'`]*[ \t]*)\Z""")
_ASCII_ALNUM = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")

_URL_INTRO = re.compile(r"[a-zA-Z][a-zA-Z0-9+.\-]{0,30}:/{0,1}\Z")
_SPACED_KEY = re.compile(r"(?i)api (?:k(?:e(?:y)?)?)?[\"'`]*[ \t]*\Z")


def _open_header(value, match):
    start = match.end()
    if _LINE_END.search(value, start):
        return False
    quote_at = match.start() + len(match["escape"] or "")
    if field := _JSON_HEADER.match(value, quote_at):
        return _closing_quote(value, field.end(), field["quote"], field["escape"]) == len(value)
    name = match["name"].lower()
    if name == "token":
        return False  # the usual assignment rule handles an unquoted Token field
    if name.endswith("cookie") or "\n" in match[0]:
        return True  # these consume the rest of a logical line
    if not name.endswith("authorization"):
        return _value_end(value, start, stop_at_line=True) == len(value)
    if scheme := _AUTH_SCHEME.match(value, start):
        return _value_end(value, scheme.end(), stop_at_line=True) == len(value)
    return True  # a quoted or shell-escaped scheme may be split across chunks


class Stream:
    """Keep unfinished credentials out of the output until the regular masker can read them."""

    def __init__(self, secret="", *, tab=None, already_clean=False):
        self.cleaner = None if already_clean else StreamCleaner(tab=tab)
        self.secret = secret
        self.pending = ""
        self.previous = ""

    def _mask(self, value):
        return terminal(provider_key(value, self.secret))

    def feed(self, chunk):
        chunk = self.cleaner.feed(chunk) if self.cleaner is not None else chunk
        if not self.pending and not self.secret and chunk.endswith("\n") and not _may_mask(chunk):
            # A complete ordinary line has no unfinished credential and needs no regex passes.
            self.previous = "\n"
            return chunk
        value = self.pending + chunk
        if not value:
            return ""
        # The preceding character retains word and line boundaries when a fragment
        # that was already printed is immediately followed by a new piece of text.
        source = self.previous + value
        boundary = len(self.previous)
        cut = len(source)
        floor = boundary
        if "-----" in source:
            last_end = 0
            for match in _PRIVATE_END.finditer(source):
                last_end = match.end()
            if match := _PRIVATE_OPEN.search(source, last_end):
                cut = min(cut, match.start())
            elif last_end:
                floor = max(floor, last_end)
        if not source.endswith("\n"):
            if match := _STREAM_VALUE.search(source, floor):
                cut = min(cut, match.start())
        if ":" in source or "=" in source:
            for match in _STREAM_ASSIGNMENT.finditer(source, boundary):
                start = match.end()
                if quote := _ESCAPED_VALUE.match(source, start):
                    end = _closing_quote(source, quote.end(), quote["quote"], quote["escape"])
                else:
                    end = _value_end(source, start, stop_at_line=True)
                if end == len(source):
                    cut = min(cut, match.start())
            for match in _STREAM_HEADER.finditer(source, boundary):
                if _open_header(source, match):
                    cut = min(cut, match.start())
        if self.secret:
            # A complete configured key can be painted as a marker immediately.
            # Only a proper prefix still needs to wait.
            for length in range(min(len(self.secret) - 1, len(source)), 0, -1):
                if source.endswith(self.secret[:length]):
                    cut = min(cut, len(source) - length)
                    break
        if not source.endswith("\n"):
            tail = _STREAM_WORD.search(source, max(floor, len(source) - 64))
            if tail:
                for pos in range(tail.start(), len(source)):
                    suffix = source[pos:]
                    word = suffix.strip(" \t\\\"'`").lower()
                    if (word in _FOLDED_PREFIXES or (not word and suffix[0] in "\\\"'") or
                            (suffix in _PREFIXES and (pos == 0 or source[pos - 1] not in _ASCII_ALNUM)) or
                            _URL_INTRO.fullmatch(suffix)):
                        cut = min(cut, pos)
                        break
            if match := _SPACED_KEY.search(source, max(floor, len(source) - 64)):
                cut = min(cut, match.start())
            # Private-key and option prefixes can end in spaces or punctuation.
            for pos in range(max(floor, len(source) - len(_PRIVATE_START)), len(source)):
                if source[pos:] in _PREFIXES and not source[pos].isalnum():
                    cut = min(cut, pos)
                    break
        if cut < len(source):
            start = source.rfind("\n", 0, cut) + 1
            if _BARE_SCHEME.match(source, start):
                cut = min(cut, start)
        cut = max(boundary, cut)
        self.pending = source[cut:]
        if cut == boundary:
            return ""
        self.previous = source[cut - 1]
        return self._mask(source[:cut])[boundary:]

    def end(self):
        rest = self.cleaner.end() if self.cleaner is not None else ""
        value = self.previous + self.pending + rest
        text = self._mask(value)[len(self.previous):]
        self.pending = self.previous = ""
        return text
