"""Spring, JAX-RS and Micronaut annotation routes in Java as `http_route` facets
(`java_routes`): the gates (a tree with an error gives no route; a framework counts only in
a file that names its package), the class rule and Spring's class skips, constants read
where Java's scope finds them, the facet on the mapping annotation inside the handler's
span, the facet ride that lets a re-read tombstone given-up routes, and the walk's cost."""

from __future__ import annotations

import posixpath
import re
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("tree_sitter_java")

from server.code.app.index.ingest_chunks import _chunks_for
from server.code.app.index.ingest_parse import _facets_ride_symbols, parse_for_ingest
from server.code.domain import contracts
from server.code.domain.extract import java_annotations
from server.code.domain.extract.java_routes import (
    _SPRING_PLAIN_CLASS_ANNOTATIONS,
    may_have_routes,
    route_facets,
)
from server.code.domain.extract.lane_tree import MAX_ROUTE_FACETS
from server.code.domain.extract.treesitter import ParsedFile
from tests.code_lanes.corpus import ROOT
from tests.unit.lane_walks import _WALK_N, RATIO, WALKS, walk_cost
from tests.unit.test_contract_facets_ingest import _ingest_one, _IngestStore, _live

WEB = "java/src/main/java/com/acme/web"
PATH = "src/main/java/com/acme/web/A.java"
SPRING = "package com.acme.web;\nimport org.springframework.web.bind.annotation.*;\n"
BROKEN = "class Z { void f() { int x = ; } }\n"


def _pf(src: str, path: str = PATH) -> ParsedFile:
    pf, err = parse_for_ingest(path, src.encode())
    assert pf is not None and not err and pf.lang == "java"
    return pf


def _fixture(name: str) -> str:
    with open(posixpath.join(ROOT, WEB, name), encoding="utf-8") as fh:
        return fh.read()


def _routes(src: str) -> list[tuple[str, int, float]]:
    return [(f.name, f.line, f.confidence) for f in route_facets(_pf(src))]


def _names(src: str) -> list[str]:
    return [f.name for f in route_facets(_pf(src))]


def _broken(src: str) -> ParsedFile:
    """A file whose tree has an error: the row cannot pass on a clean tree."""
    pf = _pf(src)
    assert pf.tree is not None and pf.tree.root_node.has_error
    return pf


def test_the_spring_fixture_reads_its_mappings_under_the_class_prefix() -> None:
    assert _routes(_fixture("UserController.java")) == [
        ("GET /api/users", 11, 1.0),
        ("GET /api/users/{id}", 14, 1.0),  # a class constant, its constraint dropped
        # `value` and `method` arrays: each path under each verb, on the annotation's line
        ("POST /api/users/{id}/disable", 17, 1.0),
        ("POST /api/users/{id}/off", 17, 1.0),
        ("PUT /api/users/{id}/disable", 17, 1.0),
        ("PUT /api/users/{id}/off", 17, 1.0),
        # nothing for `resetUsers`: a `${…}` path is configuration
    ]


def test_jaxrs_resource() -> None:
    """`@Path` under the class's, each `@GET` … a verb; a locator (`@Path` and no verb)
    serves routes that depend on its caller, so none."""
    assert _routes(_fixture("OrderResource.java")) == [
        ("GET /orders/{id}", 10, 1.0),  # `{ id : \\d+ }`: whitespace and constraint dropped
        ("POST /orders", 14, 1.0),
    ]


def test_micronaut_controller() -> None:
    assert _routes(_fixture("BookController.java")) == [
        ("GET /books/{isbn}", 8, 1.0),  # `{?fields}`, a query expansion, dropped
        ("GET /books", 11, 1.0),  # no value: `/`
    ]
    src = (
        "import io.micronaut.http.annotation.*;\n"
        '@Controller\nclass C {\n  @Post(uris = {"/a{/b}", "/c{+d}"}) void m() {}\n}\n'
    )
    assert _routes(src) == [("POST /a/{b}", 4, 1.0), ("POST /c{d}", 4, 1.0)]


def test_spring_verbs_union_with_the_class_and_default_to_any() -> None:
    src = SPRING + (
        '@RestController\n@RequestMapping(path = "/v", method = RequestMethod.GET)\n'
        "class A {\n"
        '  @PostMapping(path = "/p") void p() {}\n'
        '  @RequestMapping("/q") void q() {}\n'
        "}\n"
        '@Controller\nclass B {\n  @RequestMapping("/r") void r() {}\n'
        '  @RequestMapping(value = "/t", method = RequestMethod.TRACE) void t() {}\n'
        '  @RequestMapping(value = "/u", method = VERBS) void u() {}\n}\n'
    )
    assert _names(src) == ["POST /v/p", "GET /v/p", "GET /v/q", "ANY /r"]


