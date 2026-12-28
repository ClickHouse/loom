"""Check the branch and loop behind a Java location question."""

from __future__ import annotations

import pytest
from loom.file_catalog import FileCatalog, from_files

from server.code.domain.extract.lang_java import parse_java

_HEAD = "c" * 40
_ROUTES = "src/net/Directory.java"
_RULES = "src/net/Policy.java"
_PICK = """package net;
public class Directory {
  void collect(Group group, List<String> result) {
    if (group.enabled()) {
      Entries entries = group.find("route[active]");
      boolean found = false;
      for (Entry route : entries) {
        result.add(route.address());
        found = true;
      }
      if (!found) {
        Entry route = group.findFirst("route");
        if (route != null)
          result.add(route.address());
      }
    }
  }
}
"""
_WALK = """package net;
public class Policy {
  boolean allowsAccess(Object source) {
    if (source instanceof Folder) {
      Folder folder = (Folder) source;
      int depth = 0;
      do {
        if (folder.rules.allowsAccess()) return true;
        folder = folder.getParent();
        depth++;
      } while (depth < 9 && folder != null);
    }
    return false;
  }
}
"""
_DEFAULT = (
    "A directory has no route marked active, yet the listing still contains an address. "
    "Which method picks the default route?"
)
_DEPTH = (
    "My folder loses permissions when deeply nested. "
    "Which method limits how far up the tree the access check goes?"
)
_SOURCES = {_ROUTES: _PICK, _RULES: _WALK}


def _catalog(sources: dict[str, str], stale: str = "") -> FileCatalog:
    files = []
    for path, source in sources.items():
        files.append(
            dict(
                path=path,
                indexed_commit=_HEAD,
                size_bytes=len(source.encode()),
                loc=source.count("\n") + 1,
                declarations=[
                    dict(
                        name=s.name,
                        qualified_name=s.qualified_name,
                        kind=s.kind,
                        tier="treesitter",
                        start_line=s.start_line + int(s.name == stale),
                        end_line=s.end_line,
                    )
                    for s in parse_java(path, source.encode()).symbols
                ],
            )
        )
    catalog = from_files(
        "org",
        "code-demo",
        dict(
            files=files, total=len(files), truncated=False, as_of=dict(status="fresh", commit=_HEAD)
        ),
    )
    assert catalog
    return catalog


@pytest.mark.parametrize(
    ("query", "path"),
    [
        (_DEFAULT, _ROUTES),
        ("No route is flagged as active. Where is the fallback route picked?", _ROUTES),
        (_DEPTH, _RULES),
        ("Where is the cap on how high up the access check looks?", _RULES),
    ],
)
def test_local_branch_evidence_in_eager_and_deferred_catalogs(query: str, path: str) -> None:
    catalog = _catalog(_SOURCES)
    calls = []

    def read(commit: str, paths: tuple[str, ...]) -> dict[str, str]:
        calls.append((commit, paths))
        return _SOURCES

    local = catalog.with_sources(_SOURCES, expected_commit=_HEAD)
    lazy = catalog.defer_sources(read, expected_commit=_HEAD)
    assert lazy and local
    assert not catalog.shortlist(query, expected_commit=_HEAD)
    assert catalog.source_paths_for(query, expected_commit=_HEAD) == tuple(_SOURCES)
    for client in (local, lazy):
        assert not client.shortlist(query, expected_commit="b" * 40)
        assert not calls
        assert client.shortlist(query, expected_commit=_HEAD) == (path,)
        assert client.shortlist(query, expected_commit=_HEAD) == (path,)
    assert calls == [(_HEAD, tuple(_SOURCES))]


