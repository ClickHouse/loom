"""A definition's prints read from its lines where its language has no tree-sitter grammar
here (`symbol_prints`): a comment or a reindent leaves every print but the text's own; a
child's body edit leaves the container's own print; a field, a member or a child's head
changed moves it, and a child renamed or given another head moves the members print too.

A defect these fail on: a comment marker inside a string read as a comment, a rename read
as a change of any print but the text's own, a space beside punctuation read as a change
where the language's lexer ignores it, one between `=<>*/` and a sign included (or dropped
inside a string, between two words, between any other two operator characters, or in a
language where it separates arguments or operators), a whitespace run that costs more than
linear time to print, a string read past its line, a head read from an attribute or from a
name or a bracket quoted in one, cut inside a wrapped parameter list or run into an
expression body, a SQL function's head cut before its parameters, a child's body counted
in its container's own print, a child of a child counted as the container's, or a comment
that shifts the lines after it."""

from __future__ import annotations

import re
import time

import pytest

from server.code.app.memory_links import file_at
from server.code.domain.anchor import language
from server.code.domain.anchor_state import fingerprint
from server.code.domain.extract.lang_detect import LANG_BY_EXTENSION
from server.code.domain.symbol_prints import (
    _FREE_SPACING,
    COMMENT_SYNTAX,
    PRINTS_VERSION,
    Prints,
    _printed,
    _strings,
    clean,
    clean_lines,
    symbol_prints,
)