def test_interfaces_abstract_and_generic_classes_serve_nothing() -> None:
    src = SPRING + (
        '@FeignClient("users")\ninterface UsersClient {\n'
        '  @GetMapping("/users") String users();\n'
        '  @RestController class Nested { @GetMapping("/n") String n() { return ""; } }\n}\n'
        '@RestController\nabstract class Base { @GetMapping("/b") String b() { return ""; } }\n'
        '@RestController\nclass Generic<T> { @GetMapping("/g") String g() { return ""; } }\n'
    )
    assert _names(src) == []


def test_only_a_class_spring_can_make_a_bean_of_is_read() -> None:
    """A member class is read on its own, without the enclosing class's prefix, and only
    when it is `static`: an inner class is never a bean."""
    src = SPRING + (
        '@RestController\n@RequestMapping("/outer")\nclass Outer {\n'
        '  @RestController static class Nested { @GetMapping("/n") String n() { return ""; } }\n'
        '  @RestController class Inner { @GetMapping("/i") String i() { return ""; } }\n'
        "  void local() {\n"
        '    @RestController class Local { @GetMapping("/l") String l() { return ""; } }\n'
        "  }\n}\n"
        'enum E { X; @RestController static class InEnum { @GetMapping("/e") String e() { return ""; } } }\n'
    )
    assert _names(src) == ["GET /n", "GET /e"]


def test_a_controller_that_may_inherit_its_mapping_is_skipped() -> None:
    def admin(own: str, heritage: str) -> str:
        return (
            SPRING
            + f'@RestController\n{own}class Admin {heritage}{{\n  @GetMapping("/x") void x() {{}}\n}}\n'
        )

    assert _names(admin("", "extends BaseController ")) == []
    assert _names(admin('@RequestMapping("/admin")\n', "extends BaseController ")) == [
        "GET /admin/x"
    ]
    assert _names(admin("", "implements UsersApi ")) == []
    assert _names(admin('@RequestMapping("/c")\n', "implements UsersApi ")) == ["GET /c/x"]


@pytest.mark.parametrize(
    ("head", "want"),
    [
        ("@RestController @ApiV1", []),  # a composed annotation may carry a prefix
        ('@RestController @Slf4j @RequiredArgsConstructor @Tag(name = "b")', ["GET /x"]),
        ("", []),  # no stereotype: it may be the base of a controller
        ('@RequestMapping("/base")', []),
        ("@RepositoryRestController", []),  # Spring Data REST's base path
        ('@BasePathAwareController @RequestMapping("/e")', []),
        # its own mapping and a stereotype: only Spring Data REST's skip decides
        ('@RestController @RepositoryRestController @RequestMapping("/e")', []),
        ('@Controller @BasePathAwareController @RequestMapping("/e")', []),
        ('@RestController @ApiV1 @RequestMapping("/f")', ["GET /f/x"]),  # its own mapping wins
    ],
)
def test_a_spring_class_whose_prefix_may_come_from_another_annotation_is_skipped(
    head: str, want: list[str]
) -> None:
    assert _names(SPRING + f'{head}\nclass A {{\n  @GetMapping("/x") void x() {{}}\n}}\n') == want


def test_the_overview_lists_the_plain_class_annotations() -> None:
    """The set is closed, so the page writes it out for a user to check their annotation."""
    page = (Path(__file__).parents[2] / "docs/features/code-index/overview.md").read_text()
    listed = page.split("outside this list", 1)[1].split("each matched by its simple", 1)[0]
    assert set(re.findall(r"`@(\w+)`", listed)) == _SPRING_PLAIN_CLASS_ANNOTATIONS


def test_a_file_without_a_framework_import_serves_nothing() -> None:
    body = '@RestController\nclass A {\n  @GetMapping("/q") void q() {}\n}\n'
    assert _names("package com.acme.web;\n" + body) == []
    qualified = (
        "package com.acme.web;\n"
        "@org.springframework.web.bind.annotation.RestController\nclass A {\n"
        '  @org.springframework.web.bind.annotation.GetMapping("/q") void q() {}\n}\n'
    )
    assert _names(qualified) == ["GET /q"]  # the gate holds through the package's text
    commented = "// built on org.springframework.web.bind.annotation\n" + body
    assert _names(commented) == []
    # a mapping written with another package is not Spring's
    other = SPRING + '@RestController\nclass A {\n  @com.acme.GetMapping("/q") void q() {}\n}\n'
    assert _names(other) == []