def test_same_guard_inside_an_outer_loop_and_a_wrapped_write() -> None:
    source = (
        _PICK.replace("Group group,", "Group[] groups,")
        .replace("if (group.enabled())", "for (Group group: groups) if (group.enabled())")
        .replace("route.address()", "Network.Record.make(label, route.address())")
        .replace("find(", "queryAll(")
        .replace("findFirst(", "queryFirst(")
        .replace("route", "endpoint")
    )
    query = (
        "An entry in a remote directory has no endpoint tagged as active, "
        "but the result includes an address. Where is the default endpoint chosen?"
    )
    texts = {**_SOURCES, _ROUTES: source}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local
    assert local.shortlist(query, expected_commit=_HEAD) == (_ROUTES,)


def test_a_while_loop_can_bound_a_check_on_a_different_hierarchy() -> None:
    source = (
        _WALK.replace("do {", "while (depth < 12 && folder != null) {")
        .replace("} while (depth < 9 && folder != null);", "}")
        .replace("getParent", "parent")
        .replace("depth++;", "++depth;")
        .replace("rules", "acl")
    )
    query = (
        "Folder reads fail after I nest several groups. "
        "Where is the depth cap on how far up the ACL the access lookup searches?"
    )
    texts = {**_SOURCES, _RULES: source}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local
    assert local.shortlist(query, expected_commit=_HEAD) == (_RULES,)
    assert not local.shortlist(query.replace("ACL", "XYZ"), expected_commit=_HEAD)


@pytest.mark.parametrize(
    "query",
    [
        _DEFAULT.replace("active", "archived"),
        _DEFAULT.replace("route marked", "profile marked"),
        _DEFAULT.replace("default route", "default address"),
        _DEFAULT.replace("an address", "a timestamp"),
        _DEFAULT.replace("still contains", "no longer contains"),
        _DEFAULT.replace("picks", "discards"),
        _DEFAULT.replace("route?", "route and logs it?"),
        _DEFAULT.replace("route?", "route in the tests?"),
        _DEPTH.replace("access", "ownership"),
        _DEPTH.replace("folder", "invoice"),
        _DEPTH.replace("nested", "nested before a write"),
        _DEPTH.replace("up the tree", "down the tree"),
        _DEPTH.replace("how far", "exactly five levels"),
        _DEPTH.replace("goes?", "goes without checking a role?"),
        _DEPTH + " Which method retries?",
    ],
)
def test_different_target_or_unsupported_request_abstains(query: str) -> None:
    catalog = _catalog(_SOURCES)
    local = catalog.with_sources(_SOURCES, expected_commit=_HEAD)
    lazy = catalog.defer_sources(lambda *_: _SOURCES, expected_commit=_HEAD)
    assert lazy and local
    assert not local.shortlist(query, expected_commit=_HEAD)
    assert not lazy.shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("group.enabled()", "false"),
        ("route[active]", "route[blocked]"),
        ("route : entries", "route : others"),
        ("found = false", "found = true"),
        ("found = true", "ready = true"),
        ("if (!found)", "if (found)"),
        ("if (!found)", "if (!ready)"),
        ("if (!found)", "found = false; if (!found)"),
        ("group.findFirst", "other.findFirst"),
        ('findFirst("route")', 'findFirst("address")'),
        ("findFirst", "findLast"),
        ("route != null", "route == null"),
        ("result.add", "other.add"),
        ("route.address()", "other.address()"),
        ("if (group.enabled()) {", "if (group.enabled()) { /*"),
    ],
)
def test_mismatched_selector_guard_or_write_abstains(before: str, after: str) -> None:
    texts = {**_SOURCES, _ROUTES: _PICK.replace(before, after, 1)}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local
    assert not local.shortlist(_DEFAULT, expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("source instanceof Folder", "false"),
        ("depth < 9", "other < 9"),
        ("depth < 9", "depth > 9"),
        ("depth < 9", "depth < 0"),
        ("depth < 9 && ", ""),
        ("depth++", "attempts++"),
        (" && ", " || "),
        ("folder != null", "other != null"),
        ("folder.getParent()", "other.getParent()"),
        ("folder.getParent()", "folder.child()"),
        ("folder.rules", "other.rules"),
        ("rules.allowsAccess", "rules.hasQuota"),
        ("return true;", "return false;"),
        ("return false;", "return true;"),
    ],
)
def test_other_checks_or_unbounded_walks_abstain(before: str, after: str) -> None:
    texts = {**_SOURCES, _RULES: _WALK.replace(before, after)}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local
    assert not local.shortlist(_DEPTH, expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("query", "path", "owner", "method"),
    [(_DEFAULT, _ROUTES, "Directory", "collect"), (_DEPTH, _RULES, "Policy", "allowsAccess")],
)
def test_ambiguous_or_stale_sites_abstain(query: str, path: str, owner: str, method: str) -> None:
    source = _SOURCES[path]
    for texts, stale in (
        (_SOURCES, method),
        (_SOURCES, owner),
        ({**_SOURCES, "src/net/Other.java": source.replace(owner, "Other")}, ""),
        ({**_SOURCES, path: "/*\n" + source + "*/"}, ""),
        ({**_SOURCES, path: "// " + " " * (128 * 1024) + "\n" + source}, ""),
    ):
        local = _catalog(texts, stale).with_sources(texts, expected_commit=_HEAD)
        assert local
        assert not local.shortlist(query, expected_commit=_HEAD)


