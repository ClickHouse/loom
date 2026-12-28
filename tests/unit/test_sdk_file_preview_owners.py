"""Match two explicitly requested owners against independently ranked methods."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from loom.code import CodeClient
from loom.file_catalog import FileCatalog, from_files

_PIN = "d" * 40
_ONE, _TWO = "src/east.py", "src/west.py"
_ASK = "Where does Ticket store the receipt and where does Account load the balance?"
_FILES = {
    _ONE: """class Ticket:
    def store_receipt(self, receipt):
        return self.data.put(receipt)
""",
    _TWO: """class Account:
    def load_balance(self, record):
        return record.read()
""",
    "src/other.py": """class Mailbox:
    def route(self):
        return self.hub()
""",
}


def _evidence(sources: dict[str, str] = _FILES) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    files: list[dict[str, Any]] = []
    matches: list[dict[str, Any]] = []
    for path, code in sources.items():
        head, *body = code.splitlines()
        cls = head.split()[1][:-1]
        member = body[0].split()[1].partition("(")[0]
        owner = path[:-3].replace("/", ".") + "::" + cls
        target = owner + "::" + member
        spans = [
            dict(
                name=name,
                qualified_name=qualified,
                kind=kind,
                start_line=start,
                end_line=len(body) + 1,
                tier="treesitter",
            )
            for name, qualified, kind, start in (
                (cls, owner, "class", 1),
                (member, target, "function", 2),
            )
        ]
        files.append(
            dict(
                path=path,
                loc=code.count("\n") + 1,
                size_bytes=len(code.encode()),
                indexed_commit=_PIN,
                declarations=spans,
            )
        )
        matches.append(
            dict(
                path=path,
                kind="function",
                symbol=target,
                start_line=2,
                end_line=len(body) + 1,
                namespace="code-a",
                via="both",
                body="".join(f"{index}\t{line}\n" for index, line in enumerate(body[:3], 2)),
                granularity="preview",
                elided=False,
                next="code.read expected_commit=" + _PIN,
            )
        )
    return files, {
        "retrieval_risk": "low",
        "as_of": {"status": "fresh", "commit": _PIN},
        "results": matches[::-1],
    }


def _catalog(rows: list[dict[str, Any]], *, path_prefix: str = "") -> FileCatalog:
    obj = from_files(
        "org",
        "code-a",
        {
            "files": rows,
            "total": len(rows),
            "truncated": False,
            "as_of": {"commit": _PIN, "status": "fresh", "stale": False},
        },
        path_prefix=path_prefix,
    )
    assert obj is not None
    return obj


@pytest.mark.parametrize("defer", [True, False])
@pytest.mark.parametrize(
    "query",
    [
        _ASK,
        "Find where Ticket stores the receipt, and where Account loads the balance.",
        "Which method in Ticket stores the receipt and which method in Account loads the balance?",
        "Where does Ticket store the receipt? Where does Account load the balance?",
    ],
)
async def test_members_need_no_new_requests_or_checkout(query: str, defer: bool) -> None:
    files, preview = _evidence()
    cat = _catalog(files)
    reader = Mock(side_effect=AssertionError)
    local = (
        cat.defer_sources(reader, expected_commit=_PIN)
        if defer
        else cat.with_sources(_FILES, expected_commit=_PIN)
    )
    assert local
    agent = Mock(org="org")
    post = agent.transport.post = AsyncMock(return_value=preview)
    choice = await CodeClient(agent).file_selection(query, namespace="code-a", sources=local)
    assert choice.preview is preview
    assert choice.shortlist == (_TWO, _ONE)
    reader.assert_not_called()
    post.assert_awaited_once()
    assert post.await_args is not None
    assert post.await_args.args[0] == "/v1/code.search"


@pytest.mark.parametrize(
    "query",
    [
        _ASK.replace("Account", "Ticket"),
        _ASK.replace("Ticket", "Other"),
        _ASK.replace("Ticket", "ticket"),
        _ASK.replace("load the balance", "print a statement"),
        _ASK.replace("load the balance", "charge the receipt"),
        _ASK.replace("load the balance", "balance the load"),
        "I see where Ticket stores the receipt. Where does Account load the balance?",
        "Where does Ticket store the receipt? The method in Account loads the balance.",
        "Which field in Ticket stores the receipt and which field in Account loads the balance?",
        _ASK.replace("store the receipt", "process the invoice"),
        _ASK.replace("store the receipt", "store the receipt AND get the file"),
        _ASK.replace("where does Account", "which caller of Account will"),
        _ASK.replace("load", "never load"),
        _ASK.replace("load", "avoid calling"),
        _ASK.replace("the balance", "the balance without a record"),
        _ASK + " List the callers.",
        _ASK.replace("the balance", "the balance and where does Mailbox send it"),
        _ASK.replace("the balance", "the balance or issue the refund"),
        _ASK.replace("the balance", "the balance in the tests"),
        "Ticket stores the receipt. Where does Account load the balance?",
        "With Ticket storing the receipt, where does Account load the balance?",
        "Which files call Ticket to store the receipt and Account to load the balance?",
        "Find the tests that show where Ticket stores the receipt and where Account loads the balance.",
    ],
)
def test_other_targets_and_reports_do_not_establish_a_pair(query: str) -> None:
    rows, preview = _evidence()
    local = _catalog(rows).with_sources(_FILES, expected_commit=_PIN)
    assert local
    assert not local._check_preview(query, "org", "code-a", preview)


@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize(
    "problem",
    [
        "via",
        "kind",
        "foreign",
        "symbol",
        "source",
        "start",
        "end",
        "duplicate",
        "unlisted",
        "owner",
        "method",
        "outside",
        "missing",
        "abstract",
        "stub",
        "header",
        "malformed",
        "comment",
    ],
)
def test_each_method_requires_a_real_opening_and_exact_catalog_match(
    index: int, problem: str
) -> None:
    rows, preview = _evidence()
    target = preview["results"][-1 - index]
    declarations = rows[index]["declarations"]
    header = target["body"].splitlines()[0] + "\n"
    name = declarations[1]["name"]
    if problem == "via":
        target["via"] = "symbol"
    elif problem == "kind":
        target["kind"] = "class_skeleton"
    elif problem == "foreign":
        target["namespace"] = "code-b"
    elif problem == "symbol":
        target["symbol"] = "src.foreign::Other::" + name
    elif problem == "source":
        target["body"] = target["body"].replace(name, "unrelated")
    elif problem == "start":
        target["start_line"] = 1
    elif problem == "end":
        target["end_line"] += 1
    elif problem == "duplicate":
        declarations.append(declarations[0].copy())
    elif problem == "unlisted":
        declarations.pop()
    elif problem == "owner":
        declarations[0]["qualified_name"] = "src.another::" + declarations[0]["name"]
    elif problem == "method":
        declarations[1]["qualified_name"] = "src.another::" + name
    elif problem == "outside":
        declarations[0]["end_line"] = 2
    elif problem == "missing":
        preview["results"].remove(target)
    elif problem == "abstract":
        target["body"] = "2\t    @abstractmethod\n" + header.replace("2\t", "3\t")
    elif problem == "header":
        target["body"] = header
    elif problem == "malformed":
        target["body"] = header + "3\t        return )\n"
    elif problem == "stub":
        target["body"] = header + "3\t        pass\n"
    else:
        target["body"] = header + "3\t        # documentation only\n"
    local = _catalog(rows).with_sources(_FILES, expected_commit=_PIN)
    assert local
    assert not local._check_preview(_ASK, "org", "code-a", preview)


@pytest.mark.parametrize(
    "condition", ["org", "namespace", "commit", "stale", "partial", "degraded", "risk"]
)
def test_scope_and_freshness_are_required(condition: str) -> None:
    files, preview = _evidence()
    local = _catalog(files).with_sources(_FILES, expected_commit=_PIN)
    assert local
    if condition == "commit":
        preview["as_of"]["commit"] = "e" * 40
        for row in preview["results"]:
            row["next"] = "code.read expected_commit=" + "e" * 40
    if condition == "stale":
        preview["as_of"]["stale"] = True
    if condition in ("partial", "degraded"):
        preview[condition] = True
    if condition == "risk":
        preview["retrieval_risk"] = "high"
    assert not local._check_preview(
        _ASK,
        "elsewhere" if condition == "org" else "org",
        "code-b" if condition == "namespace" else "code-a",
        preview,
    )


_PARTIAL = {
    _ONE: """class Ticket:
    def store(
        self,
        value,
    ):
        if value.ready:
            return self.data.save(value.receipt)
