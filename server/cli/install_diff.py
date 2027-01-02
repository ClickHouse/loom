"""Redacted unified diffs for install and uninstall previews."""

from __future__ import annotations

import difflib
import json
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

_JSON_PAIR = re.compile(r'("(?:\\.|[^"\\])*"\s*:\s*)"((?:\\.|[^"\\])*)"')
_TOML_PAIR = re.compile(r"""^(\s*(?:[A-Za-z0-9_.-]+|"(?:\\.|[^"\\])*"|'[^']*')\s*=\s*)(.*)$""")
_BEARER = re.compile(r"(?i)\b(Bearer)\s+[^\s\"',}]+")
_AUTH_HEADER = re.compile(r"(?i)\b(Authorization\s*:\s*)(?:(?:Bearer)\s+)?[^\s\"',}]+")
# Userinfo belongs to the authority; @ in a path, query or fragment stays untouched.
_URL_USERINFO = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)([^/@?#\s\"\\<>\[\]]+)@")
# A surrogate pair occupies one decoded character, just like a single JSON escape.
_JSON_CHARACTER = re.compile(
    r"\\u[dD][89aAbB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}"
    r"|\\u[0-9a-fA-F]{4}|\\.|[^\\]"
)
_URL_QUERY = re.compile(r"(?i:([?&]([^=&#\s\"']+)=)([^&#\s\"']+))")
_URL_TEXT = re.compile(
    r""""(?:\\.|[^"\\])*"|'[^']*'|""" + _URL_USERINFO.pattern + "|" + _URL_QUERY.pattern
)
_JSON_SCALAR = re.compile(r'"(?:\\.|[^"\\])*"|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|true|false|null')
_JSON_TOKEN = re.compile(r"//[^\n]*|/\*.*?\*/|" + _JSON_SCALAR.pattern + r"|[^\s]", re.DOTALL)
_SENSITIVE_PARTS = (
    "authorization",
    "token",
    "secret",
    "password",
    "passwd",
    "api_key",
    "api-key",
    "apikey",
    "cookie",
    "credential",
    "private_key",
    "access_key",
    "session_key",
)


@dataclass
class PlannedFile:
    path: Path
    before: str | None
    after: str | None
    label: str = ""


@dataclass
class InstallPreview:
    files: list[PlannedFile] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def note(self, line: str) -> None:
        if line not in self.notes:
            self.notes.append(line)

    def add(self, path: Path, before: str | None, after: str | None, label: str = "") -> None:
        if before == after:
            return
        for existing in self.files:
            if existing.path == path:
                existing.after = after
                if label and not existing.label:
                    existing.label = label
                return
        self.files.append(PlannedFile(path, before, after, label))

    def read(self, path: Path) -> str | None:
        for change in self.files:
            if change.path == path:
                return change.after
        return path.read_bytes().decode("utf-8") if path.exists() else None


def _sensitive_key(key: str) -> bool:
    key = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", key)
    lower = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key).strip().lower()
    if lower.endswith("_env_var"):
        return False
    return any(part in lower for part in _SENSITIVE_PARTS)


def _redact_json_pair(match: re.Match[str]) -> str:
    prefix = match.group(1)
    key_text = prefix[: prefix.rfind(":")].strip()
    try:
        key = json.loads(key_text)
    except ValueError:
        key = key_text.strip('"')
    if isinstance(key, str) and _sensitive_key(key):
        return prefix + '"<redacted>"'
    return match.group(0)


def _redact_json_blocks(text: str) -> str:
    tokens = [m for m in _JSON_TOKEN.finditer(text) if not m.group().startswith(("//", "/*"))]
    replacements: list[tuple[int, int]] = []
    depth = 0
    sensitive_depth: int | None = None
    for index, token in enumerate(tokens):
        value = token.group()
        sensitive = False
        if index >= 2 and tokens[index - 1].group() == ":":
            try:
                key = json.loads(tokens[index - 2].group())
            except ValueError:
                key = None
            sensitive = isinstance(key, str) and (
                _sensitive_key(key) or key.lower() in ("headers", "http_headers")
            )
        if value in ("{", "["):
            depth += 1
            if sensitive_depth is None and sensitive:
                sensitive_depth = depth
        elif value in ("}", "]"):
            if sensitive_depth == depth:
                sensitive_depth = None
            depth -= 1
        elif (sensitive or sensitive_depth is not None) and _JSON_SCALAR.fullmatch(value):
            is_key = index + 1 < len(tokens) and tokens[index + 1].group() == ":"
            if not is_key:
                replacements.append((token.start(), token.end()))
    for start, end in reversed(replacements):
        text = text[:start] + '"<redacted>"' + text[end:]
    return text


def _redact_header_arguments(text: str) -> str:
    tokens = [m for m in _JSON_TOKEN.finditer(text) if not m.group().startswith(("//", "/*"))]
    replacements: list[tuple[int, int, str]] = []
    header_next = False
    for token in tokens:
        if not token.group().startswith('"'):
            continue
        try:
            value = json.loads(token.group())
        except ValueError:
            continue
        if header_next:
            replacements.append((token.start(), token.end(), '"<redacted>"'))
        elif value.startswith(("--header=", "-H=")):
            flag = value.split("=", 1)[0]
            replacements.append((token.start(), token.end(), json.dumps(flag + "=<redacted>")))
        header_next = value in ("--header", "-H")
    for start, end, replacement in reversed(replacements):
        text = text[:start] + replacement + text[end:]
    return text


def _query_param_secret(name: str) -> bool:
    return _sensitive_key(name) or name.lower() in ("key", "auth")


def _query_secret_spans(value: str) -> list[tuple[int, int]]:
    return [
        match.span(3) for match in _URL_QUERY.finditer(value) if _query_param_secret(match.group(2))
    ]


def _redact_uri_token(match: re.Match[str]) -> str:
    text = match.group()
    try:
        value = json.loads(text) if text.startswith('"') else text
    except ValueError:
        value = text
    if value == text:
        text = _URL_USERINFO.sub(r"\1<redacted>@", text)
        return _URL_QUERY.sub(
            lambda pair: (
                pair.group(1) + "<redacted>"
                if _query_param_secret(pair.group(2))
                else pair.group(0)
            ),
            text,
        )
    spans = [secret.span(2) for secret in _URL_USERINFO.finditer(value)]
    spans += _query_secret_spans(value)
    if not spans:
        return text
    # Keep the original spelling of escaped separators and other JSON bytes.
    positions = [char.start() + 1 for char in _JSON_CHARACTER.finditer(text[1:-1])]
    positions.append(len(text) - 1)
    for start, end in sorted(spans, reverse=True):
        text = text[: positions[start]] + "<redacted>" + text[positions[end] :]
    return text


def _redact_line(line: str, secrets: tuple[str, ...]) -> str:
    redacted = line
    for secret in secrets:
        if not secret:
            continue
        redacted = redacted.replace(secret, "<redacted>")
        encoded = json.dumps(secret)[1:-1]
        if encoded != secret:
            redacted = redacted.replace(encoded, "<redacted>")
    redacted = _URL_TEXT.sub(_redact_uri_token, redacted)
    redacted = _BEARER.sub(r"\1 <redacted>", redacted)
    redacted = _AUTH_HEADER.sub(r"\1<redacted>", redacted)
    redacted = _JSON_PAIR.sub(_redact_json_pair, redacted)
    toml = _TOML_PAIR.match(redacted)
    if toml:
        key = toml.group(1).split("=")[0].strip()
        if _sensitive_key(key):
            redacted = f'{toml.group(1)}"<redacted>"'
    return redacted


def _toml_secrets(text: str) -> tuple[str, ...]:
    try:
        doc = tomllib.loads(text)
    except ValueError:
        return ()
    values: list[str] = []

    def visit(value: object, sensitive: bool = False) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                visit(
                    child,
                    sensitive or _sensitive_key(key) or key.lower() in ("headers", "http_headers"),
                )
        elif isinstance(value, list):
            header_next = False
            for child in value:
                if (
                    isinstance(child, str)
                    and child
                    and (header_next or child.startswith(("--header=", "-H=")))
                ):
                    values.append(child)
                else:
                    visit(child, sensitive)
                header_next = child in ("--header", "-H")
        elif isinstance(value, str) and sensitive and value:
            values.append(value)

    visit(doc)
    return tuple(values)


def redact_text(text: str, secrets: tuple[str, ...] = ()) -> str:
    """`text` with every token, credential and header value replaced by `<redacted>`."""
    secrets = (*secrets, *_toml_secrets(text))
    for secret in secrets:
        if secret:
            text = text.replace(secret, "<redacted>" + "\n" * secret.count("\n"))
    from server.cli.install_toml import _STRINGS

    def redact_literal(match: re.Match[str]) -> str:
        if not match.group().startswith(('"', "'")):
            return match.group()
        try:
            value = tomllib.loads("value = " + match.group())["value"]
        except ValueError:
            return match.group()
        return (
            ('"<redacted>"' + "\n" * match.group().count("\n"))
            if value in secrets
            else match.group()
        )

    text = _STRINGS.sub(redact_literal, text)
    pre = _redact_header_arguments(_redact_json_blocks(text))
    pre = _JSON_PAIR.sub(_redact_json_pair, pre)
    lines = []
    headers = False
    for line in pre.split("\n"):
        if line.lstrip().startswith("["):
            headers = bool(re.search(r"(?i)(?:http_headers|headers)[\"']?\s*\]", line))
        pair = _TOML_PAIR.match(line)
        if pair and (headers or re.search(r"(?i)(?:http_headers|headers)[\"']?\s*=", line)):
            line = pair.group(1) + '"<redacted>"'
        lines.append(_redact_line(line, secrets))
    return "\n".join(lines)


def unified_diff(
    path: Path,
    before: str | None,
    after: str | None,
    *,
    secrets: tuple[str, ...] = (),
) -> str:
    """A redacted unified diff from `before` (None: no file) to `after` (None: delete)."""
    if before == after:
        return ""
    old = redact_text(before, secrets).splitlines() if before is not None else []
    new = redact_text(after, secrets).splitlines() if after is not None else []
    fromfile = str(path) if before is not None else "/dev/null"
    tofile = str(path) if after is not None else "/dev/null"
    raw_old = before.splitlines() if before is not None else []
    raw_new = after.splitlines() if after is not None else []
    # A malformed multiline value can collapse lines during redaction.
    if len(old) != len(raw_old):
        old = ["<redacted>"] * len(raw_old)
    if len(new) != len(raw_new):
        new = ["<redacted>"] * len(raw_new)
    diff = list(
        difflib.unified_diff(raw_old, raw_new, fromfile=fromfile, tofile=tofile, lineterm="")
    )
    if not diff:
        return f"--- {fromfile}\n+++ {tofile}\n@@ -1 +1 @@\n-<redacted>\n+<redacted>\n"
    lines = diff[:2]
    old_index = new_index = 0
    for line in diff[2:]:
        hunk = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
        if hunk:
            old_index = max(int(hunk.group(1)) - 1, 0)
            new_index = max(int(hunk.group(2)) - 1, 0)
            lines.append(line)
        elif line.startswith("-"):
            lines.append("-" + old[old_index])
            old_index += 1
        elif line.startswith("+"):
            lines.append("+" + new[new_index])
            new_index += 1
        else:
            lines.append(" " + old[old_index])
            old_index += 1
            new_index += 1
    return "\n".join(lines) + "\n"


def render_preview(preview: InstallPreview, *, secrets: tuple[str, ...] = ()) -> str:
    parts: list[str] = []
    for note in preview.notes:
        clean = redact_text(note, secrets)
        parts.append(clean if clean.endswith("\n") else clean + "\n")
    for change in preview.files:
        rendered = unified_diff(change.path, change.before, change.after, secrets=secrets)
        if rendered:
            parts.append(rendered)
    return "".join(parts)