def test_missing_grammar_skips_the_deferred_read(monkeypatch: pytest.MonkeyPatch) -> None:
    catalog = _catalog(_SOURCES)
    monkeypatch.setattr("loom.file_java_conditions._parser", lambda: None)
    local = catalog.with_sources(_SOURCES, expected_commit=_HEAD)
    lazy = catalog.defer_sources(lambda *_: pytest.fail("unexpected read"), expected_commit=_HEAD)
    assert local and lazy
    for query in (_DEFAULT, _DEPTH):
        assert not catalog.source_paths_for(query, expected_commit=_HEAD)
        assert not local.shortlist(query, expected_commit=_HEAD)
        assert not lazy.shortlist(query, expected_commit=_HEAD)


def test_a_filename_and_comments_cannot_win_or_break_a_tie() -> None:
    mimic = """package net;
public class Folder {
  // Directory has no route marked active. The default route supplies an address.
  // Group.find("route[active]") and group.findFirst("route");
  // The access check limits how far up the tree we go.
  boolean allowsAccess(Folder folder) { return folder.rules.allowsAccess(); }
}
"""
    texts = {**_SOURCES, "src/net/Folder.java": mimic}
    catalog = _catalog(texts)
    local = catalog.with_sources(texts, expected_commit=_HEAD)
    assert local
    assert not catalog.shortlist(_DEPTH, expected_commit=_HEAD)
    assert local.shortlist(_DEPTH, expected_commit=_HEAD) == (_RULES,)
    assert local.shortlist(_DEFAULT, expected_commit=_HEAD) == (_ROUTES,)
    texts[_RULES] = _WALK.replace("depth < 9", "depth > 9")
    texts[_ROUTES] = _PICK.replace("if (!found)", "if (found)")
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local
    assert not local.shortlist(_DEPTH, expected_commit=_HEAD)
    assert not local.shortlist(_DEFAULT, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "unrelated",
    [
        "// invoice timestamp archive\n",
        "String invoice; long timestamp; Object archive;",
        'String note() { return "invoice timestamp archive"; }',
    ],
)
@pytest.mark.parametrize(
    "query",
    [
        _DEPTH.replace("folder", "invoice"),
        _DEPTH.replace("tree", "archive"),
        _DEFAULT.replace("an address", "a timestamp"),
        _DEFAULT.replace("directory", "archive"),
        _DEFAULT.replace("an address", "a file"),
    ],
)
def test_only_the_matched_code_supports_a_report(query: str, unrelated: str) -> None:
    texts = {p: s.replace("{", "{\n  " + unrelated, 1) for p, s in _SOURCES.items()}
    catalog = _catalog(texts)
    local = catalog.with_sources(texts, expected_commit=_HEAD)
    lazy = catalog.defer_sources(lambda *_: texts, expected_commit=_HEAD)
    assert local and lazy
    for client in (local, lazy):
        assert not client.shortlist(query, expected_commit=_HEAD)
        assert client.shortlist(_DEFAULT, expected_commit=_HEAD) == (_ROUTES,)
        assert client.shortlist(_DEPTH, expected_commit=_HEAD) == (_RULES,)