""",
    _TWO: """class Account:
    def load(self, key):
        if key.ready:
            return self.data.read(key.balance)
""",
    "src/other.py": _FILES["src/other.py"],
}


@pytest.mark.parametrize("defer", [False, True])
async def test_a_short_signature_can_be_confirmed_at_the_same_method(defer: bool) -> None:
    rows, preview = _evidence(_PARTIAL)
    catalog = _catalog(rows)
    reader = Mock(return_value=_PARTIAL)
    local = (
        catalog.defer_sources(reader, expected_commit=_PIN)
        if defer
        else catalog.with_sources(_PARTIAL, expected_commit=_PIN)
    )
    assert local
    agent = Mock(org="org")
    agent.transport.post = AsyncMock(return_value=preview)
    for _ in range(2):
        result = await CodeClient(agent).file_selection(_ASK, namespace="code-a", sources=local)
        assert result.shortlist == (_TWO, _ONE)
    if defer:
        reader.assert_called_once_with(_PIN, catalog.source_paths)


@pytest.mark.parametrize(
    "code",
    [
        "return self.data.save(value.total) # value.receipt",
        "return self.data.save('receipt')",
        "def inner(): return value.receipt",
        "return value.total\n\n    def next(self, value):\n        if value.ready:\n            return value.receipt",
    ],
)
def test_another_method_or_comment_cannot_complete_the_match(code: str) -> None:
    files = dict(_PARTIAL)
    files[_ONE] = files[_ONE].replace("return self.data.save(value.receipt)", code)
    rows, preview = _evidence(files)
    if "def next" in code:
        part = files[_ONE].split("    def next")[0].rstrip()
        end = len(part.splitlines())
        rows[0]["declarations"][1]["end_line"] = end
        preview["results"][-1]["end_line"] = end
        rows[0]["declarations"].append(
            dict(
                name="next",
                qualified_name="src.east::Ticket::next",
                start_line=end + 2,
                end_line=len(files[_ONE].splitlines()),
                tier="treesitter",
                kind="function",
            )
        )
    local = _catalog(rows).with_sources(files, expected_commit=_PIN)
    assert local
    assert not local._check_preview(_ASK, "org", "code-a", preview)


@pytest.mark.parametrize(
    "wrong",
    [
        "Where does Ticket look up the account and where does Account load the balance?",
        "Where does Ticket store the receipt and where does Account load the balance for Mailbox?",
        "Where does Ticket store the receipt and where does Account load the balance plus an invoice?",
    ],
)
async def test_unsupported_live_pair_does_not_request_source(wrong: str) -> None:
    rows, preview = _evidence(_PARTIAL)
    reader = Mock(side_effect=AssertionError)
    local = _catalog(rows).defer_sources(reader, expected_commit=_PIN)
    assert local
    assert not await local._check_preview(wrong, "org", "code-a", preview)
    reader.assert_not_called()


@pytest.mark.parametrize("defer", [False, True])
async def test_one_matching_filename_cannot_hide_another_requested_owner(defer: bool) -> None:
    query = "Find the method in Ticket that stores the receipt and the method in Account that loads the balance."
    same = "src/ticket.py"
    data = {same if path == _ONE else path: text for path, text in _FILES.items()}
    files, preview = _evidence(data)
    preview["results"].reverse()
    catalog = _catalog(files)
    assert not catalog.shortlist(query, expected_commit=_PIN)
    reader = Mock(side_effect=AssertionError)
    local = (
        catalog.defer_sources(reader, expected_commit=_PIN)
        if defer
        else catalog.with_sources(data, expected_commit=_PIN)
    )
    assert local
    assert not local.shortlist(query, expected_commit=_PIN)
    agent = Mock(org="org")
    agent.transport.post = AsyncMock(return_value=preview)
    result = await CodeClient(agent).file_selection(query, namespace="code-a", sources=local)
    assert result.shortlist == (same, _TWO)
    reader.assert_not_called()


@pytest.mark.parametrize("first", [True, False])
async def test_shortlist_retains_live_order_when_both_local_checks_agree(first: bool) -> None:
    files, preview = _evidence()
    preview["results"] = preview["results"][1:]
    if first:
        preview["results"].reverse()
    local = _catalog(files).with_sources(_FILES, expected_commit=_PIN)
    assert local
    agent = Mock(org="org")
    agent.transport.post = AsyncMock(return_value=preview)
    result = await CodeClient(agent).file_selection(_ASK, namespace="code-a", sources=local)
    assert result.shortlist == ((_ONE, _TWO) if first else (_TWO, _ONE))


@pytest.mark.parametrize(
    "object_", ["load the invoice by key", "load invoice data", "balance the load"]
)
def test_a_matching_parameter_or_attribute_cannot_replace_the_object(object_: str) -> None:
    rows, preview = _evidence(_PARTIAL)
    local = _catalog(rows).with_sources(_PARTIAL, expected_commit=_PIN)
    assert local
    assert not local._check_preview(
        _ASK.replace("load the balance", object_), "org", "code-a", preview
    )


def test_method_identity_requires_more_than_the_same_start_and_end() -> None:
    sources = dict(_PARTIAL)
    sources[_ONE] = sources[_ONE].replace("store(", "keep(").replace(".save(", ".store(")
    rows, preview = _evidence(sources)
    other = rows[0]["declarations"][1]
    rows[0]["declarations"].append(
        dict(other, name="store", qualified_name="src.east::Ticket::store")
    )
    row = preview["results"][-1]
    row["symbol"] = "src.east::Ticket::store"
    row["body"] = row["body"].replace("keep(", "store(")
    local = _catalog(rows).with_sources(sources, expected_commit=_PIN)
    assert local
    assert not local._check_preview(_ASK, "org", "code-a", preview)


@pytest.mark.parametrize(
    "body",
    [
        "2\t    @abstractmethod\n3\t    def store(self):\n",
        "2\t    def store(self):\n3\t        pass\n",
        "2\t    def store(self):\n3\t        raise NotImplementedError()\n",
    ],
)
async def test_a_partial_stub_cannot_trigger_a_source_read(body: str) -> None:
    rows, preview = _evidence(_PARTIAL)
    preview["results"][-1]["body"] = body
    reader = Mock(side_effect=AssertionError)
    local = _catalog(rows).defer_sources(reader, expected_commit=_PIN)
    assert local
    assert not await local._check_preview(_ASK, "org", "code-a", preview)
    reader.assert_not_called()


@pytest.mark.parametrize("suffix", ["", "  # if approved", " or 'if'"])
async def test_short_names_without_a_branch_do_not_trigger_a_source_read(suffix: str) -> None:
    sources = dict(_FILES)
    sources[_ONE] = sources[_ONE].replace("store_receipt(", "store(")
    sources[_ONE] = sources[_ONE].replace("put(receipt)", "put(receipt)" + suffix)
    if not suffix:
        sources[_TWO] = (
            sources[_TWO]
            .replace("load_balance(", "load(")
            .replace("record.read()", "record.balance")
        )
    rows, preview = _evidence(sources)
    reader = Mock(side_effect=AssertionError)
    local = _catalog(rows).defer_sources(reader, expected_commit=_PIN)
    assert local
    assert not await local._check_preview(_ASK, "org", "code-a", preview)
    reader.assert_not_called()


def test_two_explicit_catalog_owners_keep_their_paths() -> None:
    data = {
        k: v.replace("Ticket", "TicketLog").replace("Account", "AccountData")
        for k, v in _FILES.items()
    }
    catalog = _catalog(_evidence(data)[0])
    query = _ASK.replace("Ticket", "TicketLog").replace("Account", "AccountData")
    assert catalog.shortlist(query, expected_commit=_PIN) == (_ONE, _TWO)


@pytest.mark.parametrize("ambiguous", [False, True])
def test_descriptions_must_rank_each_action_first_without_the_class_name(ambiguous: bool) -> None:
    data = dict(_PARTIAL)
    data[_ONE] = (
        data[_ONE].replace("store(", "store_receipt(").replace("value.receipt", "value.number")
    )
    data[_TWO] = data[_TWO].replace("load(", "load_balance(").replace("key.balance", "key.total")
    if ambiguous:
        data["src/other.py"] = data[_ONE].replace("Ticket", "Backup")
    query = (
        "Payments have been delayed. Where does Ticket persist the receipt number "
        "and which method in Account retrieves the balance total?"
    )
    rows, preview = _evidence(data)
    local = _catalog(rows).with_sources(data, expected_commit=_PIN)
    assert local
    expected = () if ambiguous else (_TWO, _ONE)
    assert local._check_preview(query, "org", "code-a", preview) == expected


@pytest.mark.parametrize("defer", [False, True])
@pytest.mark.parametrize("kind", ["absent", "class", "class_skeleton"])
async def test_a_partial_result_cannot_overrule_two_known_classes(defer: bool, kind: str) -> None:
    query = "Find the method in Ticket that stores the receipt and the method in Account that loads the balance."
    path = "src/ticket.py"
    data = {path if key == _ONE else key: text for key, text in _FILES.items()}
    files, preview = _evidence(data)
    preview["results"].reverse()
    if kind == "absent":
        preview["results"].pop(1)
    else:
        preview["results"][1].update(
            kind=kind, symbol="src.west::Account", start_line=1, body="1\tclass Account:\n"
        )
    catalog = _catalog(files)
    reader = Mock(side_effect=AssertionError)
    local = (
        catalog.defer_sources(reader, expected_commit=_PIN)
        if defer
        else catalog.with_sources(data, expected_commit=_PIN)
    )
    assert local
    agent = Mock(org="org")
    agent.transport.post = AsyncMock(return_value=preview)
    client = CodeClient(agent)
    result = await client.file_selection(query, namespace="code-a", sources=local)
    assert not result.shortlist
    if kind != "absent":
        bare = await client.file_selection(query, namespace="code-a")
        assert not bare.shortlist
    else:
        agent.org = "other"
        other = await client.file_selection(query, namespace="code-a", sources=local)
        assert other.shortlist == (path,)
    reader.assert_not_called()


@pytest.mark.parametrize("problem", ["malformed", "stub", "reversed", "other", "invoice"])
async def test_ranking_the_two_methods_first_cannot_replace_either_check(problem: str) -> None:
    data = _PARTIAL if problem == "invoice" else _FILES
    rows, preview = _evidence(data)
    preview["results"].pop(0)
    query = _ASK
    if problem in ("malformed", "stub"):
        statement = "return )" if problem == "malformed" else "pass"
        row = preview["results"][0]
        row["body"] = row["body"].splitlines()[0] + "\n3\t        " + statement + "\n"
    else:
        text = {
            "reversed": "balance the load",
            "other": "charge balance",
            "invoice": "load an invoice via key",
        }[problem]
        query = _ASK.replace("load the balance", text)
    local = _catalog(rows).with_sources(data, expected_commit=_PIN)
    assert local
    agent = Mock(org="org")
    agent.transport.post = AsyncMock(return_value=preview)
    choice = await CodeClient(agent).file_selection(query, namespace="code-a", sources=local)
    assert not choice.shortlist


@pytest.mark.parametrize("defer", [False, True])
async def test_exact_names_in_an_incomplete_preview_still_require_local_confirmation(
    defer: bool,
) -> None:
    data = {
        k: code.replace("store(", "store_receipt(").replace("load(", "load_balance(")
        for k, code in _PARTIAL.items()
    }
    rows, preview = _evidence(data)
    preview["results"].pop(0)
    catalog = _catalog(rows)
    reader = Mock(return_value=data)
    local = (
        catalog.defer_sources(reader, expected_commit=_PIN)
        if defer
        else catalog.with_sources(data, expected_commit=_PIN)
    )
    assert local
    agent = Mock(org="org")
    agent.transport.post = AsyncMock(return_value=preview)
    result = await CodeClient(agent).file_selection(_ASK, namespace="code-a", sources=local)
    assert result.shortlist == (_TWO, _ONE)
    if defer:
        reader.assert_called_once_with(_PIN, catalog.source_paths)


@pytest.mark.parametrize("defer", [False, True])
async def test_named_files_do_not_override_a_visible_stub(defer: bool) -> None:
    data = {
        k: v.replace("Ticket", "TicketLog")
        .replace("Account", "AccountData")
        .replace("return record.read()", "pass")
        for k, v in _FILES.items()
    }
    query = _ASK.replace("Ticket", "TicketLog").replace("Account", "AccountData")
    rows, preview = _evidence(data)
    catalog = _catalog(rows)
    reader = Mock(side_effect=AssertionError)
    local = (
        catalog.defer_sources(reader, expected_commit=_PIN)
        if defer
        else catalog.with_sources(data, expected_commit=_PIN)
    )
    assert local
    agent = Mock(org="org")
    agent.transport.post = AsyncMock(return_value=preview)
    result = await CodeClient(agent).file_selection(query, namespace="code-a", sources=local)
    assert not result.shortlist
    reader.assert_not_called()


@pytest.mark.parametrize("defer", [False, True])
@pytest.mark.parametrize("shape", ["plain", "nested", "clipped"])
async def test_a_class_with_the_same_name_as_its_module_is_not_a_method(
    defer: bool, shape: str
) -> None:
    paths = ("src/TicketLog.py", "src/AccountData.py")
    data = {
        paths[0]: _FILES[_ONE].replace("Ticket", "TicketLog"),
        paths[1]: _FILES[_TWO].replace("Account", "AccountData"),
    }
    query = _ASK.replace("Ticket", "TicketLog").replace("Account", "AccountData")
    if shape == "nested":
        data = {
            p: text + "    class Options:\n        enabled = True\n" for p, text in data.items()
        }
    elif shape == "clipped":
        base = "Abstract" * 20
        data[paths[0]] += f"    class Options({base}):\n        enabled = True\n"
    rows, preview = _evidence(data)
    for file, row in zip(rows, reversed(preview["results"]), strict=True):
        symbol = row["symbol"].rsplit("::", 1)[0]
        cls = symbol.rsplit("::", 1)[1]
        if shape == "clipped" and row["path"] == paths[1]:
            continue
        if shape != "plain":
            file["declarations"][1]["end_line"] = 3
            symbol += "::Options"
            file["declarations"].append(
                dict(
                    name="Options",
                    qualified_name=symbol,
                    kind="class",
                    start_line=4,
                    end_line=5,
                    tier="treesitter",
                )
            )
            row.update(
                kind="class_skeleton",
                symbol=symbol,
                start_line=4,
                body=("" if shape == "clipped" else "4\t    class Options:\n")
                + "5\t        enabled = True\n",
            )
        else:
            row.update(kind="class", symbol=symbol, start_line=1, body=f"1\tclass {cls}:\n")
    catalog = _catalog(rows)
    reader = Mock(side_effect=AssertionError)
    local = (
        catalog.defer_sources(reader, expected_commit=_PIN)
        if defer
        else catalog.with_sources(data, expected_commit=_PIN)
    )
    assert local
    agent = Mock(org="org")
    agent.transport.post = AsyncMock(return_value=preview)
    client = CodeClient(agent)
    result = await client.file_selection(query, namespace="code-a", sources=local)
    plain = await client.file_selection(query, namespace="code-a")
    assert set(result.shortlist) == set(plain.shortlist) == set(paths)
    reader.assert_not_called()


@pytest.mark.parametrize(
    "method", ["get_stored_receipt", "can_store_receipt", "has_stored_receipt"]
)
async def test_a_leading_predicate_or_getter_cannot_disappear(method: str) -> None:
    data = dict(_FILES)
    data[_ONE] = f"class Ticket:\n    def {method}(self):\n        return self.receipt\n"
    rows, preview = _evidence(data)
    reader = Mock(side_effect=AssertionError)
    local = _catalog(rows).defer_sources(reader, expected_commit=_PIN)
    assert local
    agent = Mock(org="org")
    agent.transport.post = AsyncMock(return_value=preview)
    result = await CodeClient(agent).file_selection(_ASK, namespace="code-a", sources=local)
    assert not result.shortlist
    reader.assert_not_called()


@pytest.mark.parametrize("defer", [False, True])
async def test_scoped_catalog_cannot_hide_another_owner_with_a_long_signature(defer: bool) -> None:
    query = "Find the method in Ticket that stores the receipt and the method in Account that loads the balance."
    data = {
        "src/ticket.py": _FILES[_ONE],
        "lib/west.py": _FILES[_TWO].replace("self, record", "self, record, " + "value" * 30),
        "src/other.py": _FILES["src/other.py"],
    }
    rows, preview = _evidence(data)
    preview["results"].reverse()
    row = preview["results"][1]
    first, row["body"] = row["body"].split("\n", 1)
    assert len(first) > 144
    catalog = _catalog(
        [record for record in rows if record["path"].startswith("src/")], path_prefix="src/"
    )
    reader = Mock(side_effect=AssertionError)
    scoped = {k: v for k, v in data.items() if k.startswith("src/")}
    local = (
        catalog.defer_sources(reader, expected_commit=_PIN)
        if defer
        else catalog.with_sources(scoped, expected_commit=_PIN)
    )
    assert local
    agent = Mock(org="org")
    agent.transport.post = AsyncMock(return_value=preview)
    result = await CodeClient(agent).file_selection(query, namespace="code-a", sources=local)
    assert not result.shortlist
    bare = await CodeClient(agent).file_selection(query, namespace="code-a")
    assert not bare.shortlist
    reader.assert_not_called()
