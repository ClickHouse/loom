"""A pinned sibling declaration can type an ambiguous call in a Go range loop."""

from __future__ import annotations

import pytest

from server.code.app.index import ingest_edges
from server.code.app.index.ingest_parse import parse_file
from server.code.domain.extract.edges_treesitter import collect_call_names, extract_edges_and_misses
from server.code.domain.extract.go_implementors import candidate_method_keys
from server.code.domain.extract.name_scope import gate_name_table

_CALLER = """package audio
func Mix(d *Deck) {
    for _, t := range d.tracks {
        t.Play()
    }
}
"""
_OWNER = """package audio
type Deck struct { tracks []*Track }
type Track struct{}
"""
_METHODS = """package audio
func (t *Track) Play() {}
type Clip struct{}
func (c Clip) Play() {}
"""


async def _resolve(
    monkeypatch,
    *,
    caller=_CALLER,
    owner=_OWNER,
    methods=_METHODS,
    pinned=None,
    change=None,
    caller_path="a/mix.go",
    owner_path="a/types.go",
    method_path="a/play.go",
    method_change=None,
    check_keys=None,
    extra=None,
    full=False,
):
    files = {
        caller_path: caller,
        owner_path: owner,
        method_path: methods,
        "b/types.go": _OWNER + "func (t Track) Play() {}\n",
    }
    files.update(extra or {})
    parsed = {path: parse_file(path, text.encode()) for path, text in files.items()}
    pf = parsed[caller_path]
    names = collect_call_names(pf)
    table = {}
    defined = {}
    for f in parsed.values():
        for s in f.symbols:
            defined[s.qualified_name, s.id] = s
            if s.name in names:
                table.setdefault(s.name, []).append((s.id, s.qualified_name, s.kind))
    table = gate_name_table({k: sorted(set(v)) for k, v in table.items()}, "go")
    reads = []
    asked = []

    class Repo:
        async def live_paths_present(self, org, ns, wanted):
            return set(files).intersection(wanted)

        async def name_candidates(self, org, ns, names):
            return {name: table[name] for name in names if name in table}

        async def return_types_for_qualified(self, org, ns, names):
            return {}

        async def symbols_by_keys(self, org, ns, keys, *, independent=()):
            asked.append(keys)
            rows = []
            for key in keys:
                if key not in defined:
                    continue
                s = defined[key]
                row = dict(
                    tier="treesitter",
                    qualified_name=s.qualified_name,
                    symbol_id=s.id,
                    name=s.name,
                    kind=s.kind,
                    path=s.path,
                    signature=s.signature,
                    start_line=s.start_line,
                    end_line=s.end_line,
                )
                if change and s.qualified_name == "a.audio::Deck":
                    row.update(change)
                if method_change and s.qualified_name == "a.audio::Track::Play":
                    row.update(method_change)
                rows.append(row)
            return rows

    async def module_index(*args):
        return []

    async def git(org, ns, path, cap, **_):
        reads.append((org, ns, path, cap))
        return owner if pinned is None else pinned

    monkeypatch.setattr(ingest_edges, "_go_module_index", module_index)
    monkeypatch.setattr(ingest_edges, "_git_text", git)
    if full:
        stats = ingest_edges.FileIngestStats(caller_path)
        edges, _ = await ingest_edges._derive_edges(Repo(), "o", "n", pf, caller_path, stats)
        assert not stats.error
        return edges
    ctx = await ingest_edges._go_lane_context(Repo(), "o", "n", pf, table)
    for org, ns, path, cap in reads:
        assert (org, ns, path) == ("o", "n", owner_path)
        assert 0 < cap <= 64 * 1024
    expected = candidate_method_keys(pf, table)
    assert len(asked) == int(bool(expected))
    if expected:
        assert asked[0][: len(expected)] == expected[:500]
        assert len(asked[0]) == len(set(asked[0])) <= 500
        assert set(ctx["go_method_sigs"]) == {
            sid for q, sid in expected[:500] if (q, sid) in defined
        }
    if check_keys:
        check_keys(asked[0], expected, defined)
    edges, _ = extract_edges_and_misses(pf, table, None, None, ctx)
    return [(e.line, e.to_qualified_name, e.confidence) for e in edges if e.edge_kind == "calls"], [
        path for _, _, path, _ in reads
    ]