def test_a_file_whose_tree_has_an_error_serves_no_route() -> None:
    controller = '@RestController class A { @GetMapping("/x") String x() { return ""; } }\n'
    pf = _broken(SPRING + '<#if v1>@RequestMapping("/v1")</#if>\n' + controller)
    assert pf.tree is not None
    cls = next(c for c in pf.tree.root_node.children if c.type == "class_declaration")
    before = cls.prev_sibling
    # recovery puts the class's mapping in an ERROR node before a clean class: a check on
    # the class's own node would read `GET /x`, which the rendered class may serve at /v1/x
    assert not cls.has_error and before is not None and before.type == "ERROR"
    assert any(c.type == "annotation" for c in before.children)
    assert route_facets(pf) == []
    assert route_facets(_broken(SPRING + controller + BROKEN)) == []
    assert _names(SPRING + controller) == ["GET /x"]


def test_constants_resolve_within_the_file_only() -> None:
    def controller(fields: str, value: str) -> list[str]:
        return _names(
            SPRING
            + f"@RestController\nclass A {{\n  {fields}\n  @GetMapping({value}) void x() {{}}\n}}\n"
        )

    assert controller('static final String BASE = "/api";', 'BASE + "/x"') == ["GET /api/x"]
    assert controller('static final String BASE = "/api";', '(BASE + "/x")') == ["GET /api/x"]
    assert controller("", "Paths.X") == []
    twice = 'static final String BASE = "/a"; static final String BASE = "/b";'
    assert controller(twice, "BASE") == []
    assert controller("static final String A = B; static final String B = A;", "A") == []
    # not a `static final String` with a value: unread
    for field in (
        'private String BASE = "/y";',
        'static String BASE = "/y";',
        "static final String BASE;",
    ):
        assert controller(field, "BASE") == []
    assert controller('static final String BASE = """\n/y""";', "BASE") == []  # a text block


def test_a_constant_chain_past_the_depth_is_unread() -> None:
    def chain(n: int) -> list[str]:
        """`C0 = C1 + "/c"` … `C{n-1} = "/b"`: n constants, `/b` then n - 1 `/c`."""
        links = "".join(f'static final String C{i} = C{i + 1} + "/c"; ' for i in range(n - 1))
        fields = f'{links}static final String C{n - 1} = "/b";'
        return _names(
            SPRING
            + f"@RestController\nclass A {{\n  {fields}\n  @GetMapping(C0) void x() {{}}\n}}\n"
        )

    # each constant spends two of the depth's nodes, its name and its value
    reads = java_annotations.MAX_CONSTANT_DEPTH // 2
    assert chain(reads) == ["GET /b" + "/c" * (reads - 1)]
    assert chain(reads + 1) == []


def test_constants_follow_java_scope() -> None:
    inner_constant = SPRING + (
        "import static com.acme.Paths.BASE;\n"
        '@RestController\nclass UserController {\n  static class Defaults { static final String BASE = "/x"; }\n'
        "  @GetMapping(BASE) void x() {}\n}\n"
    )
    assert _names(inner_constant) == []

    def nested(heritage: str = "", own: str = "") -> str:
        return SPRING + (
            f'class Outer {{\n  static final String BASE = "/x";\n'
            f"  @RestController {own}static class Inner {heritage}{{ @GetMapping(BASE) void x() {{}} }}\n}}\n"
        )

    assert _names(nested()) == ["GET /x"]
    # an inherited `BASE` would shadow the outer one; with no mapping of its own the class is
    # skipped anyway, so it carries one
    assert _names(nested("extends Base ", '@RequestMapping("/i") ')) == []
    implements = SPRING + (
        '@RestController\n@RequestMapping("/c")\nclass A implements Api {\n  @GetMapping(BASE) void x() {}\n}\n'
    )
    assert _names(implements) == []
    own = SPRING + (
        '@RestController\n@RequestMapping("/c")\nclass A extends Base {\n'
        '  static final String BASE = "/x";\n  @GetMapping(BASE) void x() {}\n}\n'
    )
    assert _names(own) == ["GET /c/x"]  # its own declaration hides an inherited one
    # a class's own annotations sit outside its body
    header = SPRING + (
        "@RestController\n@RequestMapping({value})\nclass UserController {{\n"
        '  static final String BASE = "/x";\n  @GetMapping("/y") void y() {{}}\n}}\n'
    )
    assert _names(header.format(value="BASE")) == []
    assert _names(header.format(value="UserController.BASE")) == ["GET /x/y"]


def test_route_line_is_inside_the_handler_span() -> None:
    for name, handlers in (
        ("UserController.java", {"listUsers", "userById", "disableUser"}),
        ("OrderResource.java", {"orderById", "createOrder"}),
        ("BookController.java", {"bookByIsbn", "allBooks"}),
    ):
        pf = _pf(_fixture(name), f"{WEB}/{name}")
        found = set()
        for f in route_facets(pf):
            (handler,) = [
                s.name
                for s in pf.symbols
                if s.kind == "function" and s.start_line <= f.line <= s.end_line
            ]
            found.add(handler)
        assert found == handlers, name


