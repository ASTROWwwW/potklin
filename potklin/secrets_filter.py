"""Find credentials in text, to refuse a note or to redact an export.

Every pattern starts only at a token boundary and bounds what it repeats, so hostile input stays linear. It errs
towards matching: what it lets through on purpose is a count, a type, a placeholder or a reference to code.
It is a filter, not a guarantee: read anything before sharing it.
"""
import re

FIXED = re.compile(
    r"(?i)"
    r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY-----(?:(?s:.{0,20000}?)-----END [A-Z ]{0,40}PRIVATE KEY-----|(?s:.*))"
    r"|\bauthorization[\"']?[ \t]{0,8}[:=][ \t]{0,8}[\"']?(?:basic|bearer|token|apikey)[ \t]{1,8}"
    r"[A-Za-z0-9._~+/=-]{8,500}"
    r"|\bbearer[ \t]{1,8}[A-Za-z0-9._~+/-]{16,500}=*"
    r"|\b(?:gh[pousr]_[A-Za-z0-9]{20,255}|github_pat_[A-Za-z0-9_]{20,255}|sk-[A-Za-z0-9_-]{20,255}"
    r"|AKIA[0-9A-Z]{16}|xox[abprs]-[A-Za-z0-9-]{10,255})"
    r"|(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{10,3000}\.[A-Za-z0-9_-]{10,3000}\.[A-Za-z0-9_-]{10,3000}"
    r"|(?<=://)[^/\s:@]{1,100}:[^/\s@]{1,200}@")
ASSIGNMENT = re.compile(
    r"(?i)(?<![\w.-])(?P<name>[\w.-]{0,60}?(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key"
    r"|private[_-]?key|(?<=[_-])pass)s?(?-i:(?![a-z]))[\w.-]{0,60})"
    r"(?:\\?[\"'])?"
    # A type annotation, only when an assignment follows it.
    r"(?:[ \t]{0,8}:[ \t]{0,8}(?:Optional\[[\w\[\], |]{0,40}\]|str|bytes|String|string|int)(?=[ \t]{0,8}=(?!=)))?"
    r"[ \t]{0,8}(?::=|=>|==|!=|=|:)[ \t]{0,8}"
    r"(?:\\?\"(?P<double>(?:[^\"\\\n]|\\[^\"\n]){0,300})\\?\"|\\?'(?P<single>(?:[^'\\\n]|\\[^'\n]){0,300})\\?'"
    r"|(?P<bare>[^\s\"',;}]{1,300}))")
PLACEHOLDERS = {"", "...", "none", "null", "nil", "undefined", "true", "false", "str", "int", "bytes", "string",
                "optional", "****", "xxx"}
REFERENCE_ROOTS = {"os", "self", "request", "config", "settings", "env", "process", "args", "ctx", "app", "options"}
COUNT_WORDS = {"tokens", "limit", "count", "size", "max", "min", "len", "length", "rotation", "ttl", "days",
               "budget", "expiry", "lifetime"}
NAME_PARTS = re.compile(r"[_.\-]|(?<=[a-z])(?=[A-Z])")


def harmless(name, value, quoted):
    text = value.strip().rstrip(").,:…]>")
    if text.casefold() in PLACEHOLDERS or value.startswith(("<", "${", "{{", "$(", "%(")) or "getenv" in value:
        return True
    if not quoted:
        root = re.split(r"[.\[(]", text, maxsplit=1)[0]
        if (root in REFERENCE_ROOTS and re.search(r"[.\[(]", value)) or value.endswith("("):
            return True
    if COUNT_WORDS & {part.casefold() for part in NAME_PARTS.split(name)}:
        return bool(re.fullmatch(r"\d+(?:\.\d+)?", text)) or (not quoted and text.isalpha())
    return False


def spans(text):
    """Sorted, merged (start, end) ranges that hold a credential."""
    found = [match.span() for match in FIXED.finditer(text)]
    for match in ASSIGNMENT.finditer(text):
        quoted = match["bare"] is None
        value = next(v for v in (match["double"], match["single"], match["bare"]) if v is not None)
        if not harmless(match["name"], value, quoted):
            found.append(match.span())
    merged = []
    for start, end in sorted(found):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def contains_secret(text):
    return bool(spans(text))


def redact_secrets(text, mark="[secret removed]"):
    pieces, last = [], 0
    for start, end in spans(text):
        pieces += [text[last:start], mark]
        last = end
    return "".join(pieces) + text[last:]
