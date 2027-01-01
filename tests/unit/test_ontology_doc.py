"""The `loom-ontology/1` document (`ontology_doc`): each stored row's entry and the status
it stores, the meta digest equal to the list's, the YAML writer's scalar rule (plain only
when both loaders read the text back as itself, else JSON-quoted, a literal block for text
with line breaks, flow style up to 60 characters), the comments, and a property: any
document loads back under `yaml.SafeLoader` and libyaml's `yaml.CSafeLoader` as the tree
it was written from."""

from __future__ import annotations

import difflib
import json
from typing import Any

import pytest
import yaml
from hypothesis import given, settings
from hypothesis import strategies as st

from server.identity.app.namespace_ontology import entry_sha256
from server.identity.domain import ontology_doc as doc
from server.identity.domain import ontology_hash, ontology_layers
from server.identity.domain.ontology_doc import Document, TermEntry
from tests.unit._ontology_rows import stored_row

LOADERS = (yaml.SafeLoader, yaml.CSafeLoader)
READ = "aaaaaaaaaa"  # a repository the reader reads
HIDDEN = "bbbbbbbbbb"  # one it does not


def _entry(name: str, **fields: Any) -> TermEntry:
    return TermEntry("entity_type", name, "own", "", "accepted", None, fields)


def _yaml(*entries: TermEntry, comments: dict[doc.Key, str] | None = None) -> str:
    terms = {(e.kind, e.name): e for e in entries}
    return doc.render_yaml(Document(("acme", "billing"), terms), refs={}, comments=comments or {})


def _loads(text: str) -> list[Any]:
    """`text` as each loader reads it."""
    return [yaml.load(text, Loader=loader) for loader in LOADERS]


@pytest.mark.parametrize(
    ("kind", "name", "status", "layer", "served", "memory_facts"),
    [
        ("entity_type", "customer", "accepted", "own", "accepted", None),
        ("entity_type", "customer", "pending", "own", "pending", None),
        ("entity_type", "customer", "tombstoned", "own", "retired", None),
        ("relation_verb", "depends_on", "accepted", "own", "accepted", None),
        ("relation_verb", "caused_by", "follows", "follow", "accepted", None),
        ("relation_verb", "caused_by", "accepted", "follow", "accepted", True),
        ("relation_verb", "caused_by", "unused", "follow", "accepted", False),
        ("relation_verb", "caused_by", "pending", "copy_of", "pending", None),
        ("relation_verb", "caused_by", "tombstoned_follows", "hide", "accepted", None),
        ("relation_verb", "caused_by", "tombstoned", "hide", "accepted", True),
        ("relation_verb", "caused_by", "tombstoned_unused", "hide", "accepted", False),
        ("relation_verb", "caused_by", "tombstoned_pending", "hide", "pending", None),
    ],
)
def test_each_stored_status_is_one_entry_that_stores_it_again(
    kind: str, name: str, status: str, layer: str, served: str, memory_facts: bool | None
) -> None:
    entry = doc.entry_of(stored_row(kind, name, status), [])
    assert entry is not None
    assert (entry.layer, entry.status, entry.memory_facts) == (layer, served, memory_facts)
    assert entry.layer_of == ("" if layer == "own" else "seed")
    assert entry.stored_status() == status


# Read from `ontology_layers`, which owns the statuses: one added there fails the test below
# until `ontology_doc` writes it, instead of moving its terms to `partial.unreadable`.
@pytest.mark.parametrize(
    "status", sorted(ontology_layers.RESERVED | {"accepted", "pending", "tombstoned"})
)
def test_every_status_a_seed_relation_row_stores_is_an_entry_that_stores_it_again(
    status: str,
) -> None:
    entry = doc.entry_of(stored_row("relation_verb", "caused_by", status), [])
    assert entry is not None
    assert entry.stored_status() == status


def test_a_seed_relation_whose_row_sets_a_relation_field_is_a_copy() -> None:
    entry = doc.entry_of(stored_row("relation_verb", "caused_by", "follows", inverse="led_to"), [])
    assert entry is not None
    assert (entry.layer, entry.fields) == ("copy_of", {"inverse": "led_to"})