def test_named_endpoints_keep_their_request_order_without_reading_source() -> None:
    query = (
        "Where does Directory.collect choose the fallback route and where does "
        "Policy.allowsAccess limit how far up the tree it looks?"
    )
    catalog = _catalog(_SOURCES)
    local = catalog.with_sources(_SOURCES, expected_commit=_HEAD)
    lazy = catalog.defer_sources(lambda *_: pytest.fail("unexpected read"), expected_commit=_HEAD)
    assert local and lazy
    for client in (catalog, local, lazy):
        assert client.shortlist(query, expected_commit=_HEAD) == (_ROUTES, _RULES)


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(
    ("owner", "source", "query"),
    [
        ("Policy", _WALK, _DEPTH),
        ("Directory", _PICK, "No route is flagged as active. Where is the fallback route picked?"),
    ],
)
def test_stale_competitor_vetoes_a_valid_site_in_either_order(
    owner: str, source: str, query: str, reverse: bool
) -> None:
    texts = {**_SOURCES, "src/net/Other.java": source.replace(owner, "Other")}
    if reverse:
        texts = dict(reversed(texts.items()))
    catalog = _catalog(texts, owner)
    local = catalog.with_sources(texts, expected_commit=_HEAD)
    lazy = catalog.defer_sources(lambda *_: texts, expected_commit=_HEAD)
    assert local and lazy
    assert not local.shortlist(query, expected_commit=_HEAD)
    assert not lazy.shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize(("property_name", "getter"), [("an error", "getErr"), ("a file", "file")])
def test_the_added_getter_supports_short_and_abbreviated_names(
    property_name: str, getter: str
) -> None:
    texts = {**_SOURCES, _ROUTES: _PICK.replace("route.address()", f"route.{getter}()")}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local
    query = _DEFAULT.replace("an address", property_name)
    assert local.shortlist(query, expected_commit=_HEAD) == (_ROUTES,)
    assert not local.shortlist(_DEFAULT, expected_commit=_HEAD)


def test_a_class_acronym_needs_a_directly_supported_subject() -> None:
    source = _WALK.replace(
        "public class Policy {",
        """/** Enforces the ACL on invoices and reviews. */
public class Policy {
  boolean visible(Invoice invoice) {
    return allowsAccess(invoice.parentFolder);
  }""",
    )
    query = _DEPTH.replace("folder", "invoice").replace("tree", "ACL")
    texts = {**_SOURCES, _RULES: source}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local
    assert local.shortlist(query, expected_commit=_HEAD) == (_RULES,)
    assert not local.shortlist(query.replace("invoice", "review"), expected_commit=_HEAD)
    assert not local.shortlist(query.replace("ACL", "XYZ"), expected_commit=_HEAD)
    for altered, stale in (
        (source, "visible"),
        (source.replace("return allowsAccess", "return peer.allowsAccess"), ""),
        (source.replace("invoice.parentFolder", "invoice.otherFolder"), ""),
        (source.replace("/**", "/*"), ""),
    ):
        texts[_RULES] = altered
        local = _catalog(texts, stale).with_sources(texts, expected_commit=_HEAD)
        assert local
        assert not local.shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize("comment", ["// advance\n", "/* count */ "])