@pytest.mark.parametrize("written", ["[]*Track", "[]Track", "map[string]*Track"])
@pytest.mark.parametrize("head", ["func Mix(d *Deck)", "func (d Deck) Mix()"])
async def test_only_one_pinned_declaration_read_for_repeated_ambiguous_calls(
    monkeypatch, written, head
):
    caller = _CALLER.replace("func Mix(d *Deck)", head).replace(
        "t.Play()", "t.Play()\n        t.Play()"
    )
    edges, reads = await _resolve(
        monkeypatch, caller=caller, owner=_OWNER.replace("[]*Track", written)
    )
    assert edges == [(4, "a.audio::Track::Play", 0.9), (5, "a.audio::Track::Play", 0.9)]
    assert reads == ["a/types.go"]


@pytest.mark.parametrize(
    "written",
    [
        "Track",
        "*Track",
        "[][]Track",
        "chan Track",
        "Tracks",
        "[]x.Track",
        "[]**Track",
        "[]T",
        "[]int",
        "[]struct{}",
        "map[int][]Track",
    ],
)
async def test_bare_type_alone_cannot_prove_the_value(monkeypatch, written):
    assert not (await _resolve(monkeypatch, owner=_OWNER.replace("[]*Track", written)))[0]


@pytest.mark.parametrize(
    "caller",
    [
        _CALLER.replace("*Deck", "*x.Deck"),
        _CALLER.replace("*Deck", "[]Deck"),
        _CALLER.replace("t.Play()", "if ok { t := Clip{}; t.Play() }"),
        _CALLER.replace("t.Play()", "func(t Clip) { t.Play() }(Clip{})"),
        _CALLER.replace("for _, t", "if ok { d := Other{}; for _, t").replace(
            "t.Play()", "t.Play() }"
        ),
        _CALLER.replace("_, t :=", "t :="),
        _CALLER.replace("_, t :=", "_, t ="),
        _CALLER.replace("range d.tracks", "range d.inner.tracks"),
        _CALLER.replace("package audio", 'package audio\nimport . "example.com/models"'),
        _CALLER.replace("func Mix", "func Mix[Deck any]"),
    ],
)
async def test_no_read_for_uncertain_receiver_or_binding(monkeypatch, caller):
    assert (await _resolve(monkeypatch, caller=caller))[1] == []


@pytest.mark.parametrize(
    "pinned",
    [
        "",
        "package audio\ntype Deck struct{}\n",
        _OWNER.replace("audio", "other"),
        _OWNER.replace("[]*Track", "[]*Track; tracks []Clip"),
        _OWNER.replace("type Deck", "type Deck[T any]"),
        _OWNER.replace("struct{}", "= Clip"),
        _OWNER.replace("package audio", 'package audio\nimport . "example.com/models"'),
        _OWNER.replace("[]*Track", "Track"),
    ],
)
async def test_reject_missing_conflicting_or_stale_source(monkeypatch, pinned):
    assert not (await _resolve(monkeypatch, pinned=pinned))[0]


@pytest.mark.parametrize(
    "change",
    [
        {"path": "other/types.go"},
        {"path": "a/../types.go"},
        {"path": "/a/types.go"},
        {"tier": "scip"},
        {"path": "a/types_test.go"},
    ],
)
async def test_do_not_read_a_nonlocal_or_unverified_owner(monkeypatch, change):
    assert (await _resolve(monkeypatch, change=change))[1] == []


async def test_unique_or_unrelated_calls_keep_the_current_resolution(monkeypatch):
    methods = _METHODS.replace("func (c Clip) Play() {}", "")
    assert (await _resolve(monkeypatch, methods=methods))[1] == []
    assert (await _resolve(monkeypatch, caller=_CALLER.replace("t.Play()", "_ = t")))[1] == []


