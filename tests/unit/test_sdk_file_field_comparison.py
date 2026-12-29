"""An incoming call can suggest an additional file for inspection."""

from __future__ import annotations

import sys
from dataclasses import replace
from math import nextafter
from typing import Any
from unittest.mock import Mock

import pytest
from loom.file_candidate_lines import _compare, _supports_both
from loom.file_candidate_lines import suggest as inspect
from loom.file_catalog import from_files
from loom.file_field_comparison import Comparison, plan, suggest
from loom.file_linked_preview import Assessment, _questions
from loom.file_selection import FileSelection, LinkedPair
from loom.file_sources import _digest

_HEAD = "a" * 40
_REPORT = (
    "I used express shipping and supplied a zone. The delivery region is blocked. "
    "How is the delivery post code chosen, and why does the carrier reject the shipment?"
)
_GO = {
    "packing.go": """package shipping
func prepare(parcel Parcel) Label {
    var job Label
    if parcel.Express && parcel.Zone != "" {
        job.Postcode = parcel.Zone
    }
    return job
}

func submit(parcel Parcel) {
    item := prepare(parcel)
    dispatch(item)
}
""",
    "screen.go": """package shipping
func dispatch(delivery Label) {
    region := delivery.Postcode
    blocked := restrictions[region]
    if blocked {
        reject(delivery)
    }
}
""",
}
_SCRIPT = {
    "packing.js": """import { dispatch } from './screen.js'
export function submit(parcel) {
    const job = {}
    if (parcel.express && parcel.zone) {
        job.postcode = parcel.zone
    }
    dispatch(job)
}
""",
    "screen.js": """export function dispatch(delivery) {
    const region = delivery.postcode
    const blocked = restrictions.has(region)
    if (blocked) {
        reject(delivery)
    }
}
""",
}


def _case(
    texts: dict[str, str], *, query: str = _REPORT, linked: bool = True, stale: str = ""
) -> Assessment:
    files: list[dict[str, Any]] = []
    for index, (path, text) in enumerate(texts.items()):
        lines = text.splitlines()
        declarations: list[dict[str, Any]] = []
        for n, line in enumerate(lines, 1):
            if not line.startswith(("func ", "export function ")):
                continue
            name = line.rsplit("(", 1)[0].split()[-1]
            declarations.append(
                dict(
                    name=name,
                    qualified_name=path.split(".")[0] + "::" + name,
                    start_line=n + (path == stale),
                    end_line=lines.index("}", n) + 1,
                    tier="treesitter",
                    kind="function",
                )
            )
        if "type Store struct" in text:
            n = lines.index("type Store struct{}") + 1
            declarations.append(
                dict(
                    name="Store",
                    qualified_name="/.shipping::Store",
                    start_line=n,
                    end_line=n,
                    tier="treesitter",
                    kind="struct",
                )
            )
        for row in declarations:
            if "*Store" in lines[row["start_line"] - 1] and row["kind"] == "function":
                row["qualified_name"] = "/.shipping::Store::" + row["name"]
        files.append(
            dict(
                path=path,
                indexed_commit=_HEAD,
                size_bytes=len(text.encode()),
                loc=len(lines) + 1,
                declarations=declarations,
                links=[[len(declarations) - 1, 1, 0, "calls"]] if linked and index != 1 else [],
            )
        )
    catalog = from_files(
        "org",
        "source",
        dict(
            files=files, total=len(files), truncated=False, as_of=dict(status="fresh", commit=_HEAD)
        ),
        include_links=True,
    )
    assert catalog
    sources = catalog.with_sources(texts, expected_commit=_HEAD)
    assert sources
    return Assessment(query, sources, {files[1]["path"]: "dispatch"})


def _plan(request: Assessment) -> Comparison | None:
    questions = _questions(request.query)
    assert questions
    return plan(request, questions)


def _empty(request: Assessment, texts: dict[str, str]) -> bool:
    comparison = _plan(request)
    return not comparison or not suggest(request.sources, comparison, texts)


