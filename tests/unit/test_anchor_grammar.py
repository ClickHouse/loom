"""`anchor_grammar`: anchor forms, the repository scope, bounds and the text warnings of
a parse. CH-free."""

from __future__ import annotations

import time

import pytest

from server.knowledge.domain.anchor_grammar import (
    ENTRY_CHARS_MAX,
    EXPLICIT_ANCHORS_MAX,
    PREFIXLESS_GLOBS_MAX,
    SCOPE_REPOS_MAX,
    AnchorWarning,
    Declared,
    ParsedDocument,
    RepoScope,
    anchor_key,
    code_names,
    parse_document,
    parse_entry,
    repo_ref_shape,
    repository_scope,
    row_inputs,
)
from server.knowledge.domain.frontmatter import read_frontmatter
from server.knowledge.domain.section_split import blank_markers
from server.knowledge.domain.sections import DOCUMENT_KEY

REPO_A = "0123456789"
REPO_B = "abcdef0123"


def _parse(
    text: str,
    *,
    tags: tuple[str, ...] = (),
    trunk_repo: str = REPO_A,
    frontmatter_repo_id: str = "",
) -> ParsedDocument:
    return parse_document(
        text=text,
        frontmatter=read_frontmatter(text),
        source_uri="doc://guide.md",
        tags=tags,
        trunk_repo=trunk_repo,
        frontmatter_repo_id=frontmatter_repo_id,
        previous_sections=[],
    )


@pytest.mark.parametrize(
    ("entry", "kind", "declared", "path", "name"),
    [
        ("#charge", "symbol", "#charge", "", "charge"),
        (
            "src/billing.py#Invoice.total",
            "symbol",
            "src/billing.py#Invoice.total",
            "src/billing.py",
            "Invoice.total",
        ),
        (
            "src/billing.py#charge()",
            "symbol",
            "src/billing.py#charge()",
            "src/billing.py",
            "charge",
        ),
        ("src/billing.py", "file", "src/billing.py", "src/billing.py", ""),
        ("./src/billing.py", "file", "src/billing.py", "src/billing.py", ""),
        ("/src/billing.py", "file", "src/billing.py", "src/billing.py", ""),
        ("'src/billing.py'", "file", "src/billing.py", "src/billing.py", ""),
        ("`src/billing.py`", "file", "src/billing.py", "src/billing.py", ""),
        ("src/**", "glob", "src/**", "src/**", ""),
        ("docs/", "glob", "docs/", "docs/**", ""),
        ("**/*.tar.gz", "glob", "**/*.tar.gz", "**/*.tar.gz", ""),
    ],
)
def test_an_entry_reads_as_its_form(
    entry: str, kind: str, declared: str, path: str, name: str
) -> None:
    parsed = parse_entry(entry)
    assert isinstance(parsed, Declared)
    assert (parsed.kind, parsed.declared, parsed.path, parsed.name) == (kind, declared, path, name)
    assert (parsed.glob is not None) == (kind == "glob")


@pytest.mark.parametrize(
    ("entry", "detail"),
    [
        ("", "empty"),
        ("./", "empty"),
        ('""', "empty"),
        ("!src/**", "negation"),
        ("src\\a.py", "backslash"),
        ("src/../a.py", "parent_path"),
        ("src/a.py#not a name", "bad_name"),
        ("src/a.py#", "bad_name"),
        ("src/*.py#charge", "glob_symbol"),
        ("src/{a,b", "unbalanced_braces"),
        ("src/[z-a].py", "bad_class"),
        ("a" * (ENTRY_CHARS_MAX + 1), "too_long"),
    ],
)
def test_an_entry_loom_cannot_read_draws_bad_syntax(entry: str, detail: str) -> None:
    parsed = parse_entry(entry)
    assert isinstance(parsed, AnchorWarning)
    assert (parsed.code, parsed.detail) == ("bad_syntax", detail)
    assert len(parsed.declared) <= ENTRY_CHARS_MAX