@pytest.mark.parametrize(
    "row",
    [
        stored_row("metric", "revenue"),
        stored_row("entity_type", "customer", "follows"),
        stored_row("relation_verb", "caused_by", "archived"),
        stored_row("relation_verb", "depends_on", attributes="{not json"),
    ],
)
def test_a_row_this_build_cannot_read_has_no_entry(row: dict[str, Any]) -> None:
    assert doc.entry_of(row, []) is None


ROWS = [
    stored_row(
        "entity_type",
        "customer",
        description="A paying account.",
        usage_notes="Excludes test accounts.",
        aliases=["client", "account_holder"],
        parent_type="party",
        entity_spec=json.dumps({"identity": ["email"]}),
        code_refs=[f"{READ}:models/customer.py#Customer", f"{HIDDEN}:x.py", f"{READ}:a.py"],
    ),
    stored_row("entity_type", "lead", "pending"),
    stored_row("entity_type", "prospect", "tombstoned"),
    stored_row(
        "relation_verb",
        "depends_on",
        transitive=1,
        inverse="dependency_of",
        from_types=["entity:service"],
        attributes=json.dumps([{"name": "since", "type": "datetime"}]),
        derived_json=json.dumps({"path": ["a", "b"]}),
    ),
    stored_row("relation_verb", "caused_by", "accepted", usage_notes="Root causes only."),
    stored_row("relation_verb", "caused_by", "pending", description="Our cause."),
    stored_row("relation_verb", "blocks", "tombstoned_unused"),
]


@pytest.mark.parametrize("row", ROWS, ids=lambda r: f"{r['name']}-{r['status']}")
def test_the_meta_sha256_is_the_sha256_the_list_serves(row: dict[str, Any]) -> None:
    readable = [r for r in row["code_refs"] if r.startswith(READ)]
    entry = doc.entry_of(row, readable)
    assert entry is not None
    assert entry.code_refs_hidden == len(row["code_refs"]) - len(readable)
    assert ontology_hash.term_sha256(entry.stored_form()) == entry_sha256(row, readable)


def test_every_field_the_digest_covers_has_its_place_in_an_entry() -> None:
    # The status and the hidden refs' count are written as the entry's status and comment.
    assert ontology_hash.HASHED - {"code_refs_hidden"} <= set(doc.KEY_ORDER)
    assert len(set(doc.KEY_ORDER)) == len(doc.KEY_ORDER)


def test_a_document_lists_terms_by_kind_then_name_with_their_keys_in_order() -> None:
    readable = [f"{READ}:a.py", f"{READ}:models/customer.py#Customer"]
    terms = {}
    for row in ROWS[:5]:
        entry = doc.entry_of(row, readable if row["name"] == "customer" else [])
        assert entry is not None
        terms[(entry.kind, entry.name)] = entry
    shown = {ref: "acme/billing:" + ref.partition(":")[2] for ref in readable}
    text = doc.render_yaml(Document(("acme", "billing"), terms), refs=shown, comments={})
    assert text == (
        "format: loom-ontology/1\n"
        "scope: {org: acme, namespace: billing}\n"
        "terms:\n"
        "  # 1 code ref in a repository you cannot read is left out\n"
        "  - kind: entity_type\n"
        "    name: customer\n"
        "    parent_type: party\n"
        "    aliases: [account_holder, client]\n"
        "    description: A paying account.\n"
        "    usage_notes: Excludes test accounts.\n"
        "    entity: {identity: [email]}\n"
        "    code_refs:\n"
        "      - acme/billing:a.py\n"
        "      - acme/billing:models/customer.py#Customer\n"
        "  - kind: entity_type\n"
        "    name: lead\n"
        "    status: pending\n"
        "  - kind: entity_type\n"
        "    name: prospect\n"
        "    status: retired\n"
        "  - kind: relation_verb\n"
        "    name: caused_by\n"
        "    follow: seed\n"
        "    memory_facts: true\n"
        "    usage_notes: Root causes only.\n"
        "  - kind: relation_verb\n"
        "    name: depends_on\n"
        "    transitive: true\n"
        "    inverse: dependency_of\n"
        "    from_types: [entity:service]\n"
        "    attributes: [{name: since, type: datetime}]\n"
        "    derived: {path: [a, b]}\n"
    )
    data = doc.tree(Document(("acme", "billing"), terms), refs=shown, meta=None)
    assert _loads(text) == [data, data]
    assert json.loads(doc.render_json(Document(("acme", "billing"), terms), refs=shown)) == data


