"""Match a behavior report to an executable branch in the live search results."""

from __future__ import annotations

from typing import Any
from unittest.mock import Mock

import pytest
from loom.file_catalog import FileCatalog, from_files

_REV = "c" * 40
_QUERY = (
    "A courier reports a damaged parcel. "
    "Where does the dispatcher reroute deliveries to the backup carrier?"
)
_SOURCE = """\
def reroute_parcel(dispatcher, parcel):
    if parcel.damaged and dispatcher.backup_carrier:
        return dispatcher.reroute(parcel)
    return parcel
"""
_OTHER = """\
def explain_route():
    # If a parcel is damaged the dispatcher can pick a backup carrier.
    return "dispatcher.backup_carrier; reroute_parcel"
"""


def _fixture(
    source: str = _SOURCE,
    *,
    rival: bool = False,
    bad_span: bool = False,
    tier: str = "treesitter",
    extra: dict[str, str] | None = None,
) -> tuple[FileCatalog, dict[str, str], dict[str, Any]]:
    texts = {"lib/help.py": _OTHER, "lib/jobs.py": source}
    if rival:
        texts["lib/alternate.py"] = _SOURCE
    texts.update(extra or {})
    files, results = [], []
    for path, text in texts.items():
        name = text.partition("(")[0].split()[-1]
        first = 2 if text.startswith("class ") else 1
        symbol = path[:-3].replace("/", ".") + "::" + name
        row = {
            "name": name,
            "qualified_name": symbol,
            "tier": tier,
            "kind": "function",
            "start_line": first,
            "end_line": len(text.splitlines()) - int(bad_span),
        }
        decls = [row]
        if first == 2:
            owner = text.split()[1].rstrip(":")
            qualified = path[:-3].replace("/", ".") + "::" + owner
            row["qualified_name"] = qualified + "::" + name
            decls.insert(
                0,
                dict(
                    row,
                    kind="class",
                    name=owner,
                    start_line=1,
                    qualified_name=qualified,
                ),
            )
        files.append(
            {
                "path": path,
                "indexed_commit": _REV,
                "loc": text.count("\n") + 1,
                "size_bytes": len(text.encode()),
                "declarations": decls,
            }
        )
        if path in ("lib/help.py", "lib/jobs.py"):
            results.append(
                {
                    "namespace": "code-demo",
                    "path": path,
                    "symbol": symbol,
                    "via": "both",
                    "granularity": "preview",
                    "elided": False,
                    "body": "1\t" + text.splitlines()[0] + "\n",
                    "kind": "function",
                    "start_line": 1,
                    "end_line": 1,
                    "next": "code.read expected_commit=" + _REV,
                }
            )
    fresh = {"status": "fresh", "commit": _REV}
    catalog = from_files(
        "org",
        "code-demo",
        {
            "as_of": fresh,
            "files": files,
            "total": len(files),
            "truncated": False,
        },
        extension="" if extra else ".py",
    )
    assert catalog
    return catalog, texts, {"as_of": dict(fresh), "retrieval_risk": "low", "results": results}


async def _resolve(
    fixture: tuple[FileCatalog, dict[str, str], dict[str, Any]],
    query: str = _QUERY,
    *,
    org: str = "org",
    namespace: str = "code-demo",
    reads: int | None = None,
) -> tuple[str, ...]:
    catalog, texts, preview = fixture
    read = Mock(return_value=texts)
    deferred = catalog.defer_sources(read, expected_commit=_REV)
    eager = catalog.with_sources(texts, expected_commit=_REV)
    assert deferred and eager
    exact = eager._check_preview(query, org, namespace, preview)
    for _ in range(2):
        assert await deferred._check_preview(query, org, namespace, preview) == exact
    if reads is not None:
        assert read.call_count == reads
    return exact


async def test_one_branch_can_outrank_a_description_in_the_preview():
    assert await _resolve(_fixture(), reads=1) == ("lib/jobs.py",)
    condition = _QUERY.replace(
        "reports a damaged parcel", "reports trouble when a parcel is damaged"
    )
    assert await _resolve(_fixture(), condition, reads=1) == ("lib/jobs.py",)


@pytest.mark.parametrize(
    "query",
    [
        "Please find the dispatcher. Where does it reroute the damaged parcel to a backup carrier?",
        _QUERY + " Where is the caller?",
        _QUERY.replace("Where", "Where in the tests"),
        _QUERY.replace("dispatcher", "other.Dispatcher"),
        _QUERY.replace("reroute", "not reroute"),
        _QUERY.replace("backup carrier", "backup carrier and where is the label"),
        _QUERY[:-1] + ", and when does the refund arrive?",
        _QUERY[:-1] + " and when exactly does the refund arrive?",
        _QUERY[:-1] + " and when’s the refund approved?",
        _QUERY[:-1] + " and when?",
        _QUERY[:-1] + ", when exactly?",
        _QUERY[:-1] + " and when can the courier collect it?",
        _QUERY[:-1] + " and When  Is the refund approved?",
        _QUERY[:-1] + " and when has the depot been notified?",
        _QUERY.replace("backup carrier", "backup carrier, excluding jobs"),
        _QUERY.replace("A courier", "Which courier").replace("parcel.", "parcel?"),
        _QUERY.replace("A courier reports a damaged parcel.", ""),
    ],
)
async def test_multiple_or_unsupported_requests_do_not_open_source(query):
    assert not await _resolve(_fixture(), query, reads=0)