@pytest.mark.parametrize(
    ("texts", "expected"),
    [
        (_GO, (("packing.go", (4, 5, 12)), ("screen.go", (3, 4, 6)))),
        (_SCRIPT, (("packing.js", (4, 5, 7)), ("screen.js", (2, 3, 5)))),
    ],
)
def test_inspect_the_writer_before_the_short_consumer(
    texts: dict[str, str], expected: tuple[tuple[str, tuple[int, ...]], ...]
) -> None:
    request = _case(texts)
    assert not request.pair
    assert not _compare(request, request.matches, compound=True)[0]
    questions = _questions(request.query)
    assert questions and _supports_both(questions, list(request.sources._passage_docs))
    comparison = plan(request, questions)
    assert comparison and comparison.paths == tuple(path for path, _ in expected)
    assert suggest(request.sources, comparison, texts) == expected


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("dispatch(item)", "dispatch(parcel)"),
        ("submit(parcel Parcel)", "submit(parcel Parcel, prepare Builder)"),
        ("job.Postcode =", "job := makeJob(parcel.Zone)\n        job.Postcode ="),
        ("region :=", "delivery .Postcode = other\n    region :="),
        ("Postcode", "Postage"),
        ("item := prepare(parcel)", "prepare := other\n    item := prepare(parcel)"),
        ("return job", "if skip { return Label{} }\n    return job"),
        ("region :=", "delivery.Postcode, ok = defaults()\n    region :="),
        ("reject(delivery)", "goto end\n        reject(delivery)"),
        ("return job", "return defaults"),
        ("item := prepare(parcel)", "item := fallback(parcel)"),
        ("job.Postcode =", "backup.Postcode ="),
        ("job.Postcode =", "// job.Postcode ="),
        ("    return job", "    job = defaults\n    return job"),
        ("    return job", "    job.Postcode = alternate\n    return job"),
        ("delivery.Postcode", "delivery.PostCode"),
        ("delivery.Postcode", "other.Postcode"),
        ("region :=", "delivery = defaults\n    region :="),
        ("region :=", "delivery.Postcode = alternate\n    region :="),
        ("region :=", "backup := delivery.Postbox\n    region :="),
        ("restrictions[region]", "restrictions[other] // restrictions[region]"),
        ("if blocked", "if unrelated"),
        (
            "region := delivery.Postcode\n    blocked := restrictions[region]",
            "r := delivery.Postcode; blocked := region[r]",
        ),
        ("if blocked {", "if blocked = false; blocked {"),
        (
            "region :=",
            'if delivery.Postcode = other; delivery.Postcode == "" { return }\n    region :=',
        ),
        ("reject(delivery)", "ignore(delivery) // reject(delivery)"),
        ("reject(delivery)", "return\n        reject(delivery)"),
        ("reject(delivery)", "if debug { return }\n        reject(delivery)"),
        ("reject(delivery)", "if debug {\n            reject(delivery)\n        }"),
        ("reject(delivery)", 'log("reject(delivery)")'),
        ("job.Postcode = parcel.Zone", "job.Postcode = parcel.Zone // " + "é" * 50),
    ],
)
def test_require_the_same_field_and_an_operation_inside_the_guard(before: str, after: str) -> None:
    files = {path: text.replace(before, after) for path, text in _GO.items()}
    assert files != _GO
    assert _empty(_case(files), files)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("dispatch(job)", "dispatch(original)"),
        ("submit(parcel)", "submit(parcel, dispatch)"),
        ("submit(parcel)", "submit(parcel, {dispatch})"),
        ("const job = {}", "const job = {}\n    const {dispatch} = parcel"),
        ("job.postcode =", "const job = makeJob(parcel.zone)\n        job.postcode ="),
        ("const region =", "delete delivery.postcode\n    const region ="),
        ("const region =", 'delivery["postcode"] = other\n    const region ='),
        ("postcode", "postage"),
        ("postcode", "postmark"),
        ("dispatch(job)", "other.dispatch(job)"),
        ("dispatch(job)", "const dispatch = other\n    dispatch(job)"),
        ("job.postcode = parcel.zone", "job.postcode = parcel.zone\n        return"),
        ("job.postcode = parcel.zone", "job.postcode = parcel.zone\n        delete job.postcode"),
        (
            "job.postcode = parcel.zone",
            "job.postcode = parcel.zone\n        job.postcode += suffix",
        ),
        ("delivery.postcode", "defaults.postcode"),
        ("    dispatch(job)", "    dispatch(job)\n    dispatch(second)"),
        ("job.postcode = parcel.zone", "job.postcode = parcel.zone; job = other"),
        ("restrictions.has(region)", "false; audit(region)"),
        ("restrictions.has(region)", "false /* restrictions.has(region) */"),
        ("reject(delivery)", "return; reject(delivery)"),
        ("reject(delivery)", "const later = () => reject(delivery)"),
        ("reject(delivery)", "/*\n        reject(delivery)\n        */"),
        (
            "    if (blocked) {\n        reject(delivery)\n    }",
            "    if (blocked) {\n        return\n    }\n    reject(delivery)",
        ),
        (
            "        reject(delivery)",
            "        log(delivery)\n    }\n}\nexport function other() {\n    if (ready) {\n        reject(delivery)",
        ),
    ],
)
def test_withhold_unrelated_script_calls(before: str, after: str) -> None:
    files = {path: text.replace(before, after) for path, text in _SCRIPT.items()}
    assert files != _SCRIPT
    assert _empty(_case(files), files)