_SQL = "CREATE TABLE orders (\n  id INT, -- the key\n  total DECIMAL(10,2)\n);\n"
_PROTO = (
    'syntax = "proto3";\n\nmessage Order {\n  // the key\n  int64 id = 1;\n'
    "  string note = 2;\n  message Line {\n    int32 qty = 1;\n  }\n}\n"
)
_PRISMA = (
    "model User {\n  id    Int    @id // the key\n  email String @unique\n"
    '  site  String @default("http://example.com")\n}\n'
)
_GRAPHQL = (
    'type Order {\n  # the key\n  id: ID!\n  total: Float @deprecated(reason: "use # cents")\n}\n'
    "\ntype Query {\n  order(id: ID!): Order\n}\n"
)
_THRIFT = (
    "struct Order {\n  1: i64 id, # the key\n  2: string note // free text\n}\n\n"
    "service Orders {\n  Order get(1: i64 id)\n}\n"
)
_CSHARP = (
    "public class Account {\n    // the id\n    public int Id { get; set; }\n"
    '    public string Site { get; set; } = "http://example.com";\n'
    "    public void Close(string reason) {\n        closed = true;\n    }\n}\n"
)
# a method under an attribute over two lines, a wrapped parameter list, an expression body
_CONTROLLER = (
    'public class Orders {\n    [HttpGet(\n        "{id}")]\n    public Order Get(int id) {\n'
    "        return Find(id);\n    }\n    public Order Create(\n        OrderDto dto,\n"
    "        CancellationToken ct)\n    {\n        return null;\n    }\n"
    "    public int Total() => a + b;\n}\n"
)
_KOTLIN = (
    "class Account(val id: Long) {\n    // closes it\n    fun close(reason: String) {\n"
    "        closed = true\n    }\n\n    @Throws(IOException::class)\n    fun total() = a + b\n}\n"
)
_RUBY = (
    "class Account\n  # closes it\n  def close(reason)\n    @closed = true\n  end\n\n"
    "=begin\nkept for audits\n=end\nend\n"
)
_MARKDOWN = "# Billing\n\nHow we bill.\n\n## Orders\n\nAn order is <!-- a note --> a request.\n"
# `=` before the parameter list binds the function, after it would start a body
_LUA = "local M = {}\nM.total = function(a, b)\n  return a + b\nend\nreturn M\n"
_DBT = (
    "{{ config(materialized='table') }}\n{# the daily rollup #}\nselect id, total\n"
    "from {{ ref('raw_orders') }}\n"
)
# an annotation that quotes the name of the function under it, a default that quotes a bracket
_ROUTE = (
    'class Orders {\n    @GetMapping("/orders")\n'
    '    fun orders(status: String = "(open"): List<Order> {\n'
    "        return find(status)\n    }\n}\n"
)
# a SQL function with one parameter a line, and a ClickHouse one, whose parameters follow `AS`
_SQL_FUNCTION = (
    "CREATE OR REPLACE FUNCTION add_tax(\n  amount NUMERIC,\n  rate NUMERIC\n)"
    " RETURNS NUMERIC AS $$\n  SELECT amount * (1 + rate);\n$$ LANGUAGE sql;\n"
)
_CH_FUNCTION = "CREATE FUNCTION linear_equation AS (x, k, b) -> k * x + b;\n"
# a constructor is named as its class
_CONSTRUCTOR = (
    "public class Account {\n    public Account(int id) {\n        Id = id;\n    }\n"
    "    public int Id { get; }\n}\n"
)
_SCALA = "class Spec {\n  def near(x: Double, tol: Double) = x + -tol\n}\n"
# a string over two lines, an apostrophe in a heredoc that closes no string, and two
# operators side by side
_VIEW = "CREATE VIEW notes AS\nSELECT 'a ,\nb , c' AS t\nFROM x;\n"
_HEREDOC = (
    "<?php\nclass Notice\n{\n    const BODY = <<<EOT\nSorry, it's late, again\n"
    "It's late, isn't it , sorry\nEOT;\n"
    "    public $limit = array( 1, 2 );\n    const PAIR = 1 . 2 . -3;\n\n"
    "    public function f( $a ) {\n        return $a;\n"
    "    }\n}\n"
)
_COUNTER = (
    "public class Counter {\n    bool on = !off;\n    public int Next() => i++ + j;\n"
    "    public int Prev() => i - -1;\n}\n"
)
# an operator before a sign, which no lexer here joins into one operator
_LIMITS = 'syntax = "proto2";\n\nmessage Limits {\n  optional int32 floor = 1 [default = -1];\n}\n'
# `>` before a sign, which no lexer here joins with it, and `%`, which PostgreSQL does;
# then spaces the prints drop though they change the code: after `!=` and `#` before a
# sign and inside `<->`, which PostgreSQL joins, and beside a quote (`n 'name'` is a column
# and its alias, `n'name'` a literal)
_OPEN = (
    "CREATE VIEW open_orders AS\nSELECT id, n 'name', 'a' 'b' AS ab\n"
    "FROM orders WHERE total > -1 AND id % -2 = 0\n"
    "  AND code != -1 AND flags # -1 = 0\n  ORDER BY pos <-> origin;\n"
)
# HCL's `<<-` heredoc opener
_TERRAFORM = 'resource "aws_instance" "web" {\n  user_data = <<-EOT\n    echo hi\n  EOT\n}\n'
# a base list on the line after its class's name
_WRAPPED = "public class Ledger\n    : Entity {\n    public int Id { get; set; }\n}\n"
# a return type on the line after the parameter list
_RETURNS = "class Meter {\n    func total(a: Int)\n        -> Int {\n        return a\n    }\n}\n"
# a return type on a line of its own before the name
_PENDING = (
    "public class Orders {\n    public static IReadOnlyList<Order>\n        Pending(int limit) {\n"
    "        return null;\n    }\n}\n"
)
# a body on its head's line that no `{`, `=>` or `=` after a parameter list opens
_STACK = "class Stack {\n  def isEmpty: Boolean = size == 0\n}\n"
_READER = "class Account\n  def name; @name; end\nend\n"
# a URL on a later line of a multi-line string
_RAW = 'class Client {\n    val base = """\n        https://api.example.com/v1\n    """\n}\n'