@pytest.mark.parametrize(
    "change",
    [
        {"path": "a/.private.go"},
        {"path": "a/_internal.go"},
        {"path": "a/name\n.go"},
        {"start_line": 8},
        {"end_line": 900},
        {"name": "Other"},
    ],
)
async def test_hidden_paths_or_mismatched_rows(monkeypatch, change):
    edges, reads = await _resolve(monkeypatch, change=change)
    assert edges == []
    if "path" in change:
        assert not reads


@pytest.mark.parametrize(
    "body",
    [
        "if ok { type t = Clip; t.Play(Clip{}) }",
        "func() { t.Play() }()",
        "t.Play(); t.Play()",
    ],
)
async def test_conflicting_or_nested_uses_of_the_iterator(monkeypatch, body):
    assert not (await _resolve(monkeypatch, caller=_CALLER.replace("t.Play()", body)))[1]


@pytest.mark.parametrize(
    "pinned",
    [
        _OWNER + "type Track = Clip\n",
        _OWNER + "type Deck struct{}\n",
        "//go:build linux\n" + _OWNER,
        _OWNER.replace("[]*Track", "[]Label"),
    ],
)
async def test_duplicate_or_partial_source(monkeypatch, pinned):
    assert not (await _resolve(monkeypatch, pinned=pinned))[0]


async def test_only_the_proven_call_uses_the_new_type(monkeypatch):
    caller = _CALLER + "func Other(t any) { t.Play() }\n"
    assert (await _resolve(monkeypatch, caller=caller))[0] == [(4, "a.audio::Track::Play", 0.9)]


async def test_optional_sibling_failure_keeps_other_calls(monkeypatch):
    from server.code.domain.extract import go_range_fields

    def fail(*args):
        raise RuntimeError("parse refused")

    monkeypatch.setattr(go_range_fields, "parse_go", fail)
    caller = _CALLER + "func Main(d *Deck) { Mix(d) }\n"
    edges, _ = await _resolve(monkeypatch, caller=caller)
    assert [q for _, q, _ in edges] == ["a.audio::Mix"]


async def test_type_declaration_from_another_local_file_already_in_the_name_table(monkeypatch):
    owner = _OWNER.replace("type Track struct{}", "")
    methods = _METHODS + "type Track struct{}\n"
    caller = _CALLER + "func Setup(t *Track) {}\n"
    assert (await _resolve(monkeypatch, caller=caller, owner=owner, methods=methods))[0] == [
        (4, "a.audio::Track::Play", 0.9)
    ]
    # The method's bare receiver spelling alone does not prove the type.
    assert not (await _resolve(monkeypatch, owner=owner, methods=methods))[0]
    assert not (
        await _resolve(
            monkeypatch,
            caller=caller,
            owner=owner,
            methods=methods.replace("type Track struct{}", "type Track = Clip"),
        )
    )[0]


async def test_two_distinct_owners_get_no_per_loop_reads(monkeypatch):
    caller = _CALLER + _CALLER.partition("\n")[2].replace("Mix(", "Remix(").replace(
        "*Deck", "*Player"
    )
    owner = _OWNER + "type Player struct { tracks []Clip }\n"
    assert (await _resolve(monkeypatch, caller=caller, owner=owner)) == ([], [])


async def test_two_loops_on_one_owner_reuse_one_read(monkeypatch):
    caller = _CALLER + _CALLER.partition("\n")[2].replace("Mix(", "Remix(").replace(
        "d.tracks", "d.clips"
    )
    owner = (
        _OWNER.replace("tracks []*Track", "tracks []*Track; clips []Clip") + "type Clip struct{}\n"
    )
    methods = _METHODS.replace("type Clip struct{}", "")
    edges, reads = await _resolve(monkeypatch, caller=caller, owner=owner, methods=methods)
    assert edges == [(4, "a.audio::Track::Play", 0.9), (9, "a.audio::Clip::Play", 0.9)]
    assert reads == ["a/types.go"]