def test_comment_before_increment_cannot_hide_a_second_walk(comment: str) -> None:
    other = _WALK.replace("Policy", "Other").replace("depth++;", comment + "depth++;")
    path = "src/net/Other.java"
    for texts in ({**_SOURCES, path: other}, {path: other, **_SOURCES}):
        local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
        assert local
        assert not local.shortlist(_DEPTH, expected_commit=_HEAD)
    local = _catalog({path: other}).with_sources({path: other}, expected_commit=_HEAD)
    assert local
    assert local.shortlist(_DEPTH, expected_commit=_HEAD) == (path,)


@pytest.mark.parametrize("guard", [" false ", "(false)", "/* check */ false", "(!true)"])
def test_parentheses_and_comments_do_not_activate_dead_branches(guard: str) -> None:
    texts = {**_SOURCES, _ROUTES: _PICK.replace("group.enabled()", guard)}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local
    assert not local.shortlist(_DEFAULT, expected_commit=_HEAD)


_BASE = """package net;
public class Base { boolean allowsAccess(Object input) { return false; } }"""


@pytest.mark.parametrize(
    "body",
    [
        """class Local {
          boolean allowsAccess(Object src) { return true; }
          boolean check() { return allowsAccess(invoice.parentFolder); }
        }
        return new Local().check();""",
        """return new Base() {
          boolean check() { return allowsAccess(invoice.parentFolder); }
        }.check();""",
    ],
)
def test_a_nested_class_does_not_bind_a_sibling_call(body: str) -> None:
    source = _WALK.replace(
        "Policy {", "Policy {\n  boolean visible(Invoice invoice) {" + body + "}"
    )
    texts = {
        "src/net/Base.java": _BASE,
        _RULES: source,
    }
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local
    assert not local.shortlist(_DEPTH.replace("folder", "invoice"), expected_commit=_HEAD)
    assert local.shortlist(_DEPTH, expected_commit=_HEAD) == (_RULES,)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("Object source", "Object source, int flags"),
        ("Object source", "Object source, Object... options"),
        ("(Folder) source", "(Folder) cached"),
        ("source instanceof", "cached instanceof"),
        ("if (source instanceof", "source = cached; if (source instanceof"),
    ],
)
def test_the_single_argument_must_seed_the_checked_walk(before: str, after: str) -> None:
    source = _WALK.replace(
        "Policy {",
        """Policy extends Base {
      Object cached;
      boolean visible(Invoice invoice) { return allowsAccess(invoice.parentFolder); }""",
    )
    texts = {"src/net/Base.java": _BASE, _RULES: source}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local
    assert local.shortlist(_DEPTH, expected_commit=_HEAD) == (_RULES,)

    texts[_RULES] = source.replace(before, after)
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local
    assert not local.shortlist(_DEPTH, expected_commit=_HEAD)
    assert not local.shortlist(_DEPTH.replace("folder", "invoice"), expected_commit=_HEAD)


@pytest.mark.parametrize(("path", "query"), [(_RULES, _DEPTH), (_ROUTES, _DEFAULT)])
def test_same_sized_nonclass_metadata_cannot_prove_a_class(path: str, query: str) -> None:
    indexed = {**_SOURCES, path: _SOURCES[path].replace("public class", "   interface")}
    local = _catalog(indexed).with_sources(_SOURCES, expected_commit=_HEAD)
    assert local
    assert not local.shortlist(query, expected_commit=_HEAD)


def test_mixed_catalog_skips_java_condition_work(monkeypatch: pytest.MonkeyPatch) -> None:
    texts = {**_SOURCES, "src/net/log.ts": "// unrelated module\n"}
    monkeypatch.setattr("loom.file_java_conditions.sites", lambda *_: pytest.fail("unused scan"))
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local