def test_anchor_key_names_the_section_channel_and_text() -> None:
    key = anchor_key("s1", "inline", "src/a.py")
    assert key == anchor_key("s1", "inline", "src/a.py")
    assert len(key) == 24 and key.startswith("a")
    assert key != anchor_key("s2", "inline", "src/a.py")
    assert key != anchor_key("s1", "frontmatter", "src/a.py")
    assert key != anchor_key("s1", "inline", "src/b.py")


def test_scope_order_is_trunk_then_tags_then_loom_repo() -> None:
    tags = [f"repo:{REPO_B}", f"repo:{REPO_A}", "repo:short", "team:billing"]
    both = {"frontmatter_repo": "acme/billing", "frontmatter_repo_id": "fedcba9876"}
    assert repository_scope(trunk_repo="1111111111", tags=tags, **both) == RepoScope(
        ("1111111111",), "trunk"
    )
    assert repository_scope(trunk_repo="", tags=tags, **both) == RepoScope((REPO_A, REPO_B), "tag")
    assert repository_scope(trunk_repo="", tags=[], **both) == RepoScope(
        ("fedcba9876",), "frontmatter", ref="acme/billing"
    )
    assert repository_scope(
        trunk_repo="", tags=[], frontmatter_repo="", frontmatter_repo_id=""
    ) == (RepoScope((), "none"))


def test_a_well_formed_loom_repo_value_keeps_the_frontmatter_level_unresolved() -> None:
    """A name the registry lacks and a repository the writer cannot read answer alike."""
    scope = repository_scope(
        trunk_repo="", tags=[], frontmatter_repo="acme/unknown", frontmatter_repo_id=""
    )
    assert scope == RepoScope((), "frontmatter", ref="acme/unknown")
    garbled = repository_scope(
        trunk_repo="", tags=[], frontmatter_repo="!!! ???", frontmatter_repo_id=""
    )
    assert garbled == RepoScope((), "none")


@pytest.mark.parametrize(
    ("value", "shaped"),
    [
        ("acme/billing", True),
        ("github.com/acme/billing", True),
        ("git@github.com:acme/billing.git", True),
        ("https://github.com/acme/billing", True),
        ("repo:0123456789", True),
        ("billing-code", True),
        ("two words", False),
        ("---", False),
        ("", False),
    ],
)
def test_repo_ref_shape(value: str, shaped: bool) -> None:
    assert repo_ref_shape(value) is shaped


def test_row_inputs_hash_the_sorted_repo_tags_only() -> None:
    assert row_inputs([f"repo:{REPO_B}", f"repo:{REPO_A}", "x"]) == row_inputs(
        [f"repo:{REPO_A}", f"repo:{REPO_B}"]
    )
    assert row_inputs([]) != row_inputs([f"repo:{REPO_A}"])


def test_frontmatter_and_inline_declarations_land_in_their_sections() -> None:
    text = (
        "---\npaths: [src/a.py, '#charge']\nglobs: src/**\n---\n"
        "# Guide\n\nIntro.\n\n"
        '## Billing\n\n<!-- loom:covers src/billing.py#Invoice "docs/a b.md" -->\n\n'
        "```\n<!-- loom:covers src/fenced.py -->\n```\n"
    )
    parsed = _parse(text)
    billing = next(s for s in parsed.sections if s.path[-1:] == ("Billing",))
    found = [(d.section_key, d.channel, d.kind, d.declared, d.declared_in) for d in parsed.explicit]
    assert found == [
        (DOCUMENT_KEY, "frontmatter", "file", "src/a.py", "paths"),
        (DOCUMENT_KEY, "frontmatter", "symbol", "#charge", "paths"),
        (DOCUMENT_KEY, "frontmatter", "glob", "src/**", "globs"),
        (billing.key, "inline", "symbol", "src/billing.py#Invoice", ""),
        (billing.key, "inline", "file", "docs/a b.md", ""),
    ]
    assert parsed.scope == RepoScope((REPO_A,), "trunk")
    assert parsed.warnings == []


def test_the_same_declaration_twice_is_one_anchor() -> None:
    text = "---\npaths: [src/a.py]\ncovers: src/a.py\n---\n# T\n"
    parsed = _parse(text)
    assert [(d.declared, d.declared_in) for d in parsed.explicit] == [("src/a.py", "paths")]