@pytest.mark.parametrize("path", list(_GO))
def test_need_current_declaration_spans_and_both_verified_texts(path: str) -> None:
    assert _empty(_case(_GO, stale=path), _GO)
    assert _empty(_case(_GO), {path: _GO[path]})


def test_require_a_unique_indexed_link() -> None:
    assert not _plan(_case(_GO, linked=False))
    other = "package shipping\nfunc retry(x Label) {\n    dispatch(x)\n}\n"
    assert not _plan(_case({**_GO, "retry.go": other}))
    request = replace(_case(_GO), preview={"screen.go": "unrelated"})
    assert not _plan(request)


@pytest.mark.parametrize("paths", [("packing.go",), ("screen.go", "packing.go")])
def test_leave_existing_comparisons_alone(paths: tuple[str, ...]) -> None:
    request = replace(_case(_GO), preview=dict.fromkeys(paths, ""))
    assert _compare(request, request.matches, compound=True)[0]
    assert not _plan(request)


@pytest.mark.parametrize("which", ["files", "source", "target"])
def test_rounding_noise_does_not_break_a_tie(which: str) -> None:
    request = _case(_GO)
    lead, caller = request.matches
    if which == "files":
        request.matches[1] = replace(caller, score=nextafter(lead.score, 0.0))
    else:
        i = int(which == "source")
        match = request.matches[i]
        tie = nextafter(max(match.windows.values()), 0.0)
        request.matches[i] = replace(match, windows={**match.windows, 3: tie})
    assert not _plan(request)


@pytest.mark.parametrize("tail", ["routing label", "postage", "postal code"])
def test_a_partial_raw_prefix_from_the_ranker_does_not_count(tail: str) -> None:
    request = _case(_GO, query=_REPORT.replace("post code", tail))
    assert _empty(request, _GO)


def test_a_method_call_stays_on_the_same_receiver() -> None:
    files = {
        "packing.go": _GO["packing.go"]
        .replace("func submit", "func (s *Store) submit")
        .replace("dispatch(item)", "s.dispatch(item)"),
        "screen.go": _GO["screen.go"].replace("func dispatch", "func (s *Store) dispatch"),
    }
    request = _case(files)
    comparison = _plan(request)
    assert comparison
    assert suggest(request.sources, comparison, files) == (
        ("packing.go", (4, 5, 12)),
        ("screen.go", (3, 4, 6)),
    )
    files["packing.go"] = files["packing.go"].replace("s.dispatch(item)", "other.dispatch(item)")
    assert _empty(_case(files), files)