def test_a_java_file_the_route_reader_decides_rides_symbols() -> None:
    def ride(pf: ParsedFile) -> tuple[bool, list[Any]]:
        _chunks, _prefixes, facets = _chunks_for(pf, pf.path, pf.source, 6000)
        assert not any(s.kind == "statement" for s in pf.symbols)  # it runs no SQL
        return _facets_ride_symbols(pf, pf.path, False, facets), facets

    served, facets = ride(
        _pf(SPRING + '@RestController class A { @GetMapping("/x") void x() {} }\n')
    )
    assert served and [f.kind for f in facets] == ["http_route"]
    abstract = SPRING + '@RestController abstract class A { @GetMapping("/x") void x() {} }\n'
    assert ride(_pf(abstract)) == (True, [])
    assert ride(_broken(BROKEN))[0]
    clean = _pf("package com.acme.web;\nclass A { void f() {} }\n")
    assert ride(clean) == (False, []) and not may_have_routes(clean)


class _JavaIngestStore(_IngestStore):
    """`_IngestStore` with the read a Java file's import resolution makes."""

    async def live_paths_present(self, org: str, ns: str, paths: list[str]) -> set[str]:
        return set()


# The six live rows of the fixture controller: lines 11, 14 and 17
_LIVE = [
    {**_live(f"{WEB}/UserController.java", f.kind, f.name, line=f.line), "ordinal": f.ordinal}
    for f in route_facets(_pf(_fixture("UserController.java")))
]


@pytest.mark.parametrize(
    ("edit", "moved_span"),
    [
        # three import lines after `package`, one the parser does not read: `listUsers`
        # moves onto the line of the `GET /api/users/{id}` row
        (
            lambda src: src.replace(
                "package com.acme.web;\n",
                "package com.acme.web;\nimport module java.base;\nimport java.util.Map;\nimport java.util.Set;\n",
            ),
            (14, 15),
        ),
        # a clean tree the class rule gives up, its lines unmoved
        (
            lambda src: src.replace(
                "public class UserController", "public abstract class UserController"
            ),
            None,
        ),
    ],
    ids=["syntax-error", "abstract"],
)
async def test_a_controller_whose_routes_are_given_up_tombstones_them(
    edit: Any, moved_span: tuple[int, int] | None
) -> None:
    path = f"{WEB}/UserController.java"
    source = edit(_fixture("UserController.java"))
    pf = _pf(source, path)
    assert route_facets(pf) == [] and _facets_ride_symbols(pf, path, False, [])
    store = _JavaIngestStore(facets={path: [dict(r) for r in _LIVE]})
    await _ingest_one(store, path, source)
    rows = store.written("code_test_facets")
    assert len(rows) == 6 and all(r["tombstoned_at"] is not None for r in rows)
    assert {(r["name"], r["line"]) for r in rows} == {(r["name"], r["line"]) for r in _LIVE}
    gone = {(r["name"], r["ordinal"]) for r in rows}
    still_live = [r for r in _LIVE if (r["name"], r["ordinal"]) not in gone]
    (list_users,) = [s for s in pf.symbols if s.name == "listUsers"]
    span = {"path": path, "qualified_name": list_users.qualified_name, "kind": "function"}
    span |= {"start_line": list_users.start_line, "end_line": list_users.end_line}
    # the stale `GET /api/users/{id}` row would give the moved `listUsers` its key
    if moved_span is not None:
        assert (span["start_line"], span["end_line"]) == moved_span
        assert "GET /api/users/{}" in contracts.target_keys_at([span], _LIVE, [])[0]
    assert contracts.target_keys_at([span], still_live, []) == ([], [], [])


@pytest.mark.parametrize("name", ["java-route-product-class", "java-route-product-constants"])
def test_route_cost_is_linear(name: str, settings_override: Any) -> None:
    """A class's prefixes times its method's paths, as literals or as constants of the
    class: the walk (whose parse `lane_walks._routes` checks has no error at both sizes, so
    the timing covers a whole walk) fills the file at N and grows linearly to 4N."""
    settings_override(code_parse_timeout_s=600)  # the deadline the walk's parse sets
    walk, text = next((w[1], w[2]) for w in WALKS if w[0] == name)
    assert len(walk(text(_WALK_N))) == MAX_ROUTE_FACETS  # type: ignore[arg-type]
    small, big = walk_cost(name, floor=0.1)
    assert big < 0.1 or big < RATIO * small, (small, big)