@pytest.mark.parametrize("side", ["owner_path", "caller_path"])
@pytest.mark.parametrize("suffix", ["linux", "linux_arm64", "windows_amd64", "386", "darwin_test"])
async def test_platform_specific_files_cannot_supply_a_shared_owner(monkeypatch, side, suffix):
    assert await _resolve(monkeypatch, **{side: f"a/types_{suffix}.go"}) == ([], [])


@pytest.mark.parametrize(
    "variant",
    [
        "//go:build linux\npackage audio\ntype Deck struct { tracks []Clip }\n",
        "package audio\ntype Deck = Clip\n",
        "package audio\ntype Deck struct { Base; tracks []Clip }\n",
        "package audio\ntype Deck struct { tracks []Clip }\n",
    ],
)
async def test_competing_owner_definitions_do_not_type_the_loop(monkeypatch, variant):
    assert await _resolve(monkeypatch, extra={"a/types_linux.go": variant}) == ([], [])


@pytest.mark.parametrize(
    "method_path",
    ["a/play_test.go", "a/play_linux.go", "a/_play.go", "a/.play.go"],
)
async def test_method_must_be_a_regular_package_file(monkeypatch, method_path):
    assert not (await _resolve(monkeypatch, method_path=method_path))[0]


@pytest.mark.parametrize(
    "method_change",
    [
        {"tier": "scip"},
        {"symbol_id": "wrong"},
        {"name": "wrong"},
        {"kind": "method"},
        {"path": "b/play.go"},
        {"signature": "() [go:build windows]"},
    ],
)
async def test_exact_parser_method_is_required(monkeypatch, method_change):
    assert not (await _resolve(monkeypatch, method_change=method_change))[0]


async def test_python_method_in_a_matching_module_is_not_a_go_target(monkeypatch):
    methods = _METHODS.replace("func (t *Track) Play() {}", "")
    extra = {"a/audio.py": "class Track:\n    def Play(self): pass\n"}
    assert not (await _resolve(monkeypatch, methods=methods, extra=extra))[0]


async def test_dotted_directory_with_the_same_qualified_method_and_id(monkeypatch):
    args = dict(caller_path="a/one/mix.go", owner_path="a/one/types.go")
    assert not (await _resolve(monkeypatch, method_path="a.one/play.go", **args))[0]
    assert (await _resolve(monkeypatch, method_path="a/one/play.go", **args))[0] == [
        (4, "a.one.audio::Track::Play", 0.9)
    ]


async def test_method_in_caller_uses_its_own_declaration(monkeypatch):
    def check(keys, expected, defined):
        assert all(q != "a.audio::Track::Play" for q, _ in keys)

    caller = _CALLER + _METHODS.partition("\n")[2]
    assert (
        await _resolve(monkeypatch, caller=caller, methods="package audio\n", check_keys=check)
    )[0] == [(4, "a.audio::Track::Play", 0.9)]
    assert (
        await _resolve(
            monkeypatch, caller=caller, methods="package audio\n", caller_path="a/mix_test.go"
        )
    ) == ([], [])


@pytest.mark.parametrize("path", ["a/mix.go", "a/mix_test.go"])
async def test_unique_local_target_keeps_its_stronger_confidence(monkeypatch, path):
    caller = _CALLER + "func (t *Track) Play() {}\n"
    methods = _METHODS.replace("func (t *Track) Play() {}", "")
    assert (await _resolve(monkeypatch, caller=caller, methods=methods, caller_path=path))[0] == [
        (4, "a.audio::Track::Play", 1.0)
    ]


async def test_duplicate_or_competing_method_identity_is_not_verified(monkeypatch):
    extra = {"a/replacement.go": "package audio\nfunc (t Track) Play(i int) {}\n"}
    assert not (await _resolve(monkeypatch, extra=extra))[0]


