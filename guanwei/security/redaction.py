"""Best-effort credential removal for text crossing storage and network boundaries."""
import re
from urllib.parse import unquote


MASK = "***"
_PEM = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ ){0,4}PRIVATE KEY-----.*?"
    r"(?:-----END (?:[A-Z0-9]+ ){0,4}PRIVATE KEY-----|\Z)", re.DOTALL,
)
_NON_NEWLINE = re.compile(r"[^\r\n]+")
_URL = re.compile(r"""\b[a-z][a-z0-9+.-]{0,31}://[^\s<>"']+""", re.I | re.ASCII)
_AUTHORITY = re.compile(r"[^/?#]+")
_WEBHOOK = re.compile(r"(/(?:open-apis/bot/(?:v2/)?hook|api/webhooks|services)/)[^?#\s]+", re.I)
_QUERY_ITEM = re.compile(r"""([?&;#])([^?&;#=\s"'<>]+)=([^&;#\s"'<>]*)""")
_MONITOR_QUERY = re.compile(r"""\?[^\s<>"']+""")
_MONITOR_AUTH = re.compile(r"\b(?:Bearer|Basic)[ \t]+\S+", re.I | re.ASCII)
_FIELD = re.compile(
    r"""(?<![\w.-])(?:--)?([a-z_][\w.-]{0,95})["']?[ \t]*[:=][ \t]*""", re.I | re.ASCII,
)
_CLI = re.compile(
    r"--(?:password|passwd|token|api-key|access-token|client-secret|secret-key)[ \t]+", re.I,
)
_VALUE = re.compile(
    r'''"(?:[^"\\\r\n]++|\\[^\r\n])*+"?|'(?:[^'\\\r\n]++|\\[^\r\n])*+'?|[^\s,;}\]]+'''
)
_HEADER_VALUE = re.compile(r"[^\r\n]+")
_JSON_PUNCTUATION = re.compile(r'''\\[\s\S]|["{}\[\]]''')
_AUTH_SCHEME = re.compile(r"\b(Bearer|Basic)([ \t]+)[a-z0-9_~+/=.-]+", re.I | re.ASCII)
_TOKEN = re.compile(
    r"\b(?:sk[-_]|gh[pousr]_|github_pat_|glpat-|xox[baprs]-)[\w.-]+"
    r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|\beyJ[\w-]+\.[\w-]+\.[\w-]+", re.ASCII | re.I,
)
_HEADERS = {"authorization", "proxyauthorization", "cookie", "setcookie"}
_SENSITIVE_SUFFIXES = (
    "password", "passwd", "pwd", "token", "secret", "secretkey", "apikey", "accesskey",
    "accesskeyid", "sessionid", "privatekey", "signingkey", "credential", "credentials", "signature",
)


def _sensitive(key):
    name = key.lower().replace("_", "").replace("-", "").replace(".", "")
    return name in _HEADERS or name in {"key", "sig", "auth"} or name.endswith(_SENSITIVE_SUFFIXES)


def _mask_lines(text):
    return _NON_NEWLINE.sub(MASK, text)


def _url(match):
    prefix, _, address = match.group().partition("://")
    host = _AUTHORITY.match(address)
    if host and "@" in host.group():
        address = MASK + "@" + host.group().rsplit("@", 1)[1] + address[host.end():]
    # Common hook credentials are embedded in URL paths instead of query fields.
    if "/open-apis/bot/" in address or address.lower().startswith(
        ("hooks.slack.com/", "discord.com/api/webhooks/", "discordapp.com/api/webhooks/")
    ):
        address = _WEBHOOK.sub(lambda m: m[1] + MASK, address)
    return prefix + "://" + _QUERY_ITEM.sub(_query, address)


def _query(match):
    return match[1] + match[2] + "=" + MASK if _sensitive(unquote(match[2])) else match.group()


def _container_end(text, start):
    depth = 1
    quoted = False
    for item in _JSON_PUNCTUATION.finditer(text, start + 1):
        token = item.group()
        if token == '"':
            quoted = not quoted
        elif not quoted:
            if token in ("{", "["):
                depth += 1
            elif token in ("}", "]"):
                depth -= 1
                if depth == 0:
                    return item.end()
    return len(text)


def _fields(text, pattern, *, cli=False, strict=False):
    parts = []
    cursor = 0
    for item in pattern.finditer(text):
        if item.start() < cursor or (not cli and not _sensitive(item[1])):
            continue
        # The query-specific pass retains unrelated parameters after this one.
        if not cli and item.start() and text[item.start() - 1] in "?&;#":
            continue
        start = item.end()
        # A pretty-printed JSON value may start on the next line.
        if start < len(text) and text[start] in "\r\n":
            while start < len(text) and text[start] in "\r\n \t":
                start += 1
            if start == len(text) or text[start] not in "\"'[{":
                continue
        if start == len(text):
            break
        if text[start] in "[{":
            end = _container_end(text, start)
            # Preserve physical line numbers in diagnostics even when the secret
            # is a nested credential object rather than a scalar.
            parts.extend((text[cursor:start], '"' + MASK + '"' + _NON_NEWLINE.sub("", text[start:end])))
            cursor = end
            continue
        header = strict or (not cli and item[1].lower().replace("-", "") in _HEADERS)
        value_pattern = _HEADER_VALUE if header and text[start] not in "\"'" else _VALUE
        value = value_pattern.match(text, start)
        if not value:
            continue
        quote = text[start] if text[start] in "\"'" else ""
        parts.extend((text[cursor:start], quote + MASK + quote))
        cursor = value.end()
    if not parts:
        return text
    parts.append(text[cursor:])
    return "".join(parts)


def redact(text: str) -> str:
    """Mask common credentials while preserving the original line delimiters."""
    if "-----BEGIN " in text:
        text = _PEM.sub(lambda m: _mask_lines(m.group()), text)
    if "://" in text:
        text = _URL.sub(_url, text)
    # Also handle relative HTTP request targets with encoded query names.
    if any(delimiter in text for delimiter in "?&;#"):
        text = _QUERY_ITEM.sub(_query, text)
    if "=" in text or ":" in text:
        text = _fields(text, _FIELD)
    if "--" in text:
        text = _fields(text, _CLI, cli=True)
    text = _AUTH_SCHEME.sub(lambda m: m[1] + m[2] + MASK, text)
    return _TOKEN.sub(MASK, text)


def redact_monitor(text: str) -> str:
    """Monitor logs also suppress entire URLs, raw query strings and credential suffixes."""
    text = _URL.sub("[URL]", text)
    text = _MONITOR_QUERY.sub("?[已隐藏]", text)
    text = _MONITOR_AUTH.sub(MASK, text)
    return _fields(redact(text), _FIELD, strict=True)


def redact_data(value):
    """Return a sanitized copy of JSON-like structured data, including named secret fields."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        clean = {}
        for key, item in value.items():
            if isinstance(key, str) and _sensitive(key):
                clean[key] = _mask_lines(item) if isinstance(item, str) else MASK
            else:
                clean[redact(key) if isinstance(key, str) else key] = redact_data(item)
        return clean
    if isinstance(value, (list, tuple)):
        return type(value)(redact_data(item) for item in value)
    return value