# path -> (the definition's qualified name, its file)
_FILES = {
    "db/schema.sql": ("db.schema::orders", _SQL),
    "a.proto": ("a::Order", _PROTO),
    "s.prisma": ("s::User", _PRISMA),
    "s.graphql": ("s::Order", _GRAPHQL),
    "q.graphql": ("q::Query", _GRAPHQL),
    "s.thrift": ("s.thrift::Orders", _THRIFT),
    "t.thrift": ("t.thrift::Order", _THRIFT),
    "A.cs": ("root.A::Account", _CSHARP),
    "O.cs": ("root.O::Orders", _CONTROLLER),
    "G.cs": ("root.G::Orders::Get", _CONTROLLER),
    "A.kt": ("root.A::Account", _KOTLIN),
    "a.rb": ("root.a::Account", _RUBY),
    "a.md": ("a::Billing", _MARKDOWN),
    "a.lua": ("a::M.total", _LUA),
    "models/orders.sql": ("models.orders::orders", _DBT),
    "R.kt": ("root.R::Orders", _ROUTE),
    "RO.kt": ("root.RO::Orders::orders", _ROUTE),
    "db/tax.sql": ("db.tax::add_tax", _SQL_FUNCTION),
    "db/ch.sql": ("db.ch::linear_equation", _CH_FUNCTION),
    "C.cs": ("root.C::Account", _CONSTRUCTOR),
    "a.scala": ("root.a::Spec", _SCALA),
    "db/v.sql": ("db.v::notes", _VIEW),
    "n.php": ("root.n::Notice", _HEREDOC),
    "N.cs": ("root.N::Counter", _COUNTER),
    "l.proto": ("l::Limits", _LIMITS),
    "db/o.sql": ("db.o::open_orders", _OPEN),
    "w.tf": ("root::aws_instance.web", _TERRAFORM),
    "B.cs": ("root.B::Ledger", _WRAPPED),
    "f.swift": ("root.f::Meter::total", _RETURNS),
    "P.cs": ("root.P::Orders::Pending", _PENDING),
    "s.scala": ("root.s::Stack.isEmpty", _STACK),
    "r.rb": ("root.r::Account#name", _READER),
    "K.kt": ("root.K::Client", _RAW),
}
_TEXT = {"body"}  # a comment or a reindent: the text as written only
_BODY = {"body", "doc_blind"}  # a child's body
_OWN = {"body", "doc_blind", "own"}  # a field, or a line of the container's own
_CHILD = {"body", "doc_blind", "own", "members_sig"}  # a child renamed or its head changed


@pytest.fixture(autouse=True)
def _sql_symbols(monkeypatch: pytest.MonkeyPatch) -> None:
    """A SQL file's tables and their columns are definitions only with these on."""
    from server.settings import settings

    monkeypatch.setattr(settings, "code_sql_statement_records", True)
    monkeypatch.setattr(settings, "code_sql_column_lineage", True)


def _prints(path: str, src: str, name: str = "") -> Prints:
    fa = file_at(path, src.encode())
    (d,) = [d for d in fa.defs if d.qualified_name == (name or _FILES[path][0])]
    return symbol_prints(d, fa.defs, fa.lines, language(path))


def _moved(path: str, old: str, new: str, *, renamed: str = "") -> set[str]:
    src = _FILES[path][1]
    assert old in src
    was, now = _prints(path, src), _prints(path, src.replace(old, new), renamed)
    return {f for f in Prints._fields if getattr(was, f) != getattr(now, f)}