def test_an_empty_vocabulary_is_an_empty_list_of_terms() -> None:
    text = _yaml()
    assert text.endswith("terms: []\n")
    assert _loads(text)[0]["terms"] == []


@pytest.mark.parametrize(
    ("text", "written"),
    [
        ("Amounts are in cents.", "Amounts are in cents."),
        ("cents: see docs", '"cents: see docs"'),
        ("accounts #is_test", '"accounts #is_test"'),
        ("issue#12 and a:b", "issue#12 and a:b"),
        ("ends with a colon:", '"ends with a colon:"'),
        ("trailing space ", '"trailing space "'),
        (" leading space", '" leading space"'),
        ("yes", '"yes"'),
        ("No", '"No"'),
        ("null", '"null"'),
        ("off", '"off"'),
        ("12", '"12"'),
        ("2026-05-01", '"2026-05-01"'),
        ("-dash", '"-dash"'),
        ("[x]", '"[x]"'),
        ("Kunde für Rechnungen", '"Kunde für Rechnungen"'),
        ("bell\x07 and \x85 and \u2028", '"bell\\u0007 and \\u0085 and \\u2028"'),
    ],
)
def test_a_text_is_plain_only_when_both_loaders_read_it_back(text: str, written: str) -> None:
    out = _yaml(_entry("customer", description=text))
    assert f"    description: {written}\n" in out
    for loaded in _loads(out):
        assert loaded["terms"][0]["description"] == text


def test_a_comma_is_plain_in_a_block_and_quoted_in_flow_style() -> None:
    out = _yaml(_entry("customer", description="Acme, Inc.", aliases=["Acme, Inc.", "client"]))
    assert '    aliases: ["Acme, Inc.", client]\n' in out
    assert "    description: Acme, Inc.\n" in out
    for loaded in _loads(out):
        assert loaded["terms"][0]["aliases"] == ["Acme, Inc.", "client"]


def test_a_list_past_sixty_characters_in_flow_style_is_a_block() -> None:
    short = ["a" * 28, "b" * 28]  # 60 characters in flow style
    long = ["a" * 28, "b" * 29]
    assert "    aliases: [" + ", ".join(short) + "]\n" in _yaml(_entry("x", aliases=short))
    out = _yaml(_entry("x", aliases=long))
    assert f"    aliases:\n      - {'a' * 28}\n      - {'b' * 29}\n" in out
    assert _loads(out)[0]["terms"][0]["aliases"] == long


def test_text_with_line_breaks_is_a_literal_block_when_it_reads_back_unchanged() -> None:
    notes = "Amounts are in cents.\n\nExcludes test accounts (is_test)."
    out = _yaml(_entry("customer", usage_notes=notes))
    assert out.endswith(
        "    usage_notes: |-\n"
        "      Amounts are in cents.\n"
        "\n"
        "      Excludes test accounts (is_test).\n"
    )
    assert _loads(out)[0]["terms"][0]["usage_notes"] == notes


@pytest.mark.parametrize(
    "notes",
    [
        "  indented first line\nsecond",
        "a trailing space \nsecond",
        "ends with a line break\n",
        "a tab\tinside\nsecond",
        "a carriage return\r\nsecond",
        "\nstarts with a line break",
    ],
)
def test_text_a_literal_block_would_change_is_quoted(notes: str) -> None:
    out = _yaml(_entry("customer", usage_notes=notes))
    assert f"    usage_notes: {json.dumps(notes, ensure_ascii=False)}\n" in out
    for loaded in _loads(out):
        assert loaded["terms"][0]["usage_notes"] == notes


