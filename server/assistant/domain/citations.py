"""The citations an assistant answer writes, as its instructions ask for them:
`[memory:<key>@v<version>]`, `[doc:<source_uri> § <section>]` (the section optional),
`[help:<docs path> § <section>]` (a page of Loom's documentation, the section optional),
`[code:<path>:<line>]`, `[live:<12 to 64 hex>]` (the start of a `live.query` call's
receipt digest, as its `cite` marker gives it), and each fenced `sql` block, which holds a
statement exactly as a query op (`QUERY_STATEMENTS`) ran it. Pure: the checks against
Loom are in the app layer."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal

# A key may hold `@` (an email): it runs to the last `@v<version>]`.
_MEMORY = re.compile(r"\[memory:(?P<key>[^\]\s]+)@v(?P<version>\d+)\]")
# An optional `, revision <n>` note follows the section; any other comma is the section's.
_DOC = re.compile(
    r"\[doc:(?P<uri>[^\]§]+?)(?:\s*§\s*(?P<section>[^\]]+?))?\s*"
    r"(?:,\s*revision\s+(?P<revision>\d+))?\]"
)
_HELP = re.compile(r"\[help:(?P<path>[^\]§\s]+?)(?:\s*§\s*(?P<section>[^\]]+?))?\s*\]")
_CODE = re.compile(r"\[code:(?P<path>[^\]\s]+?):(?P<line>\d+)\]")
# Twelve hex digits at least: a shorter marker stays plain text.
_LIVE = re.compile(r"\[live:(?P<digest>[0-9a-f]{12,64})\]")
_SQL = re.compile(r"```sql[ \t]*\n(?P<sql>.*?)\n```", re.DOTALL | re.IGNORECASE)
_BRACKETED = (_MEMORY, _DOC, _HELP, _CODE, _LIVE)


@dataclass(frozen=True)
class Citation:
    """One citation: its kind (`memory`, `doc`, `help`, `code`, `sql`, `live`), its text
    as written, and what it names."""

    kind: Literal["memory", "doc", "help", "code", "sql", "live"]
    text: str
    key: str = ""
    source_uri: str = ""
    section: tuple[str, ...] = ()
    path: str = ""
    sql: str = ""
    revision: str = ""
    # For live: the start of the receipt digest it names.
    digest: str = ""

    @property
    def ref(self) -> str:
        """What a reader opens: the memory key, the document's source, the docs page or the
        code path; '' for sql and live, whose reference is what verified them."""
        return {
            "memory": self.key,
            "doc": self.source_uri,
            "help": self.path,
            "code": self.path,
        }.get(self.kind, "")


def statement_ran(arguments: Mapping[str, Any], result: Mapping[str, Any]) -> str:
    """The statement an `insights.query` call that ran returned: the SQL headed by one
    comment line per document set. A call with no set ran the SQL it sent, which its
    result does not return."""
    statement, sql = result.get("statement"), arguments.get("sql")
    if isinstance(statement, str) and statement:
        return statement
    return sql if isinstance(sql, str) else ""


def plan_statement(arguments: Mapping[str, Any], result: Mapping[str, Any]) -> str:
    """The statement a `knowledge.query` call ran from its typed plan, as its receipt
    returns it (`receipt.sql`)."""
    receipt = result.get("receipt")
    sql = receipt.get("sql") if isinstance(receipt, Mapping) else None
    return sql if isinstance(sql, str) else ""


def plan_params(result: Mapping[str, Any]) -> str:
    """The values a `knowledge.query` statement ran with, as its receipt returns them
    (`receipt.params`), in one canonical text. The statement writes every value, the
    datasets or facet fields it reads and each filter value among them, as a parameter,
    so two runs of one plan shape differ only here."""
    receipt = result.get("receipt")
    params = receipt.get("params") if isinstance(receipt, Mapping) else None
    return json.dumps(params, sort_keys=True, default=str)


# The statement each query op's call ran, from its arguments and result: what a fenced
# `sql` citation of the call holds. Only `insights.query` is sent SQL of its own.
QUERY_STATEMENTS: Final[Mapping[str, Callable[[Mapping[str, Any], Mapping[str, Any]], str]]] = {
    "insights.query": statement_ran,
    "knowledge.query": plan_statement,
}


def query_statement(op: str, arguments: Mapping[str, Any], result: Mapping[str, Any]) -> str:
    """The statement a call of query op `op` ran (`QUERY_STATEMENTS`); '' for another op."""
    ran = QUERY_STATEMENTS.get(op)
    return ran(arguments, result) if ran else ""


def section_path(section: str) -> tuple[str, ...]:
    """A section breadcrumb (`A > B`) as its headings."""
    return tuple(part.strip() for part in section.split(">") if part.strip())


def strip(answer: str) -> str:
    """`answer` without its bracketed citations, the forms `parse` reads; a fenced `sql`
    block stays."""
    for pattern in _BRACKETED:
        answer = pattern.sub("", answer)
    return answer


def parse(answer: str) -> list[Citation]:
    """Every distinct citation in `answer`, in the order it first appears."""
    found: list[tuple[int, Citation]] = []
    for m in _MEMORY.finditer(answer):
        found.append((m.start(), Citation("memory", m.group(0), key=m["key"])))
    for m in _DOC.finditer(answer):
        section = section_path(m["section"] or "")
        found.append(
            (
                m.start(),
                Citation(
                    "doc",
                    m.group(0),
                    source_uri=m["uri"].strip(),
                    section=section,
                    revision=m["revision"] or "",
                ),
            )
        )
    for m in _HELP.finditer(answer):
        section = section_path(m["section"] or "")
        found.append((m.start(), Citation("help", m.group(0), path=m["path"], section=section)))
    for m in _CODE.finditer(answer):
        found.append((m.start(), Citation("code", m.group(0), path=m["path"])))
    for m in _LIVE.finditer(answer):
        found.append((m.start(), Citation("live", m.group(0), digest=m["digest"])))
    for m in _SQL.finditer(answer):
        found.append((m.start(), Citation("sql", m.group(0), sql=m["sql"])))
    seen: set[str] = set()
    out: list[Citation] = []
    for _, c in sorted(found, key=lambda pair: pair[0]):
        if c.text not in seen:
            seen.add(c.text)
            out.append(c)
    return out