@pytest.mark.parametrize("change", ["stale", "low", "partial", "via", "other", "org", "namespace"])
async def test_preview_must_agree_before_reading_source(change):
    fixture = _fixture()
    preview = fixture[-1]
    if change == "stale":
        preview["as_of"]["commit"] = "b" * 40
    elif change == "low":
        preview["retrieval_risk"] = "high"
    elif change == "partial":
        preview["partial"] = True
    elif change == "via":
        preview["results"][1]["via"] = "lexical"
    elif change == "other":
        preview["results"][1]["path"] = "lib/else.py"
    assert not await _resolve(
        fixture,
        org="other" if change == "org" else "org",
        namespace="other" if change == "namespace" else "code-demo",
        reads=0,
    )


async def test_a_competing_operation_outside_the_preview_blocks_the_choice():
    assert not await _resolve(_fixture(rival=True))
    assert not await _resolve(_fixture(bad_span=True))


@pytest.mark.parametrize(
    "guard",
    [
        "if parcel.ready:",
        "if 'parcel.damaged' and 'dispatcher.backup_carrier':",
        "if active:  # parcel.damaged and dispatcher.backup_carrier",
    ],
)
async def test_the_condition_needs_evidence_in_code(guard):
    source = _SOURCE.replace("if parcel.damaged and dispatcher.backup_carrier:", guard)
    assert not await _resolve(_fixture(source))


async def test_compiler_and_syntax_declarations_need_identical_local_evidence():
    assert await _resolve(_fixture(tier="scip")) == ("lib/jobs.py",)
    assert not await _resolve(_fixture(tier="scip", bad_span=True))


@pytest.mark.parametrize("name", ["unsupported", "mixed", "big"])
async def test_unsupported_checkout_does_not_invoke_supplier(name, monkeypatch):
    from loom import file_behaviors as behavior

    if name == "unsupported":
        monkeypatch.setattr(behavior, "_parser", lambda *_: None)
        assert not await _resolve(_fixture(), reads=0)
        return
    if name == "mixed":
        extra = {"lib/foreign.go": "package lib\nfunc helper() {}\n"}
    else:
        extra = {f"lib/extra{i}.py": f"def pad{i}(): pass\n#" + " " * 220000 for i in range(5)}
    catalog, _, preview = _fixture(extra=extra)
    read = Mock(side_effect=AssertionError("unexpected source read"))
    lazy = catalog.defer_sources(read, expected_commit=_REV)
    assert lazy
    assert not await lazy._check_preview(_QUERY, "org", "code-demo", preview)
    read.assert_not_called()


@pytest.mark.parametrize("unlisted", ["asset", "code"])
async def test_a_third_data_file_is_not_a_source_candidate(unlisted):
    fixture = _fixture()
    results = fixture[-1]["results"]
    results.append(
        dict(
            results[0],
            path="data/example.json",
            kind="other" if unlisted == "asset" else "function",
            symbol="",
        )
    )
    if unlisted == "asset":
        assert await _resolve(fixture) == ("lib/jobs.py",)
    else:
        assert not await _resolve(fixture, reads=0)


async def test_equality_needs_a_comparison_inside_the_special_method():
    source = """
class ReceiptBook:
    def __eq__(self, other):
        if isinstance(other, ReceiptBook):
            return self.records == other.records
        return False
""".lstrip()
    query = (
        "Two receipt books compare equal even with different covers. "
        "Where does equality decide whether the records matter?"
    )
    assert await _resolve(_fixture(source), query) == ("lib/jobs.py",)
    for bad in (source.replace(" == ", " != "), source.replace("__eq__", "display")):
        assert not await _resolve(_fixture(bad), query)