def test_a_one_word_edit_of_a_long_note_is_a_one_line_diff() -> None:
    words = [f"w{i:03d}" for i in range(60)]
    one_line = " ".join(words) + "."
    two_lines = " ".join(words[:30]) + "\n" + " ".join(words[30:]) + "."
    for notes in (one_line, two_lines):
        assert len(notes) == 300
        edited = notes.replace("w007", "x007")
        before = _yaml(_entry("customer", usage_notes=notes)).splitlines()
        after = _yaml(_entry("customer", usage_notes=edited)).splitlines()
        changed = [
            line
            for line in difflib.unified_diff(before, after, lineterm="", n=0)
            if line.startswith(("-", "+")) and not line.startswith(("---", "+++"))
        ]
        assert len(changed) == 2


def test_the_inherited_comment_names_the_seed_and_cuts_each_value() -> None:
    shared = {
        "description": "x" * 100,
        "aliases": ["needs", "requires"],
        "transitive": True,
        "inverse": "causes",
    }
    said = doc.inherited_comment("seed", shared)
    assert said.startswith("seed at export: aliases needs, requires; description ")
    assert said.endswith("; transitive; inverse causes")
    quoted = said.split("description ", 1)[1].split(";", 1)[0]
    assert len(json.loads(quoted)) == doc.COMMENT_VALUE_CHARS


def test_an_inherited_derived_rule_is_said_as_its_entry_writes_it() -> None:
    """Fails when an org rule's comment shows the Python form of the mapping."""
    rule = {"path": [{"direction": "in", "optional": False, "relation": "fixes"}], "project": ""}
    said = doc.inherited_comment("org acme", {"derived": rule})
    assert said.startswith("org acme at export: derived ")
    flow = json.loads(said.removeprefix("org acme at export: derived "))
    assert flow == '{path: [{direction: in, optional: false, relation: fixes}], project: ""}'


def test_comments_stand_above_their_entry_in_yaml_and_json_has_none() -> None:
    entry = TermEntry("relation_verb", "caused_by", "follow", "seed", "accepted", True, {}, 2)
    key = ("relation_verb", "caused_by")
    comment = 'seed at export: description "Line one\\nline two"; inverse causes'
    out = _yaml(entry, comments={key: comment})
    assert out.endswith(
        "terms:\n"
        f"  # {comment}\n"
        "  # 2 code refs in repositories you cannot read are left out\n"
        "  - kind: relation_verb\n"
        "    name: caused_by\n"
        "    follow: seed\n"
        "    memory_facts: true\n"
    )
    assert "#" not in doc.render_json(Document(("acme", "billing"), {key: entry}), refs={})


def test_meta_is_the_last_key_of_each_entry() -> None:
    entry = _entry("customer", description="A paying account.")
    meta = {
        "sha256": "ab" * 32,
        "updated_at": "2026-05-01T12:00:00.000Z",
        "changed_by": "ann",
        "source": "",
    }
    terms = {("entity_type", "customer"): entry}
    text = doc.render_yaml(
        Document(("acme", "billing"), terms),
        refs={},
        comments={},
        meta={("entity_type", "customer"): meta},
    )
    assert text.endswith(
        "    description: A paying account.\n"
        "    meta:\n"
        f"      sha256: {'ab' * 32}\n"
        '      updated_at: "2026-05-01T12:00:00.000Z"\n'
        "      changed_by: ann\n"
        '      source: ""\n'
    )
    assert _loads(text)[1]["terms"][0]["meta"] == meta


# ─── Any document loads back as its tree ──────────────────────────────────────