def test_text_warnings_name_the_entry_channel_and_section() -> None:
    text = (
        "---\npaths: [src/../x.py]\nloom-check: maybe\n---\n"
        "# Guide\n\n## Billing\n\n<!-- loom:watch src/a.py -->\n<!-- loom:covers !src/** -->\n"
    )
    parsed = _parse(text)
    assert parsed.explicit == []
    assert parsed.warnings == [
        AnchorWarning("bad_syntax", "loom-check", "frontmatter", "", "not_a_boolean"),
        AnchorWarning("bad_syntax", "src/../x.py", "frontmatter", "", "parent_path"),
        AnchorWarning(
            "bad_syntax", "<!-- loom:watch src/a.py -->", "inline", "Billing", "unknown_marker"
        ),
        AnchorWarning("bad_syntax", "!src/**", "inline", "Billing", "negation"),
    ]


def test_the_markers_loom_writes_into_an_instruction_file_draw_no_warning() -> None:
    """The setup block's ends, the learned section's start and a memory marker on a line
    of its own are blanked like any marker, and a file holding them is answered no
    warning; a marker Loom does not write still is, also one that starts like theirs."""
    text = (
        "# Agents\n\n<!-- loom:start (managed by Loom setup: edits here are overwritten) -->\n"
        "## Loom\n\nUse Loom.\n\n<!-- loom:end -->\n\n"
        "<!-- loom:learned -->\n## Rules learned in Loom sessions\n\n"
        "- Run the linter first. <!-- loom:3f2a9c1e7b4d.9e1c22ab -->\n"
        "<!-- loom:0a1b2c3d4e5f.12345678 -->\n"
    )
    parsed = _parse(text)
    assert (parsed.explicit, parsed.warnings) == ([], [])
    assert blank_markers(text).count("loom:") == 1  # the marker that ends a rule is text
    typos = ["<!-- loom:learn -->", "<!-- loom:starts here -->", "<!-- loom:startx -->"]
    typo = _parse(text + "".join(f"{t}\n" for t in typos))
    assert [(w.declared, w.detail) for w in typo.warnings] == [(t, "unknown_marker") for t in typos]


def test_a_covers_marker_with_no_entry_is_empty() -> None:
    parsed = _parse("# Guide\n<!-- loom:covers -->\n<!-- loom:covers  -->\n")
    assert parsed.explicit == []
    assert [(w.code, w.declared, w.section, w.detail) for w in parsed.warnings] == [
        ("bad_syntax", "<!-- loom:covers -->", "Guide", "empty"),
        ("bad_syntax", "<!-- loom:covers  -->", "Guide", "empty"),
    ]


@pytest.mark.parametrize(
    "line",
    [
        "<!-- loom:covers a" + " " * 200_000 + "b -->",
        "<!-- loom:covers a" + " " * 200_000 + "-->",
        "<!-- loom:covers a" + " --> " * 50_000 + "-->",
    ],
)
def test_a_marker_with_long_blank_runs_parses_in_one_pass(line: str) -> None:
    """A pattern that backtracks across blank runs takes minutes on these lines."""
    started = time.perf_counter()
    parsed = _parse(f"# Guide\n{line}\n")
    assert time.perf_counter() - started < 2
    assert [d.declared for d in parsed.explicit][:1] == ["a"]


def test_a_frontmatter_that_does_not_load_is_one_warning() -> None:
    parsed = _parse("---\npaths: [a\n---\n# T\n")
    assert [(w.code, w.channel, w.detail.split(":")[0]) for w in parsed.warnings] == [
        ("bad_syntax", "frontmatter", "frontmatter")
    ]


def test_anchors_without_a_repository_scope_warn_once() -> None:
    parsed = _parse("---\npaths: [src/a.py, src/b.py]\n---\n# T\n", trunk_repo="")
    assert parsed.scope == RepoScope((), "none")
    assert len(parsed.explicit) == 2
    assert parsed.warnings == [AnchorWarning("no_repository_scope")]
    assert _parse("# T\n", trunk_repo="").warnings == []