# (path, text replaced, its replacement, the prints the edit moves)
_EDITS = [
    # a comment edited, added or removed, and a reindent
    ("db/schema.sql", "-- the key", "-- the order's key", _TEXT),
    ("db/schema.sql", "  id INT,", "      id    INT,", _TEXT),
    ("a.proto", "  // the key\n", "", _TEXT),
    ("a.proto", "int64 id = 1;", "int64 id = 1; /* stable */", _TEXT),
    ("s.prisma", "@id // the key", "@id // the primary key", _TEXT),
    ("s.prisma", "  email String @unique", "  email    String    @unique", _TEXT),
    ("s.graphql", "  # the key\n", "", _TEXT),
    ("t.thrift", "# the key", "# the order's key", _TEXT),
    ("t.thrift", "// free text", "// any text", _TEXT),
    ("A.cs", "    // the id\n", "    /* the id,\n       stable */\n", _TEXT),
    ("A.kt", "    // closes it\n", "", _TEXT),
    ("a.rb", "  # closes it\n", "  # closes it for good\n", _TEXT),
    ("a.rb", "kept for audits", "kept for audits and exports", _TEXT),
    ("a.md", "How we bill.", "How   we\nbill.", _TEXT),
    ("models/orders.sql", "the daily rollup", "the rollup by day", _TEXT),
    ("O.cs", "        OrderDto dto,", "            OrderDto dto,", _TEXT),
    # a space beside punctuation, where the lexer splits tokens there
    ("s.graphql", "  id: ID!\n", "  id : ID!\n", _TEXT),
    ("q.graphql", "order(id: ID!): Order", "order( id : ID! ) : Order", _TEXT),
    ("a.proto", "int64 id = 1;", "int64 id=1 ;", _TEXT),
    ("db/schema.sql", "DECIMAL(10,2)", "DECIMAL( 10, 2 )", _TEXT),
    ("s.prisma", '@default("http://example.com")', '@default( "http://example.com" )', _TEXT),
    ("A.cs", "public int Id { get; set; }", "public int Id {get;set;}", _TEXT),
    ("A.kt", "fun close(reason: String)", "fun close(reason : String)", _TEXT),
    # a head ends at a line break outside parentheses, so a wrapped base list joined onto
    # the name's line moves the head print, but not the doc-blind one, which the
    # quiet-change rule reads first
    ("B.cs", "Ledger\n    : Entity", "Ledger : Entity", _TEXT | {"sig"}),
    # known limits: a return type on a later line is not in the head, nor are the name
    # and the parameters after a return type on a line of its own
    ("f.swift", "-> Int", "-> String", _OWN),
    ("P.cs", "int limit", "long limit", _OWN),
    # a string ends at its line: the next line of one loses its spaces, and so do the
    # lines after a quote that closes no string
    ("db/v.sql", "b , c", "b, c", _TEXT),
    ("n.php", "array( 1, 2 )", "array(1, 2)", _TEXT),
    ("n.php", "f( $a )", "f($a)", _TEXT),
    ("n.php", "Sorry, it's", "Sorry , it's", _TEXT),  # a heredoc's line before its quote
    ("n.php", "it , sorry", "it, sorry", _TEXT),  # and after a quoted pair on it
    ("N.cs", "i++ + j", "i++ +j", _TEXT),
    ("l.proto", "[default = -1]", "[default=-1]", _TEXT),
    ("db/o.sql", "total > -1", "total>-1", _TEXT),
    ("db/o.sql", "id % -2", "id %-2", _OWN),  # `%-` is one operator
    # known limits: a space that changes what the language reads, printed as layout
    ("db/o.sql", "code != -1", "code !=-1", _TEXT),  # PostgreSQL reads `!=-` as one operator
    ("db/o.sql", "flags # -1", "flags #-1", _TEXT),  # and `#-`: `#` is no operator character
    ("db/o.sql", "pos <-> origin", "pos < -> origin", _TEXT),  # and `<->`, `<` before a sign
    ("db/o.sql", "n 'name'", "n'name'", _TEXT),  # a column and its alias, then a literal
    ("db/o.sql", "'a' 'b'", "'a''b'", _TEXT),  # two literals, then one
    ("w.tf", "<<-EOT", "<< -EOT", _TEXT),  # `<< -EOT` opens no heredoc
    ("n.php", "1 . 2", "1.2", _TEXT),  # a concatenation, then a number
    ("s.graphql", "use # cents", "use  # cents", _TEXT),  # a string's whitespace run folds
    ("s.graphql", "use # cents", "use\t# cents", _TEXT),  # to one space, a tab's too
    # a comment marker inside a string is text
    ("s.prisma", "http://example.com", "http://example.org", _OWN),
    ("s.graphql", "use # cents", "use # pennies", _OWN),
    ("A.cs", "http://example.com", "http://example.org", _OWN),
    # a space inside a string is text, and so is one where it separates two words, a call's
    # arguments or two operator characters, or is prose
    ("s.graphql", "use # cents", "use #cents", _OWN),
    ("db/o.sql", "AND id", "ANDid", _OWN),  # two words: `NOT NULL` is not `NOTNULL`
    ("n.php", "late, isn't", "late , isn't", _OWN),  # a quote opens one to the next quote
    ("n.php", "late, again", "late , again", _OWN),  # or to the line's end when none follows
    ("a.rb", "@closed = true", "@closed=true", _BODY),
    ("a.scala", "x + -tol", "x +- tol", _BODY),  # one operator, not `+` and a negation
    ("a.md", "How we bill.", "How we bill .", _OWN),
    ("db/v.sql", "'a ,", "'a,", _OWN),  # the line a string opens on
    ("db/v.sql", "c' AS t", "c'AS t", _OWN),  # and the code after its closing quote
    ("db/v.sql", "AS t\n", "AS t -- label\n", _OWN),  # a comment there too
    # and a comment marker on a later line of a multi-line string blanks the rest of it
    ("K.kt", "/v1", "/v2", _TEXT),
    ("n.php", "array( 1, 2 )", "array( 1, 3 )", _OWN),
    ("N.cs", "i++ + j", "i + ++j", _BODY),  # two operators, not `i+++j` either way
    ("N.cs", "i - -1", "i --1", _BODY),  # `-` joins a sign after it: `--` is one operator
    ("N.cs", "on = !off", "on =!off", _OWN),  # kept, though `=!` joins no operator
    ("n.php", ". -3", ".-3", _OWN),  # kept, though `.` joins no sign: an extra flag
    # a child's body edited: the container's own print keeps
    ("a.proto", "int32 qty = 1;", "int64 qty = 1;", _BODY),
    ("A.cs", "closed = true;", "closed = reason != null;", _BODY),
    ("A.kt", "closed = true", "closed = reason.isNotEmpty()", _BODY),
    ("a.rb", "@closed = true", "@closed = reason", _BODY),
    ("a.md", "An order is", "An order was", _BODY),
    # an expression body on its head's line
    ("O.cs", "=> a + b;", "=> a + b + c;", _BODY),
    ("A.kt", "= a + b", "= a + b + c", _BODY),
    # but one no `{`, `=>` or `=` after a parameter list opens is in the head
    ("s.scala", "size == 0", "size == 1", _OWN | {"sig"}),
    ("r.rb", "@name;", "@full_name;", _OWN | {"sig"}),
    # a field or a line of the container's own added, removed or retyped
    ("a.proto", "int64 id = 1;", "string id = 1;", _OWN),
    ("a.proto", "  string note = 2;\n", "", _OWN),
    ("s.prisma", "email String", "email Int", _OWN),
    ("s.prisma", "  email String @unique\n", "  email String @unique\n  age Int\n", _OWN),
    ("s.graphql", "total: Float", "total: Int", _OWN),
    ("t.thrift", "2: string note", "2: binary note", _OWN),
    ("A.cs", "public int Id", "public long Id", _OWN),
    ("a.md", "How we bill.", "How we bill and refund.", _OWN),
    # the head changed
    ("A.kt", "val id: Long", "val id: String", _OWN | {"sig"}),
    ("A.cs", "class Account {", "class Account : Entity {", _OWN | {"sig"}),
    # a method's head runs past its attributes and through its wrapped parameters
    ("G.cs", "Get(int id)", "Get(int id, bool fresh)", _OWN | {"sig"}),
    ("G.cs", "HttpGet(", "HttpPost(", _OWN | {"sig"}),
    ("G.cs", "return Find(id);", "return Find(id, true);", _OWN),
    ("a.lua", "function(a, b)", "function(a, b, c)", _OWN | {"sig"}),
    ("a.lua", "return a + b", "return a - b", _OWN),
    # a child added, renamed or given another head
    ("db/schema.sql", "DECIMAL(10,2)", "DECIMAL(12,2)", _CHILD),
    ("db/schema.sql", "  id INT,", "  id INT,\n  placed DATE,", _CHILD),
    ("a.proto", "message Line {", "message Item {", _CHILD),
    ("q.graphql", "order(id: ID!)", "orders(id: ID!)", _CHILD),
    ("s.thrift", "get(1: i64 id)", "get(1: i64 id, 2: bool fresh)", _CHILD),
    ("A.cs", "void Close(string reason)", "void Shut(string reason)", _CHILD),
    ("A.kt", "close(reason: String)", "close(reason: String, at: Long)", _CHILD),
    ("A.kt", "fun total()", "fun total(tax: Int)", _CHILD),
    ("O.cs", "Get(int id)", "Get(int id, bool fresh)", _CHILD),
    ("O.cs", "CancellationToken ct)", "CancellationToken ct, int page)", _CHILD),
    ("a.rb", "def close(reason)", "def close(reason, at)", _CHILD),
    ("a.md", "## Orders", "## Purchase orders", _CHILD),
    # an annotation quoting the function's name is not the line naming it, and a bracket
    # quoted in a parameter's default opens nothing
    ("RO.kt", '"(open")', '"(open", page: Int)', _OWN | {"sig"}),
    ("RO.kt", "List<Order>", "Page<Order>", _OWN | {"sig"}),
    ("RO.kt", '"/orders"', '"/purchases"', _OWN | {"sig"}),
    ("R.kt", '"(open")', '"(open", page: Int)', _CHILD),
    ("R.kt", "return find(status)", "return find(status, 1)", _BODY),
    # a SQL function's head runs through its parameters and what it returns
    ("db/tax.sql", "  rate NUMERIC\n", "  rate NUMERIC,\n  region TEXT\n", _OWN | {"sig"}),
    ("db/tax.sql", "RETURNS NUMERIC", "RETURNS DECIMAL", _OWN | {"sig"}),
    ("db/tax.sql", "(1 + rate)", "(1 + rate / 100)", _OWN),
    ("db/tax.sql", "  amount NUMERIC,", "  amount NUMERIC, -- before tax", _TEXT),
    ("db/ch.sql", "(x, k, b)", "(x, k, b, c)", _OWN | {"sig"}),
    ("db/ch.sql", "k * x + b", "k * x - b", _OWN),
]