def test_a_compound_question_with_a_supported_pair_keeps_it() -> None:
    query = "We see a blocked parcel. Where does intake inspect the express zone, and why does the carrier reject a blocked delivery?"
    request = _case(_GO, query=query)
    assert request.pair
    assert not _plan(request)


def test_other_grammars_do_not_inherit_braced_function_checks() -> None:
    texts = {p.replace(".js", ".ts"): text for p, text in _SCRIPT.items()}
    assert not _plan(_case(texts))


@pytest.mark.parametrize(
    ("start", "end", "symbol", "kind", "allowed"),
    [
        (1, 7, "dispatch", "function", True),
        (8, 10, "dispatch", "function", False),
        (1, 3, "", "other", True),
    ],
)
def test_a_declaration_preview_must_describe_the_actual_reader(
    start: int, end: int, symbol: str, kind: str, allowed: bool
) -> None:
    texts = _SCRIPT | {
        "screen.js": _SCRIPT["screen.js"] + "export function elsewhere() {\n    return true\n}\n"
    }
    request = replace(_case(texts), preview={"screen.js": symbol})
    lines = texts["screen.js"].splitlines()
    opening = dict(
        start_line=start,
        end_line=end,
        kind=kind,
        symbol=symbol,
        body="".join(f"{n}\t{lines[n - 1]}\n" for n in range(start, start + 3)),
    )
    assert bool(inspect(request, texts, {"screen.js": opening})) == allowed