def test_direct_cursor_from_a_sibling_conditional_call() -> None:
    source = """package net;
public class Policy {
  static boolean visible(boolean bypass, Invoice invoice) {
    if (allowsAccess(invoice.getParent()) || bypass) return true;
    return false;
  }
  static boolean allowsAccess(@Checked Folder folder) {
    int depth = 0;
    while (depth < 12 && folder != null) {
      if (folder.rules.allowsAccess()) return true;
      folder = folder.getParent();
      ++depth;
    }
    return false;
  }
}
"""
    texts = {_RULES: source}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local
    for subject in ("folder", "invoice"):
        query = _DEPTH.replace("folder", subject)
        assert local.shortlist(query, expected_commit=_HEAD) == (_RULES,)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (" && ", "\n && "),
        (" < 9 && ", " /* depth */ < /* top */ 9 /* stop */ && "),
        (" && folder != null", "&&folder/*current*/!=// guard\nnull"),
        ("folder.rules.", "folder. /* field */ rules\n . "),
        ("folder.getParent()", "folder /* up */ .getParent ()"),
        ("depth++;", "++ /* count */ depth;"),
    ],
)
def test_trivia_cannot_break_a_tie_between_parent_walks(before: str, after: str) -> None:
    other = _WALK.replace("Policy", "Other").replace(before, after)
    path = "src/net/Other.java"
    for texts in ({**_SOURCES, path: other}, {path: other, **_SOURCES}):
        local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
        assert local
        assert not local.shortlist(_DEPTH, expected_commit=_HEAD)
    local = _catalog({path: other}).with_sources({path: other}, expected_commit=_HEAD)
    assert local
    assert local.shortlist(_DEPTH, expected_commit=_HEAD) == (path,)


@pytest.mark.parametrize(
    ("extends", "base"),
    [
        ("extends Base", "class Base { boolean allowsAccess(Folder item) {return false;} }"),
        ("extends net.Base", "class Base { boolean allowsAccess(Folder item) {return false;} }"),
        (
            "implements Base",
            "interface Base { default boolean allowsAccess(Folder item) {return false;} }",
        ),
    ],
)
def test_a_more_specific_inherited_overload_can_receive_the_call(extends: str, base: str) -> None:
    source = _WALK.replace(
        "Policy {",
        "Policy "
        + extends
        + """ {
      boolean visible(Invoice invoice) { return allowsAccess(invoice.parentFolder); }""",
    )
    texts = {_RULES: source, "src/net/Base.java": "package net; public " + base}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local
    assert not local.shortlist(_DEPTH.replace("folder", "invoice"), expected_commit=_HEAD)
    assert local.shortlist(_DEPTH, expected_commit=_HEAD) == (_RULES,)


@pytest.mark.parametrize("expression", ["false && %s", "true || %s", "(!(true)) && (%s)"])
def test_constant_operands_cannot_prove_a_call_or_selector(expression: str) -> None:
    source = _WALK.replace(
        "Policy {",
        "Policy { boolean valid(Invoice invoice) { return "
        + (expression % "allowsAccess(invoice.parentFolder)")
        + "; }",
    )
    texts = {
        _RULES: source,
        _ROUTES: _PICK.replace("group.enabled()", expression % "group.enabled()"),
    }
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local
    assert not local.shortlist(_DEPTH.replace("folder", "invoice"), expected_commit=_HEAD)
    assert not local.shortlist(_DEFAULT, expected_commit=_HEAD)


def test_the_element_itself_cannot_be_the_accumulator() -> None:
    texts = {**_SOURCES, _ROUTES: _PICK.replace("result.add(", "route.add(")}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local
    assert not local.shortlist(_DEFAULT, expected_commit=_HEAD)


@pytest.mark.parametrize(("getter", "other"), [("Mode", "model"), ("Port", "portal")])
def test_a_getter_prefix_alone_cannot_bind_the_property(getter: str, other: str) -> None:
    texts = {**_SOURCES, _ROUTES: _PICK.replace("route.address()", f"route.get{getter}()")}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local
    assert not local.shortlist(_DEFAULT.replace("an address", "a " + other), expected_commit=_HEAD)
    exact = _DEFAULT.replace("an address", "a " + getter.lower())
    assert local.shortlist(exact, expected_commit=_HEAD) == (_ROUTES,)