@pytest.mark.parametrize(("path", "old", "new", "moved"), _EDITS)
def test_each_print_moves_only_with_what_it_prints(
    path: str, old: str, new: str, moved: set[str]
) -> None:
    assert _moved(path, old, new) == moved


@pytest.mark.parametrize(
    ("path", "old", "new", "renamed"),
    [
        ("db/schema.sql", "TABLE orders", "TABLE purchases", "db.schema::purchases"),
        ("a.proto", "message Order", "message Purchase", "a::Purchase"),
        ("s.prisma", "model User", "model Member", "s::Member"),
        ("s.graphql", "type Order", "type Purchase", "s::Purchase"),
        ("A.cs", "class Account", "class Ledger", "root.A::Ledger"),
        ("C.cs", "Account", "Ledger", "root.C::Ledger"),  # its constructor with it
        ("a.rb", "class Account", "class Ledger", "root.a::Ledger"),
        ("a.md", "# Billing", "# Invoicing", "a::Invoicing"),
    ],
)
def test_a_rename_moves_only_the_text_as_written(
    path: str, old: str, new: str, renamed: str
) -> None:
    """A definition the follow finds under another name reads renamed: its name is in no
    print but its text's own, so nothing the quiet-change rule compares moves."""
    assert _moved(path, old, new, renamed=renamed) == _TEXT