# Text a YAML writer must quote, escape or keep out of a block: indicators, the comment
# and mapping markers, line breaks of every kind, characters YAML refuses raw, and text
# outside the BMP.
_TRICKY = st.sampled_from(
    [": ", " #", ",", "[", "]", "{", "}", "-", "? ", "&", "*", "!", "|", ">", "'", '"', "%",
     "@", "`", ":", "#", " ", "  ", "\n", "\r", "\t", "\x00", "\x7f", "\x85", "\u2028",
     "\u2029", "\ufeff", "\ufffe", "\uffff", "yes", "null", "~", "0x1F", "1e3", ".inf", "😀",
     "---", "...", "<<", "="]
)  # fmt: skip
_TEXT = st.lists(
    st.one_of(_TRICKY, st.text(st.characters(exclude_categories=("Cs",)), max_size=12)),
    max_size=8,
).map("".join)
_KEY = st.text(st.characters(exclude_categories=("Cs",)), min_size=1, max_size=20)
_JSON = st.recursive(
    st.one_of(
        st.none(), st.booleans(), st.integers(-(2**63), 2**63), st.floats(allow_nan=False), _TEXT
    ),
    lambda inner: st.lists(inner, max_size=4) | st.dictionaries(_KEY, inner, max_size=4),
    max_leaves=12,
)
_FIELDS = st.fixed_dictionaries(
    {},
    optional={
        "description": _TEXT,
        "usage_notes": _TEXT,
        "aliases": st.lists(_TEXT, max_size=4),
        "parent_type": _TEXT,
        "inverse": _TEXT,
        "transitive": st.just(True),
        "from_types": st.lists(_TEXT, max_size=3),
        "attributes": st.lists(st.dictionaries(_KEY, _JSON, max_size=3), max_size=3),
        "entity": st.dictionaries(_KEY, _JSON, max_size=4),
        "code_refs": st.lists(_TEXT, max_size=3),
    },
)

# A seed relation's shared fields, as an inherited comment says them.
_SHARED = st.fixed_dictionaries(
    {},
    optional={
        "aliases": st.lists(_TEXT, max_size=3),
        "description": _TEXT,
        "transitive": st.just(True),
        "inverse": _TEXT,
        "from_types": st.lists(_TEXT, max_size=3),
        "attributes": st.lists(st.fixed_dictionaries({"name": _TEXT, "type": _TEXT}), max_size=3),
    },
)


@st.composite
def _documents(draw: st.DrawFn) -> tuple[Document, dict[str, str], dict[doc.Key, str]]:
    terms: dict[doc.Key, TermEntry] = {}
    for name in draw(st.lists(_TEXT, max_size=4, unique=True)):
        layer = draw(st.sampled_from(["own", "follow", "copy_of", "hide"]))
        fields = ontology_hash.form(draw(_FIELDS))
        entry = TermEntry(
            draw(st.sampled_from(["entity_type", "relation_verb", "attribute"])),
            name,
            layer,
            "" if layer == "own" else "seed",
            draw(st.sampled_from(["accepted", "pending", "retired"])),
            draw(st.sampled_from([None, True, False])),
            fields,
            draw(st.integers(0, 3)),
        )
        terms[(entry.kind, entry.name)] = entry
    refs = {ref: ref for e in terms.values() for ref in e.fields.get("code_refs", ())}
    comments = {key: doc.inherited_comment("seed", draw(_SHARED)) for key in terms}
    return Document((draw(_TEXT), draw(_TEXT)), terms), refs, comments


@settings(max_examples=300, deadline=None)
@given(_documents(), st.dictionaries(_KEY, _TEXT, max_size=3))
def test_any_document_loads_back_under_both_loaders_as_its_tree(
    drawn: tuple[Document, dict[str, str], dict[doc.Key, str]], meta: dict[str, str]
) -> None:
    document, refs, comments = drawn
    metas = {key: meta for key in document.terms}
    for kept in (None, metas):
        data = doc.tree(document, refs=refs, meta=kept)
        text = doc.render_yaml(document, refs=refs, comments=comments, meta=kept)
        assert _loads(text) == [data, data]
        assert json.loads(doc.render_json(document, refs=refs, meta=kept)) == data
