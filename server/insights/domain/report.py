"""Parse the reporting language accepted in insights.query's sql field.

A report names one catalog source or a request's document sets. There is no
node for SQL text. Aliases label the response and resolve to projection indexes.
A field over a document set can sort its members into categories: each takes the
label of the first of several sets that holds it, else a last label.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

from server.core.errors import ValidationError
from server.insights.domain import analysis, doc_sets

_TABLES = {t.name: t for t in analysis.TABLES}
_WORD = re.compile(r"[a-zA-Z_][a-zA-Z_0-9]*")
_NUMBER = re.compile(r"-?[0-9]{1,18}(?:\.[0-9]{1,12})?")
_TOKEN = re.compile(
    rf"\s+|{_WORD.pattern}|{_NUMBER.pattern}|'(?:[^'\\]|'')*'|<=|>=|!=|<>|[(),;.*=<>]"
)
_FUNCTIONS = (
    "count",
    "countDistinct",
    "uniqExact",
    "sum",
    "avg",
    "min",
    "max",
    "toDate",
    "toStartOfHour",
    "toStartOfDay",
    "toStartOfWeek",
    "toStartOfMonth",
    "toYYYYMM",
    "length",
    "toString",
    "isNull",
    "groupArray",
    "arraySort",
)
_OPERATORS = ("=", "!=", "<>", "<", ">", "<=", ">=", "LIKE")
# The functions whose value only grows with the rows they read: a count of them, or of
# their distinct values. A sum is not one: it grows only while every value it adds is not
# negative, which the report does not check.
_COUNTS = frozenset({"count", "countDistinct", "uniqExact"})
# not a setting: the parser's bound on the tokens of one request's report text
_MAX_TOKENS = 1024
# not a setting: the parser's bound on the fields one report selects
_MAX_COLUMNS = 96

type Value = int | float | str


@dataclass(frozen=True)
class Field:
    column: str
    functions: tuple[str, ...] = ()
    alias: str = ""
    # A categorisation: (set, label) in order, the first set that holds a member's
    # `source_uri` naming its label, and `other` the label of a member no set holds.
    cases: tuple[tuple[str, str], ...] = ()
    other: str = ""

    def label(self) -> str:
        name = self.column
        for function in reversed(self.functions):
            name = f"{function}({name})"
        return self.alias or name


@dataclass(frozen=True)
class Filter:
    column: str
    op: str
    values: tuple[Value, ...] = ()


@dataclass(frozen=True)
class Report:
    table: analysis.Table | None = None
    # Every set the report reads, its source first.
    sets: tuple[str, ...] = ()
    fields: tuple[Field, ...] = ()
    distinct: bool = False
    by_tag: bool = False
    filters: tuple[Filter, ...] = ()
    groups: tuple[int, ...] = ()
    order: tuple[tuple[int, bool], ...] = ()
    limit: int | None = None
    compare: bool = False

    @property
    def reads_documents(self) -> bool:
        return bool(self.sets) or (self.table is not None and self.table.name == "documents")

    @property
    def tested(self) -> frozenset[str]:
        """The sets a categorisation tests, other than the one after FROM. A document
        such a set lost is counted under a later label, so once it is cut a count can be
        too high as well as too low. The language has no other test of a set: no filter
        or negation reads one, and a comparison counts each set on its own."""
        tested = {name for field in self.fields for name, _ in field.cases}
        return frozenset(tested - set(self.sets[:1]))

    @property
    def counted(self) -> tuple[bool, ...]:
        """For each field, whether it counts rows or distinct values: a comparison's
        counts, or a field whose outermost function is a count. Only such a value can
        only grow with the documents a cut set left out; a sum, an average, a minimum, a
        maximum or any other value over a cut set covers only the documents it kept."""
        return tuple(
            self.compare or (bool(f.functions) and f.functions[0] in _COUNTS) for f in self.fields
        )


def _invalid() -> ValidationError:
    return ValidationError(
        "insights.query accepts a report SELECT over one insights.catalog table or "
        "docs_<name>. Use catalog columns, counts or aggregates, WHERE comparisons "
        "joined by AND, GROUP BY and ORDER BY selected fields, and an optional LIMIT."
    )


def parse(text: str) -> Report:
    tokens: list[str] = []
    pos = 0
    while pos < len(text):
        match = _TOKEN.match(text, pos)
        if not match or len(tokens) >= _MAX_TOKENS:
            raise _invalid()
        pos = match.end()
        if not match[0].isspace():
            tokens.append(match[0])
    parser = _Parser(tokens)
    result = parser.report()
    parser.take(";")
    if parser.peek() or len(result.fields) > _MAX_COLUMNS:
        raise _invalid()
    return result


class _Parser:
    def __init__(self, tokens: list[str]) -> None:
        self.tokens = tokens
        self.index = 0

    def peek(self) -> str:
        return self.tokens[self.index] if self.index < len(self.tokens) else ""

    def take(self, token: str) -> bool:
        if self.peek().lower() != token.lower():
            return False
        self.index += 1
        return True

    def need(self, token: str) -> None:
        if not self.take(token):
            raise _invalid()

    def word(self) -> str:
        name = self.peek()
        if not _WORD.fullmatch(name):
            raise _invalid()
        self.index += 1
        return name

    def value(self) -> Value:
        token = self.peek()
        self.index += 1
        if token.startswith("'"):
            return token[1:-1].replace("''", "'")
        if _NUMBER.fullmatch(token):
            return float(token) if "." in token else int(token)
        raise _invalid()

    def text(self) -> str:
        value = self.value()
        if not isinstance(value, str):
            raise _invalid()
        return value

    def alias(self) -> str:
        return self.word() if self.take("AS") else ""

    def categories(self) -> Field:
        """`multiIf(source_uri IN docs_a, 'a', ..., 'other') AS name`, the alias required:
        a member takes the label of the first set that holds it, else the last label."""
        self.need("(")
        cases = []
        while self.take("source_uri"):
            self.need("IN")
            name = self.set_name()
            self.need(",")
            cases.append((name, self.text()))
            self.need(",")
        other = self.text()
        self.need(")")
        alias = self.alias()
        if not cases or not alias:
            raise _invalid()
        return Field("source_uri", alias=alias, cases=tuple(cases), other=other)

    def field(self) -> Field:
        if self.take("multiIf"):
            return self.categories()
        functions: list[str] = []
        while True:
            name = self.word()
            if not self.take("("):
                break
            function = next((f for f in _FUNCTIONS if f.lower() == name.lower()), None)
            if function is None or len(functions) >= 3:
                raise _invalid()
            functions.append(function)
            if function == "count":
                if self.take("*") or self.peek() == ")":
                    name = ""
                    break
        for _ in functions:
            self.need(")")
        return Field(name, tuple(functions), self.alias())

    def set_name(self) -> str:
        name = self.word()
        if not name.startswith(doc_sets.TABLE_PREFIX):
            raise _invalid()
        suffix = name.removeprefix(doc_sets.TABLE_PREFIX)
        if not doc_sets.DOC_SET_NAME.fullmatch(suffix):
            raise _invalid()
        return suffix

    def comparisons(self) -> Report:
        sets = []
        fields = []
        while True:
            for token in ("(", "SELECT", "count", "(", ")", "FROM"):
                self.need(token)
            name = self.set_name()
            sets.append(name)
            self.need(")")
            fields.append(Field("", alias=self.alias() or f"(SELECT count() FROM docs_{name})"))
            if not self.take(","):
                return Report(sets=tuple(sets), fields=tuple(fields), compare=True)

    def report(self) -> Report:
        self.need("SELECT")
        if self.take("1"):
            return Report(fields=(Field("1", alias=self.alias()),))
        if self.peek() == "(":
            return self.comparisons()
        distinct = self.take("DISTINCT")
        fields = []
        if not self.take("*"):
            fields.append(self.field())
            while self.take(","):
                fields.append(self.field())
        self.need("FROM")
        sets: tuple[str, ...] = ()
        table = None
        if self.peek().startswith(doc_sets.TABLE_PREFIX):
            sets = (self.set_name(),)
            columns = [name for name, _ in doc_sets.DOC_SET_COLUMNS]
        else:
            if self.take("loom"):
                self.need(".")
            table = _TABLES.get(self.word())
            if table is None:
                raise _invalid()
            columns = [c.name for c in table.columns]
        if not fields:
            fields = [Field(c) for c in columns]
        by_tag = self.take("ARRAY")
        if by_tag:
            for token in ("JOIN", "tags", "AS", "tag"):
                self.need(token)
            if "tags" not in columns:
                raise _invalid()
            columns.append("tag")
        for field in fields:
            if (field.cases or "groupArray" in field.functions) and not sets:
                raise _invalid()
            if field.column and field.column not in columns:
                raise _invalid()
        sets = tuple(dict.fromkeys([*sets, *(name for f in fields for name, _ in f.cases)]))
        return self.clauses(Report(table, sets, tuple(fields), distinct, by_tag), columns)

    def predicate(self, columns: list[str]) -> Filter:
        column = self.word()
        if column not in columns:
            raise _invalid()
        if self.take("IS"):
            negated = self.take("NOT")
            self.need("NULL")
            return Filter(column, "IS NOT NULL" if negated else "IS NULL")
        if self.take("IN"):
            self.need("(")
            values = [self.value()]
            while self.take(","):
                values.append(self.value())
            self.need(")")
            return Filter(column, "IN", tuple(values))
        if column == "success" and self.peek() in {")", ""}:
            return Filter(column, "=", (1,))
        for op in _OPERATORS:
            if self.take(op):
                return Filter(column, op, (self.value(),))
        raise _invalid()

    def condition(self, columns: list[str]) -> Filter:
        wrapped = self.take("(")
        condition = self.predicate(columns)
        if wrapped:
            self.need(")")
        return condition

    def reference(self, fields: tuple[Field, ...]) -> int:
        name = self.word()
        matches = [i for i, field in enumerate(fields) if field.label() == name]
        if len(matches) != 1:
            raise _invalid()
        return matches[0]

    def clauses(self, report: Report, columns: list[str]) -> Report:
        filters = []
        if self.take("WHERE"):
            filters.append(self.condition(columns))
            while self.take("AND"):
                filters.append(self.condition(columns))
        groups = []
        if self.take("GROUP"):
            self.need("BY")
            groups.append(self.reference(report.fields))
            while self.take(","):
                groups.append(self.reference(report.fields))
        order = []
        if self.take("ORDER"):
            self.need("BY")
            while True:
                index = self.reference(report.fields)
                desc = self.take("DESC")
                if not desc:
                    self.take("ASC")
                order.append((index, desc))
                if not self.take(","):
                    break
        limit = None
        if self.take("LIMIT"):
            value = self.value()
            if not isinstance(value, int) or value < 0:
                raise _invalid()
            limit = value
        return replace(
            report, filters=tuple(filters), groups=tuple(groups), order=tuple(order), limit=limit
        )