def _backtracking_layout(language: str) -> re.Pattern[str]:
    """The layout pass as one pattern whose whitespace runs are free to start anywhere:
    the slow form its output is held to. A space between two operator characters is kept
    where the first can take a sign after it, or the second is no sign."""
    operator, takes_sign, no_sign = r"[-+*/%=<>!&|^~?.]", r"[-+%!&|^~?.]", r"[*/%=<>!&|^~?.]"
    joined = f"(?<={takes_sign})\\s+(?={operator})|(?<={operator})\\s+(?={no_sign})"
    return re.compile(
        f"(?P<kept>{_strings(COMMENT_SYNTAX[language])}|{joined})"
        r"|(?<![\w\s])\s+|\s+(?![\w\s])"
    )


@pytest.mark.parametrize("path", sorted(p for p in _FILES if language(p) in _FREE_SPACING))
def test_the_layout_pass_prints_what_its_backtracking_form_prints(path: str) -> None:
    """Each file above and each of its edits prints as the backtracking form prints it.
    The two differ only in a run after a string that its line ended, which already ends
    in whitespace, so the fold makes them one."""
    lang, src = language(path), _FILES[path][1]
    reference = _backtracking_layout(lang)
    for text in [src, *(src.replace(old, new) for p, old, new, _ in _EDITS if p == path)]:
        expected = " ".join(reference.sub(lambda m: m.group("kept") or "", text).split())
        assert _printed(text, None, lang) == expected