def test_a_loom_repo_value_that_names_nothing_draws_no_text_warning() -> None:
    parsed = _parse("---\nloom-repo: acme/unknown\npaths: [src/a.py]\n---\n# T\n", trunk_repo="")
    assert parsed.scope == RepoScope((), "frontmatter", ref="acme/unknown")
    assert parsed.warnings == []


def test_a_loom_repo_value_that_is_no_reference_draws_bad_syntax() -> None:
    parsed = _parse("---\nloom-repo: two words\n---\n# T\n", trunk_repo="")
    assert parsed.scope == RepoScope((), "none")
    assert parsed.warnings == [
        AnchorWarning("bad_syntax", "two words", "frontmatter", "", "loom-repo")
    ]


def test_explicit_anchors_are_bounded() -> None:
    entries = "\n".join(f"  - src/f{i}.py" for i in range(EXPLICIT_ANCHORS_MAX + 1))
    parsed = _parse(f"---\npaths:\n{entries}\n---\n# T\n")
    assert len(parsed.explicit) == EXPLICIT_ANCHORS_MAX
    assert parsed.explicit[-1].declared == f"src/f{EXPLICIT_ANCHORS_MAX - 1}.py"
    assert parsed.warnings == [
        AnchorWarning("limit_exceeded", detail=f"explicit_anchors:{EXPLICIT_ANCHORS_MAX}")
    ]


def test_prefixless_globs_are_bounded_and_prefixed_ones_are_not() -> None:
    prefixless = [f"**/*.e{i}" for i in range(PREFIXLESS_GLOBS_MAX + 2)]
    prefixed = [f"src/d{i}/**" for i in range(PREFIXLESS_GLOBS_MAX + 2)]
    listed = "".join(f"  - '{g}'\n" for g in prefixless + prefixed)
    parsed = _parse(f"---\nglobs:\n{listed}---\n# T\n")
    kept = [d.declared for d in parsed.explicit]
    assert kept == prefixless[:PREFIXLESS_GLOBS_MAX] + prefixed
    assert parsed.warnings == [
        AnchorWarning("limit_exceeded", detail=f"prefixless_globs:{PREFIXLESS_GLOBS_MAX}")
    ]


def test_the_scope_is_bounded() -> None:
    ids = [f"{i:010x}" for i in range(SCOPE_REPOS_MAX + 1)]
    parsed = _parse("# T\n", tags=tuple(f"repo:{r}" for r in ids), trunk_repo="")
    assert parsed.scope == RepoScope(tuple(ids[:SCOPE_REPOS_MAX]), "tag")
    assert parsed.warnings == [
        AnchorWarning("limit_exceeded", detail=f"repositories:{SCOPE_REPOS_MAX}")
    ]


def test_each_section_records_the_names_it_writes_as_code() -> None:
    """A symbol at the document level may be a container, which follows the names of
    every section."""
    body = "# Guide\n\nCall `charge_card()` and `Invoice.total`.\n\n## Other\n\nSee `refund`.\n"
    parsed = _parse(f"---\npaths: ['#Invoice']\n---\n{body}")
    by_title = {s.path[-1]: s.key for s in parsed.sections if s.path}
    assert parsed.cited == {
        by_title["Guide"]: ("charge_card", "total"),
        by_title["Other"]: ("refund",),
    }


def test_only_sections_that_declare_a_file_or_a_symbol_are_tokenized() -> None:
    """A write without such an anchor reads no cited name, so tokenizes nothing."""
    body = (
        "# Free\n\nSee `refund`.\n"
        "# Filed\n<!-- loom:covers src/billing.py -->\nSee `charge`.\n"
        "# Named\n<!-- loom:covers #Invoice -->\nSee `total`.\n"
        "# Globbed\n<!-- loom:covers src/** -->\nSee `tax`.\n"
    )
    assert _parse(body.split("# Filed")[0]).cited == {}
    parsed = _parse(f"---\npaths: ['src/billing.py']\n---\n{body}")
    by_title = {s.path[-1]: s.key for s in parsed.sections if s.path}
    assert parsed.cited == {by_title["Filed"]: ("charge",), by_title["Named"]: ("total",)}
    marked = "`charge_card` and `charge_card`\n<!-- loom:covers `refund_all` -->\n"
    assert code_names(marked) == ["charge_card"]
