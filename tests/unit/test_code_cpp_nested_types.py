"""The C++ parser's rows for a type defined inside a declaration and for `#elif` branches."""

from __future__ import annotations

from server.code.domain.extract.treesitter import parse_cpp

HEADER = b"""namespace ui
{
class Pool
{
public:
    struct Options
    {
        int size = 0;
        void reset() { size = 0; }
    };
    class Inner
    {
        void go() {}
    };
    void add() {}
#if defined(A)
    void a() {}
#elif defined(B)
    void b() {}
#endif
};

struct Stats
{
    void clear() {}
} stats;

class Forward;
}
"""


def test_a_nested_type_and_an_elif_branch_get_rows() -> None:
    """A class or struct defined in a class body or a variable declaration is a row with
    its methods, and a method under `#elif` is one too: otherwise their lines read as the
    outer class's. A forward declaration stays no row."""
    rows = {
        (s.kind, s.qualified_name, s.start_line, s.end_line)
        for s in parse_cpp("pool.h", HEADER).symbols
    }
    assert rows == {
        ("class", "ui::Pool", 3, 21),
        ("struct", "ui::Pool::Options", 6, 10),
        ("function", "ui::Pool::Options::reset", 9, 9),
        ("class", "ui::Pool::Inner", 11, 14),
        ("function", "ui::Pool::Inner::go", 13, 13),
        ("function", "ui::Pool::add", 15, 15),
        ("function", "ui::Pool::a", 17, 17),
        ("function", "ui::Pool::b", 19, 19),
        ("struct", "ui::Stats", 23, 26),
        ("function", "ui::Stats::clear", 25, 25),
    }