def test_a_long_whitespace_run_prints_in_linear_time() -> None:
    """A run between two words is matched by no alternative of the layout pass; an
    alternative free to start inside it would read the rest of the run again from each
    of its characters, quadratic in its length. 10,000 spaces print in milliseconds and
    take seconds through a quadratic pass: long enough to fail the bound, short enough
    that a failing run does not hold a test worker for minutes."""
    src = "CREATE TABLE orders (\n  id" + " " * 10_000 + "INT,\n  total INT\n);\n"
    fa = file_at("db/w.sql", src.encode())
    (table,) = [d for d in fa.defs if d.kind == "table"]
    started = time.monotonic()
    symbol_prints(table, fa.defs, fa.lines, "sql")
    assert time.monotonic() - started < 0.5


def test_a_lane_without_a_comment_syntax_moves_its_text_on_a_comment_edit() -> None:
    """Markdown has no comment syntax here: an HTML comment in a section is its text."""
    was = _prints("a.md", _MARKDOWN, "a::Billing::Orders")
    now = _prints("a.md", _MARKDOWN.replace("a note", "the note"), "a::Billing::Orders")
    assert (was.sig, was.members_sig) == (now.sig, now.members_sig)
    assert was.doc_blind != now.doc_blind


def test_a_comment_over_several_lines_keeps_each_child_at_its_line() -> None:
    """A blanked comment keeps the line breaks it held, so the container's own text still
    writes the child where it is."""
    src = _FILES["A.cs"][1]
    commented = src.replace(
        "    public void", "    /* one\n       two\n       three */\n    public void"
    )
    was, now = _prints("A.cs", src), _prints("A.cs", commented)
    assert (was.own, was.members_sig) == (now.own, now.members_sig)


def test_a_child_of_a_child_is_not_the_containers() -> None:
    """A nested type's own fields and children belong to it: renaming a child of the
    nested message leaves the outer message's members print."""
    src = _PROTO.replace("    int32 qty = 1;\n", "    message Unit {\n      int32 n = 1;\n    }\n")
    was = _prints("a.proto", src)
    now = _prints("a.proto", src.replace("message Unit", "message Measure"))
    assert was.members_sig == now.members_sig
    assert was.doc_blind != now.doc_blind


def test_a_table_and_its_statement_are_not_each_others_children() -> None:
    """The index writes a SQL table and its statement over the same lines: neither is the
    other's child, and a one-line table has no children."""
    one_line = "CREATE TABLE orders (id INT);\n"
    fa = file_at("db/one.sql", one_line.encode())
    (table,) = [d for d in fa.defs if d.kind == "table"]
    assert symbol_prints(table, fa.defs, fa.lines, "sql").members_sig == ""


@pytest.mark.parametrize(
    ("text", "lang", "cleaned"),
    [
        ("x = 'a -- b' -- c", "sql", "x = 'a -- b'"),
        ('x = "a // b" // c', "csharp", 'x = "a // b"'),
        ("x = 'a # b' # c", "ruby", "x = 'a # b'"),
        # a stray quote ends at its line, and hides no comment after it
        ("it's\n-- c\nx", "sql", "it's x"),
        ("a /* b\n c", "sql", "a"),  # an unclosed block runs to the end
        ("a=begin_at\n=begin\nnote\n=end\nb", "ruby", "a=begin_at b"),
        ("select a {# note #} from t -- c", "sql", "select a from t"),
        ("#[ORM\\Column(type: 'string')] # mapped", "php", "#[ORM\\Column(type: 'string')]"),
        ("echo $# ${#items} # count", "shell", "echo $# ${#items}"),
        ("x --[[ a\n b ]] y -- c", "lua", "x y"),
        ("x' = x + 1 \\* step (* no block\n(* a\n b *) y", "tla", "x' = x + 1 y"),
        ("a {{/* note */}} b {{- /* note */ -}}", "gotemplate", "a }} b -}}"),
        ("<p>a</p> <!-- note --> // c\n/* d */ e", "vue", "<p>a</p> e"),
        ("key: 1 # note", "config", "key: 1"),
        ("a  <!-- b -->\n\tc", "doc", "a <!-- b --> c"),  # no comment syntax: whitespace
    ],
)
def test_clean_drops_comments_and_keeps_strings(text: str, lang: str, cleaned: str) -> None:
    assert clean(text, lang) == cleaned