@pytest.mark.parametrize(
    ("texts", "module"), [(_GO, "tree_sitter_go"), (_SCRIPT, "tree_sitter_javascript")]
)
def test_a_missing_grammar_leaves_the_preview_alone(
    texts: dict[str, str], module: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = _case(texts)
    monkeypatch.setitem(sys.modules, module, None)
    assert _empty(request, texts)


def test_length_guard_before_an_indexed_field_read() -> None:
    texts = _GO | {
        "screen.go": _GO["screen.go"].replace(
            "region := delivery.Postcode",
            "if len(delivery.Postcode) == 0 {\n        log(delivery.Postcode)\n        return\n    }\n    region := delivery.Postcode[0]",
        )
    }
    assert not _empty(_case(texts), texts)


def test_repeated_references_scan_one_statement_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    from loom import file_field_comparison as fields
    from loom.file_options import _rebound

    values = ", ".join(["delivery"] * 8)
    texts = _GO | {
        "screen.go": _GO["screen.go"].replace("region :=", f"log({values})\n    region :=")
    }
    request = _case(texts)
    spy = Mock(wraps=_rebound)
    monkeypatch.setattr(fields, "_rebound", spy)
    assert not _empty(request, texts)
    assert spy.call_count == 1


@pytest.mark.parametrize("texts", [_GO, _SCRIPT])
def test_an_early_return_does_not_identify_a_partial_field(texts: dict[str, str]) -> None:
    files = {
        p: s.replace("Postcode", "Postage")
        .replace("postcode", "postage")
        .replace("region :=", 'if delivery.Postage == "" { return }\n    region :=')
        .replace("const region =", "if (!delivery.postage) { return }\n    const region =")
        for p, s in texts.items()
    }
    assert _empty(_case(files), files)


@pytest.mark.parametrize("checked", [False, True])
def test_a_collection_named_for_a_scalar_does_not_confirm_its_meaning(checked: bool) -> None:
    texts = {
        p: s.replace("Postcode", "Postage").replace("restrictions[region]", "postages[region]")
        for p, s in _GO.items()
    }
    if checked:
        texts["screen.go"] = texts["screen.go"].replace(
            "region :=", 'if delivery.Postage == "" { return }\n    region :='
        )
    assert _empty(_case(texts), texts)


def test_an_abbreviated_lookup_key_needs_a_guarded_element_and_matching_collection() -> None:
    texts = {
        p: s.replace("Postcode", "Postmark")
        .replace("restrictions[region]", "postmarks[region]")
        .replace(
            "region := delivery.Postmark",
            'if delivery.Postmark == "" { return }\n    region := delivery.Postmark[0]',
        )
        for p, s in _GO.items()
    }
    query = _REPORT.replace("post code", "post identifier")
    assert not _empty(_case(texts, query=query), texts)
    for before, after in [
        ('if delivery.Postmark == "" { return }', ""),
        ("postmarks", "restrictions"),
    ]:
        other = texts | {"screen.go": texts["screen.go"].replace(before, after)}
        assert _empty(_case(other, query=query), other)


@pytest.mark.parametrize(
    "mode",
    [
        "paired",
        "header",
        "foreign",
        "missing",
        "free",
        "changed",
        "kind",
        "other",
        "field",
        "returned",
        "failure",
    ],
)
def test_only_checked_method_bindings_give_a_pair(
    mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {
        "packing.go": _GO["packing.go"]
        .replace("func submit", "func (s *Store) submit")
        .replace("dispatch(item)", "s.dispatch(item)"),
        "screen.go": _GO["screen.go"].replace("func dispatch", "func (s *Store) dispatch"),
    }
    if mode != "missing":
        files["screen.go"] += "type Store struct{}\n"
    if mode == "foreign":
        files["screen.go"] = files["screen.go"].replace("package shipping", "package returns")
    if mode == "free":
        files = dict(_GO)
    if mode == "header":
        files["packing.go"] = "//go:build production\n" + files["packing.go"]
    if mode == "returned":
        files["packing.go"] = files["packing.go"].replace("    item :=", "    return\n    item :=")
    if mode == "field":
        files["screen.go"] += "// The reader checks Postcode here.\n"
    request = _case(files)
    path = "screen.go"
    opening = dict(
        path=path,
        start_line=2,
        end_line=8,
        symbol="dispatch",
        kind="function",
        via="both",
        body="".join(f"{n}\t{files[path].splitlines()[n - 1]}\n" for n in range(2, 5)),
        granularity="preview",
        elided=False,
        next=f"code.read expected_commit={_HEAD}",
    )
    if mode == "kind":
        opening["kind"] = "class"
    if mode in ("other", "field"):
        n = len(files[path].splitlines())
        opening.update(
            kind="other",
            symbol="",
            start_line=n,
            end_line=n,
            body=f"{n}\t{files[path].splitlines()[-1]}\n",
        )
    choice = FileSelection(
        None,
        None,
        dict(as_of=dict(status="fresh", commit=_HEAD), retrieval_risk="low", results=[opening]),
        (),
        _namespace="source",
        _request=("org", _digest(_REPORT)),
    )
    if mode == "failure":
        monkeypatch.setattr("loom.file_field_comparison.go_loader", Mock(side_effect=ValueError()))
    if mode == "changed":
        files["packing.go"] += "\n"
    lines = choice.candidate_lines(
        _REPORT, sources=request.sources, texts=files, expected_commit=_HEAD
    )
    pair, excerpts = choice.inspect_preview(
        _REPORT, sources=request.sources, texts=files, expected_commit=_HEAD
    )
    assert choice.linked_pair(_REPORT, sources=request.sources, expected_commit=_HEAD) is None
    if mode in ("paired", "field"):
        assert pair == LinkedPair("packing.go", "screen.go", "indexed_call") and not excerpts
        assert lines == (("packing.go", (4, 5, 12)), ("screen.go", (3, 4, 6)))
    elif mode == "returned":
        assert pair is None and lines == excerpts
    elif mode == "changed":
        assert pair is None and not lines and not excerpts
    else:
        assert pair is None and lines and lines == excerpts