def test_unrelated_base_methods_and_nonconstant_conditions_allow_evidence() -> None:
    source = _WALK.replace(
        "Policy {",
        """Policy extends Base {
          static boolean valid(Invoice invoice, boolean ready) {
            return ready && allowsAccess(invoice.parentFolder);
          }""",
    ).replace("boolean allowsAccess", "static boolean allowsAccess")
    texts = {
        _RULES: source,
        "src/net/Base.java": _BASE.replace("allowsAccess", "canArchive"),
        _ROUTES: _PICK.replace("group.enabled()", "group.enabled() && group.ready()"),
    }
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local
    assert local.shortlist(_DEFAULT, expected_commit=_HEAD) == (_ROUTES,)
    assert local.shortlist(_DEPTH.replace("folder", "invoice"), expected_commit=_HEAD) == (_RULES,)


def test_trivia_does_not_hide_a_competing_selector() -> None:
    source = (
        _PICK.replace("Directory", "Other")
        .replace("findFirst(", "findFirst /* first */ (\n")
        .replace("result.add(", "result .add ( ")
        .replace("found = true", "found=true")
    )
    query = "No route is flagged as active. Where is the fallback route picked?"
    texts = {"src/net/Other.java": source}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local
    assert local.shortlist(query, expected_commit=_HEAD) == tuple(texts)
    texts.update(_SOURCES)
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local
    assert not local.shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("path", "owner", "query"), [(_RULES, "Policy", _DEPTH), (_ROUTES, "Directory", _DEFAULT)]
)
def test_a_long_method_competes_in_either_order(path: str, owner: str, query: str) -> None:
    source = _SOURCES[path].replace(") {", ") { /*" + " " * 8200 + "*/", 1)
    other = "src/net/Other.java"
    rival = source.replace(owner, "Other")
    for texts in ({**_SOURCES, other: rival}, {other: rival, **_SOURCES}):
        local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
        assert local
        assert not local.shortlist(query, expected_commit=_HEAD)
    local = _catalog({path: source}).with_sources({path: source}, expected_commit=_HEAD)
    assert local
    assert local.shortlist(query, expected_commit=_HEAD) == (path,)


def test_the_combined_file_budget_includes_long_sibling_methods() -> None:
    source = _WALK.replace(
        "Policy {",
        """Policy {
        boolean visible(Invoice invoice) {
          /**/
          return allowsAccess(invoice.parentFolder);
        }""",
    )
    padding = 128 * 1024 - len(_PICK.encode()) - len(source.encode())
    for extra in (0, 1):
        comment = "/*" + " " * (padding + extra) + "*/"
        texts = {_RULES: source.replace("/**/", comment), _ROUTES: _PICK}
        local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
        assert local
        query = _DEPTH.replace("folder", "invoice")
        assert local.shortlist(query, expected_commit=_HEAD) == (() if extra else (_RULES,))
        assert local.shortlist(_DEFAULT, expected_commit=_HEAD) == (() if extra else (_ROUTES,))


def test_sibling_subjects_stay_with_the_walk_that_receives_them() -> None:
    second = (
        _WALK.partition("Policy {")[2].rpartition("}")[0].replace("allowsAccess", "allowsReview")
    )
    source = _WALK.replace(
        "Policy {",
        """Policy {
          boolean visible(Invoice invoice) { return allowsAccess(invoice.parentFolder); }
          boolean eligible(Ticket ticket) { return allowsReview(ticket.parentFolder); }
        """
        + second,
    )
    texts = {_RULES: source}
    local = _catalog(texts).with_sources(texts, expected_commit=_HEAD)
    assert local
    for subject, check, other in (("invoice", "access", "review"), ("ticket", "review", "access")):
        query = _DEPTH.replace("folder", subject)
        assert local.shortlist(query.replace("access", check), expected_commit=_HEAD) == (_RULES,)
        assert not local.shortlist(query.replace("access", other), expected_commit=_HEAD)