@pytest.mark.parametrize(
    "extension,template,signature",
    [
        (
            ".go",
            "package lib\nfunc rerouteParcel(parcel Order) int { if parcel.damaged && parcel.backupCarrier { return 5 }; return 0 }\n",
            "lib::rerouteParcel",
        ),
        (
            ".ts",
            "export function rerouteParcel(parcel: Order) { if (parcel.damaged && parcel.backupCarrier) { return 5 } return 0 }\n",
            "lib.jobs::rerouteParcel",
        ),
        (
            ".java",
            "class Jobs {\nint rerouteParcel(Order parcel) { if (parcel.damaged && parcel.backupCarrier) { return 5; } return 0; }\n}\n",
            "lib.jobs::Jobs.rerouteParcel",
        ),
    ],
)
async def test_the_branch_uses_the_local_grammar(extension, template, signature):
    _, _, preview = _fixture()
    files = []
    texts = {}
    for index, row in enumerate(preview["results"]):
        path = row["path"][:-3] + extension
        source = (
            template
            if index
            else template.replace("rerouteParcel", "explain")
            .replace("backupCarrier", "ready")
            .replace("damaged", "waiting")
        )
        symbol = signature if index else signature.replace("rerouteParcel", "explain")
        line = next(i for i, s in enumerate(source.splitlines(), 1) if "if " in s)
        texts[path] = source
        row.update(
            path=path,
            symbol=symbol,
            body=f"{line}\t{source.splitlines()[line - 1]}\n",
            start_line=line,
            end_line=line,
        )
        files.append(
            dict(
                path=path,
                loc=source.count("\n") + 1,
                indexed_commit=_REV,
                size_bytes=len(source.encode()),
                declarations=[
                    dict(
                        name="rerouteParcel" if index else "explain",
                        qualified_name=symbol,
                        kind="function",
                        tier="treesitter",
                        start_line=line,
                        end_line=line,
                    )
                ],
            )
        )
    catalog = from_files(
        "org",
        "code-demo",
        dict(files=files, total=2, truncated=False, as_of=preview["as_of"]),
        extension=extension,
    )
    assert catalog
    assert await _resolve((catalog, texts, preview)) == ("lib/jobs" + extension,)


@pytest.mark.parametrize(
    "source, expected",
    [
        (
            _SOURCE.replace("reroute_parcel", "process_item").replace(
                "dispatcher.reroute(", "dispatcher.reroute_parcel("
            ),
            ("lib/jobs.py",),
        ),
        (
            "def build_callbacks():\n"
            "    def damaged_parcel(parcel):\n"
            "        return parcel.damaged\n"
            "    def backup_carrier(dispatcher):\n"
            "        if dispatcher.backup_carrier:\n"
            "            return dispatcher\n"
            "    return damaged_parcel, backup_carrier\n",
            (),
        ),
        (
            "def process_item(item: DamagedParcel):\n"
            "    if dispatcher.backup_carrier:\n"
            "        return 5\n"
            "    return 0\n",
            (),
        ),
        (
            "def process_item(item):\n"
            "    label: DamagedParcel = item\n"
            "    if dispatcher.backup_carrier:\n"
            "        return 5\n"
            "    return 0\n",
            (),
        ),
    ],
)
async def test_live_suggestion_needs_one_executable_body(source, expected):
    from unittest.mock import AsyncMock

    from loom.code import CodeClient

    catalog, texts, preview = _fixture(
        source, extra={"lib/events.py": "def damaged_parcel(): pass\n"}
    )
    client = CodeClient(Mock(org="org", transport=Mock(post=AsyncMock(return_value=preview))))
    assert not (await client.file_selection(_QUERY, namespace="code-demo")).shortlist
    local = catalog.defer_sources(Mock(return_value=texts), expected_commit=_REV)
    assert local
    result = await client.file_selection(_QUERY, namespace="code-demo", sources=local)
    assert result.shortlist == expected


async def test_unrelated_callback_report_does_not_read_an_ordinary_module():
    query = (
        "A callback still runs when its registration is removed. "
        "Where does the queue isolate active handlers during a flush?"
    )
    source = (
        "def flush(handlers):\n"
        "    if handlers.active_handlers and queue.enabled:\n"
        "        return log_removed_callback(handlers)\n"
    )
    assert not await _resolve(_fixture(source), query, reads=0)


def test_branch_analysis_skips_files_and_methods_without_conditionals(monkeypatch):
    from loom import file_behaviors

    from tests.unit.test_sdk_file_handoffs import _catalog

    parser = Mock(wraps=file_behaviors._parser(".py"))
    monkeypatch.setattr(file_behaviors, "_parser", lambda _: parser)
    inspect_branch = Mock(wraps=file_behaviors._branch)
    monkeypatch.setattr(file_behaviors, "_branch", inspect_branch)
    sources = {
        "lib/help.py": _OTHER,
        "lib/jobs.py": "def ship(): return 7\n" + _SOURCE,
        "lib/read.py": "def scan(): return 9\n# if required\n",
    }
    catalog = _catalog(sources, links=())
    local = catalog.with_sources(sources, expected_commit=catalog.commit)
    assert local and len(local._branches.preview) == 1
    assert _OTHER.encode() not in [call.args[0] for call in parser.parse.call_args_list]
    assert [call.args[2] for call in inspect_branch.call_args_list] == ["reroute_parcel"]