@pytest.mark.parametrize("room", [0, 1, 2])
async def test_range_keys_never_displace_other_lookups(monkeypatch, room):
    from server.code.domain.extract import go_implementors

    def wanted(pf, table):
        original = candidate_method_keys(pf, table)
        return original + [
            (f"a.audio::Other{i}", str(i)) for i in range(500 - room - len(original))
        ]

    monkeypatch.setattr(go_implementors, "candidate_method_keys", wanted)

    def check(keys, expected, defined):
        assert len(keys) == (500 if room == 2 else 500 - room)
        assert {q for q, _ in keys if q.endswith("::Play")} == (
            {"a.audio::Track::Play", "a.audio::Clip::Play"} if room == 2 else set()
        )

    edges, reads = await _resolve(monkeypatch, check_keys=check)
    assert bool(edges) == bool(reads) == (room == 2)


async def test_same_name_loop_caller_excluded_from_local_competition(monkeypatch):
    caller = (
        _CALLER.replace("func Mix(d *Deck)", "func (d Deck) Play()") + "func (t *Track) Play() {}\n"
    )
    methods = _METHODS.replace("func (t *Track) Play() {}", "")
    assert (await _resolve(monkeypatch, caller=caller, methods=methods))[0] == [
        (4, "a.audio::Track::Play", 1.0)
    ]
    caller += "type Dial struct{}\nfunc (Dial) Play() {}\n"
    assert (await _resolve(monkeypatch, caller=caller, methods=methods))[0] == [
        (4, "a.audio::Track::Play", 0.9)
    ]


async def test_factory_and_range_share_the_method_check(monkeypatch):
    caller = (
        _CALLER
        + """func (d *Deck) Next() *Track { return nil }
func (d *Deck) Play() { d.Next().Play() }
"""
    )

    def check(keys, expected, defined):
        assert {q for q, _ in keys[len(expected) :]} == {
            "a.audio::Track::Play",
            "a.audio::Clip::Play",
        }

    edges, reads = await _resolve(monkeypatch, caller=caller, check_keys=check)
    assert reads == ["a/types.go"]
    assert sorted((line, qn, score) for line, qn, score in edges if qn.endswith("::Play")) == [
        (4, "a.audio::Track::Play", 0.9),
        (8, "a.audio::Track::Play", 0.9),
    ]


@pytest.mark.parametrize("receiver", ["Mixer[Deck]", "*Mixer[Deck]"])
async def test_generic_method_parameter_can_shadow_the_struct(monkeypatch, receiver):
    caller = """package audio
type Source interface { tracks(func(int, Clip) bool) }
type Mixer[T Source] struct{}
func (m MixerType) Mix(d Deck) {
    for _, t := range d.tracks {
        t.Play()
    }
}
""".replace("MixerType", receiver)
    assert await _resolve(monkeypatch, caller=caller) == ([], [])


async def test_a_changed_field_queues_the_untouched_loop_for_repair(monkeypatch):
    from server.code.app.index.dependent_pages import Scan

    methods = _METHODS.replace("type Clip struct{}", "")
    owner = _OWNER + "type Clip struct{}\n"
    caller = _CALLER.replace("t.Play()", "t.Play()\n        t.Play()")

    async def derive(text):
        return await _resolve(monkeypatch, caller=caller, owner=text, methods=methods, full=True)

    before = await derive(owner)
    after = await derive(owner.replace("[]*Track", "[]*Clip"))

    def check(edges, element):
        assert [(e.line, e.to_qualified_name) for e in edges if e.edge_kind == "calls"] == [
            (n, "a.audio::" + element + "::Play") for n in (4, 5)
        ]
        (read,) = [e for e in edges if e.edge_kind == "reads"]
        assert (read.line, read.from_qualified_name, read.to_qualified_name) == (
            3,
            "a.audio::Mix",
            "a.audio::Deck::tracks",
        )
        return read.to_symbol_id

    retired = check(before, "Track")
    assert retired != check(after, "Clip")

    class Repo:
        async def live_edges_to_symbols(self, org, ns, ids, *, edge_kinds, **kwargs):
            return [
                dict(path=e.path)
                for e in before
                if e.to_symbol_id in ids and e.edge_kind in edge_kinds
            ]

    (page,) = await Scan("retired", (retired,)).read(Repo(), "o", "n", 8)
    assert page.paths == ["a/mix.go"]