def test_clean_lines_blanks_each_line_a_block_comment_spans() -> None:
    text = "a = 1; /* b\n c = 2;\n */ d = 3; // e\n'/* f'"
    assert clean_lines(text, "csharp") == ["a = 1;", "", "d = 3;", "'/* f'"]


def test_has_grammar_is_true_for_exactly_the_tree_sitter_languages() -> None:
    from server.code.domain.declaration import _GRAMMARS, has_grammar

    paths = [f"m{ext}" for ext in LANG_BY_EXTENSION] + ["m.py", "m.cpp", "m.h", "m.sql", "m.md"]
    assert (
        {language(p) for p in paths if has_grammar(p)}
        == set(_GRAMMARS)
        == {
            "python",
            "cpp",
            "typescript",
            "javascript",
            "go",
            "java",
            "rust",
        }
    )
    assert not has_grammar("notes.txt")


# Every print of each file above and of each of its edits, under `PRINTS_VERSION`
_PINNED = {
    "A.cs": "184f5f6654fb2547",
    "A.kt": "bd89376ab78d2a9c",
    "B.cs": "418e62d0ef7aac19",
    "C.cs": "f9b6b5786d4af7e8",
    "G.cs": "637033a82f5c97ad",
    "K.kt": "51a77d2390ba7d29",
    "N.cs": "05689f01edfea6d3",
    "O.cs": "a66f4a147d7e5536",
    "P.cs": "d8bfa359bd6a45c5",
    "R.kt": "c684b7a40bf9c91c",
    "RO.kt": "a3cd9fbad30596bd",
    "a.lua": "bcd8608fbfac9ba7",
    "a.md": "75fcb6266e34effb",
    "a.proto": "dc2eddea6a31007b",
    "a.rb": "c72158cce2216885",
    "a.scala": "cc7f9d1eb1d64b14",
    "f.swift": "bf597e855c6bf66d",
    "l.proto": "bde0ad7af7ec9729",
    "db/ch.sql": "1b285e100c726f7d",
    "db/o.sql": "dbb3a74bb0dfa69e",
    "db/schema.sql": "af26d32b4e09f4ea",
    "db/tax.sql": "6d03b8f7bf8c27c2",
    "db/v.sql": "e078d904f7b21ee2",
    "models/orders.sql": "a22f5107f0ae6c07",
    "n.php": "992a55e8a0afb204",
    "q.graphql": "341eca7d72c55525",
    "r.rb": "125fd1061fe50d24",
    "s.graphql": "78ed063720a80e9d",
    "s.prisma": "479aa83cd6e906c1",
    "s.scala": "d158b78920dd8ad6",
    "s.thrift": "128151126eaa6c77",
    "t.thrift": "aa0c0fd068bfce96",
    "w.tf": "a67d86834d05407a",
}


@pytest.mark.parametrize("path", sorted(_FILES))
def test_the_prints_change_only_with_prints_version(path: str) -> None:
    """Prints stored under one `PRINTS_VERSION` are compared with prints taken under
    the same rules: a print that moves here ships with a `PRINTS_VERSION` bump, so what
    was stored is printed again."""
    src = _FILES[path][1]
    texts = [src, *(src.replace(old, new) for p, old, new, _ in _EDITS if p == path)]
    pinned = fingerprint([v for text in texts for v in _prints(path, text)])[:16]
    assert (PRINTS_VERSION, pinned) == (3, _PINNED.get(path)), (
        "symbol prints changed: bump PRINTS_VERSION in server/code/domain/symbol_prints.py"
        " and re-pin"
    )
