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


_REPORT = "I gave Mailbox a short tuple and noticed the region had no limit. "
_DECISION = "Where does Ticket decide what to use for the missing region value?"
_MIXED = "I submitted an envelope and got a list of names in debug mode. "
_TWO_ACTIONS = (
    "Where does Ticket decide to enable the special error, "
    "and where does Account add those names to its message?"
)
_OBSERVED = {
    _ONE: """class Ticket:
    def __init__(self, stamp):
        if self.debug:
            self.enable_envelope_error()
        if isinstance(stamp, tuple):
            self.region = stamp[2] if len(stamp) > 2 else None
""",
    _TWO: """class Account:
    def __init__(self, envelope):
        if envelope:
            names = envelope.names
            self.message.append(names)
""",
    "src/other.py": _FILES["src/other.py"],
}


@pytest.mark.parametrize("defer", [False, True])
@pytest.mark.parametrize(
    ("query", "wanted"), [(_REPORT + _DECISION, (_ONE,)), (_MIXED + _TWO_ACTIONS, (_TWO, _ONE))]
)
async def test_the_condition_and_its_action_can_identify_a_constructor(
    query: str, wanted: tuple[str, ...], defer: bool
) -> None:
    rows, preview = _evidence(_OBSERVED)
    reader = Mock(return_value=_OBSERVED)
    catalog = _catalog(rows)
    local = (
        catalog.defer_sources(reader, expected_commit=_PIN)
        if defer
        else catalog.with_sources(_OBSERVED, expected_commit=_PIN)
    )
    assert local
    agent = Mock(org="org")
    post = agent.transport.post = AsyncMock(return_value=preview)
    result = await CodeClient(agent).file_selection(query, namespace="code-a", sources=local)
    assert result.shortlist == wanted
    assert result.preview is preview
    post.assert_awaited_once()
    assert reader.call_count == int(defer)


@pytest.mark.parametrize(
    "query",
    [
        _REPORT + "Where does Ticket determine the limit for the region?",
        _REPORT + "Where does Ticket determine the limit of the region?",
        _REPORT + "Where does Ticket determine the region below archive?",
        _REPORT.replace("tuple", "tuple in the legacy subtree") + _DECISION,
        _REPORT.replace("tuple", "tuple inside archive") + _DECISION,
        _REPORT.replace("tuple", "tuple in an old checkout") + _DECISION,
        _REPORT + _DECISION.replace("region", "parcel"),
        _REPORT + _DECISION.replace("use", "remove"),
        _REPORT + _DECISION.replace("region", "region in west"),
        _REPORT + _DECISION.replace("region", "region in tests"),
        _REPORT + _DECISION.replace("region", "region in another module"),
        _REPORT + _DECISION.replace("Ticket", "Other"),
        _REPORT.replace("Mailbox", "mailbox") + _DECISION,
        _REPORT.replace("tuple", "string") + _DECISION,
        _REPORT.replace("I gave", "I need") + _DECISION,
        _REPORT.replace("I gave", "I require") + _DECISION,
        _REPORT.replace("I gave", "I also want") + _DECISION,
        _REPORT.replace("I gave", "I asked for") + _DECISION,
        _REPORT.replace("I gave", "I tested")
        + _DECISION.replace("Where", "In branch release, where"),
        _REPORT.replace("region", "subnet") + _DECISION,
        _MIXED + _TWO_ACTIONS.replace("error", "option"),
        _MIXED + _TWO_ACTIONS.replace("names", "totals"),
        _MIXED + _TWO_ACTIONS.replace("message", "archive"),
        _MIXED + _TWO_ACTIONS.replace("add", "remove"),
        _MIXED.replace("got", "list") + _TWO_ACTIONS,
        _MIXED.replace("debug", "production") + _TWO_ACTIONS,
        _MIXED + _TWO_ACTIONS.replace("and where", "but not where"),
    ],
)
def test_a_report_cannot_supply_a_missing_operation_or_hide_an_extra_request(query: str) -> None:
    rows, preview = _evidence(_OBSERVED)
    local = _catalog(rows).with_sources(_OBSERVED, expected_commit=_PIN)
    assert local
    assert local._check_preview(query, "org", "code-a", preview) == ()


@pytest.mark.parametrize(
    "changed",
    ["owner", "span", "commit", "rank", "method", "context", "implementation", "condition"],
)
async def test_an_observation_cannot_rescue_an_unchecked_method(changed: str) -> None:
    sources = _OBSERVED.copy()
    if changed == "context":
        sources[_TWO] = sources[_TWO].replace("if envelope:", "if self.ready:")
    if changed == "implementation":
        sources[_TWO] = sources[_TWO].replace(
            "self.message.append(names)", "self.save(names)  # append"
        )
    if changed == "condition":
        sources[_TWO] = sources[_TWO].replace("if envelope:", "if True:  # envelope")
    rows, preview = _evidence(sources)
    hit = preview["results"][1]
    if changed == "owner":
        rows[1]["declarations"][0]["end_line"] -= 1
    if changed == "method":
        hit["symbol"] = "src.west::Request::__init__"
    if changed == "span":
        hit["end_line"] += 1
    if changed == "commit":
        preview["as_of"]["commit"] = "c" * 40
    if changed == "rank":
        hit["via"] = "lexical"
    reader = Mock(return_value=sources)
    local = _catalog(rows).defer_sources(reader, expected_commit=_PIN)
    assert local
    assert not await local._check_preview(_MIXED + _TWO_ACTIONS, "org", "code-a", preview)
    if changed not in ("context", "implementation", "condition"):
        reader.assert_not_called()


@pytest.mark.parametrize("defer", [True, False])
@pytest.mark.parametrize(
    ("report", "valid"),
    [
        ("sent Mailbox a broken envelope", True),
        ("sent Mailbox a broken envelope alongside the receipt", True),
        ("sent Mailbox a broken envelope together with the receipt", True),
        ("tested Mailbox with a broken envelope together with the receipt", True),
        ("used Mailbox with a broken envelope alongside a receipt", True),
        ("compared main with stable", False),
        ("compared main to stable", False),
        ("used Mailbox with a broken envelope alongside a shipping tag", True),
        (
            "tested the checkout with the shipping tag alongside a receipt and "
            "saw Mailbox lose the region of a broken envelope",
            True,
        ),
        ("tested main vs. stable", False),
        ("tested main and stable side by side", False),
        ("tried main and stable side-by-side", False),
        ("tested main against stable", False),
        (
            "tested the main form alongside the payment form and saw Mailbox lose the region of a broken envelope",
            True,
        ),
        ("tested a commit against its parent", False),
        (
            "tested a stable gateway against the main form and saw Mailbox lose the region of a broken envelope",
            True,
        ),
        (
            "tested a main menu relative to a stable toolbar and saw Mailbox lose the region of a broken envelope",
            True,
        ),
        ("tested v2 against v1", False),
        ("tested abc1234 against 9ab32dc", False),
        ("tested the current branch against the release branch", False),
        ("tested main versus stable", False),
        ("tested main alongside stable", False),
        ("tested the main branch alongside the stable branch", False),
        ("tested the stable checkout alongside the main checkout", False),
        ("tested the main branch and the stable branch", False),
        ("tested main side by side with stable", False),
        ("tested main side-by-side with stable", False),
        ("compared two commits", False),
        ("tested both tags", False),
        ("switched tags", False),
        ("compared tags", False),
        ("compared both tags", False),
        ("tested two local checkouts", False),
        ("tested two local checkouts separately", False),
        ("tried two different versions independently", False),
        ("tested two tagged releases", False),
        ("tried the old and new versions", False),
        ("tested the main and feature branches", False),
        ("switched to main", False),
    ],
)
async def test_an_observation_keeps_a_match_that_tests_the_requested_value(
    defer: bool, report: str, valid: bool
) -> None:
    sources = {
        **_OBSERVED,
        _ONE: """class Ticket:
    def choose_region(self, envelope):
        if envelope.broken and not envelope.region:
            return self.default_region
        return envelope.region
""",
    }
    rows, preview = _evidence(sources)
    catalog = _catalog(rows)
    reader = Mock(return_value=sources)
    local = (
        catalog.defer_sources(reader, expected_commit=_PIN)
        if defer
        else catalog.with_sources(sources, expected_commit=_PIN)
    )
    assert local
    agent = Mock(org="org")
    agent.transport.post = AsyncMock(return_value=preview)
    if not valid:
        report += " and saw Mailbox lose the region of a broken envelope"
    result = await CodeClient(agent).file_selection(
        f"I {report}. Where does Ticket choose the default region?",
        namespace="code-a",
        sources=local,
    )
    assert result.shortlist == ((_ONE,) if valid else ())
    assert reader.call_count == int(defer and valid)


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (_ONE, "enable_envelope_error", "disable_envelope_error"),
        (_ONE, "enable_envelope_error()", "enable_audit()\n            self.disable_error()"),
        (_ONE, "enable_envelope_error()", "disable_audit()\n        self.enable_envelope_error()"),
        (
            _TWO,
            "self.message.append(names)",
            "self.delete(names)\n            self.message.append(envelope.id)",
        ),
        (_TWO, "append(names)", "append('names')"),
        (_TWO, "append(names)", 'append(f"names: {envelope.id}")'),
    ],
)
def test_the_guarded_call_must_use_the_requested_action_and_object(
    path: str, old: str, new: str
) -> None:
    assert old in _OBSERVED[path]
    src = {**_OBSERVED, path: _OBSERVED[path].replace(old, new)}
    rows, preview = _evidence(src)
    local = _catalog(rows).with_sources(src, expected_commit=_PIN)
    assert local
    assert not local._check_preview(_MIXED + _TWO_ACTIONS, "org", "code-a", preview)


def test_a_formatted_argument_carries_a_reported_name() -> None:
    src = {
        **_OBSERVED,
        _TWO: _OBSERVED[_TWO].replace("append(names)", 'append("found " f"items: {names}")'),
    }
    rows, preview = _evidence(src)
    local = _catalog(rows).with_sources(src, expected_commit=_PIN)
    assert local
    assert local._check_preview(_MIXED + _TWO_ACTIONS, "org", "code-a", preview) == (_TWO, _ONE)


@pytest.mark.parametrize(
    ("line", "valid"),
    [
        ("self.message.append(envelope.name_count)", False),
        ("self.message.append(envelope.countOfNames)", False),
        ("self.message.append_count_of_names(names)", False),
        ("self.summary_of_message.append(names)", False),
        ("self.summaryOfMessage.append(names)", False),
        ('self.message.append(f"{envelope.nameCount}")', False),
        ("self.message.append(envelope.customer_names)", True),
        ("self.message.append(envelope.customerNames)", True),
        ("self.message_archive.append(names)", False),
        ("envelope.message.append(names)", False),
        ("message.append(names)", False),
        ("self.other.message.append(names)", False),
        ('items.append(names)\n        self.msg_archive = "".join(items)', False),
        ("self.message.append_names(names)", True),
        ("self.message.append_envelope_names(envelope.names)", True),
        ("self.message.appendEnvelopeNames(envelope.names)", True),
        ("self.message.append_envelope_names(envelope.id)", False),
        ("self.message.append_envelope_labels(envelope.names)", False),
        ("self.message.add_all_except_names(names)", False),
        ("self.message.add_except_names(names)", False),
        ("self.message.append(envelope.num_names)", False),
        ("self.message.append(envelope.hasNames)", False),
        ("self.message.append(envelope.numberOfNames)", False),
        ("self.message.add(names)", True),
        ("self.message.add(value=names)", True),
        ("self.message.add(exclude=names)", False),
        ("self.message.add(envelope.id, exclude=names)", False),
        ("self.message.add(value=envelope.id, skip=names)", False),
        ("self.message.add(envelope.id, names)", False),
        ("self.message.add(skip=f'{names}')", False),
        ("self.message.append_name_count(names)", False),
        ("self.message.add_checksum(names)", False),
        ("self.message.append(envelope.names)", True),
        ("self.message.append(names.id)", False),
        ("self.archive.append(names)\n            self.message.append(envelope.id)", False),
        ("self.message.archive.append(names)", False),
        ('items.append(f"data: {names}")\n        self.msg = "".join(items)', True),
        ('items.append(f"data: {names}")\n        self.msg = "".join(other)', False),
        ('items.append(f"data: {names}")\n        self.archive = "".join(items)', False),
    ],
)
def test_an_observed_call_needs_the_actual_argument_and_destination(line: str, valid: bool) -> None:
    src = {
        **_OBSERVED,
        _TWO: (
            _OBSERVED[_TWO]
            .replace("if envelope:", "items = []\n        if envelope:")
            .replace("self.message.append(names)", line)
        ),
    }
    rows, preview = _evidence(src)
    local = _catalog(rows).with_sources(src, expected_commit=_PIN)
    assert local
    assert local._check_preview(_MIXED + _TWO_ACTIONS, "org", "code-a", preview) == (
        (_TWO, _ONE) if valid else ()
    )


def test_a_reported_class_cannot_supply_its_own_condition() -> None:
    src = {**_OBSERVED, _ONE: _OBSERVED[_ONE].replace("stamp, tuple", "stamp, Mailbox")}
    rows, preview = _evidence(src)
    local = _catalog(rows).with_sources(src, expected_commit=_PIN)
    assert local
    assert not local._check_preview(_REPORT + _DECISION, "org", "code-a", preview)


@pytest.mark.parametrize(
    ("old", "new", "query"),
    [
        ("enable_envelope_error", "enable_envelope_error_logging", _MIXED + _TWO_ACTIONS),
        ("enable_envelope_error", "enable_envelope_error_suppression", _MIXED + _TWO_ACTIONS),
        ("self.region =", "self.region_count =", _REPORT + _DECISION),
        ("self.region =", "self.has_region =", _REPORT + _DECISION),
        ("self.region =", "self.hasRegion =", _REPORT + _DECISION),
        ("enable_envelope_error", "enable_logging_if_envelope_error", _MIXED + _TWO_ACTIONS),
        ("enable_envelope_error", "enable_unless_error", _MIXED + _TWO_ACTIONS),
        ("self.region =", "self.limit_for_region =", _REPORT + _DECISION),
        ("self.region =", "self.limitForRegion =", _REPORT + _DECISION),
        ("enable_envelope_error", "enable_logging_for_envelope_error", _MIXED + _TWO_ACTIONS),
        ("self.region =", "other.region =", _REPORT + _DECISION),
        (
            "self.region = stamp[2] if len(stamp) > 2 else None",
            "self.increment_region_count()",
            _REPORT + _DECISION,
        ),
    ],
)
def test_an_operation_cannot_name_a_different_outcome(old: str, new: str, query: str) -> None:
    assert old in _OBSERVED[_ONE]
    src = {**_OBSERVED, _ONE: _OBSERVED[_ONE].replace(old, new)}
    rows, preview = _evidence(src)
    local = _catalog(rows).with_sources(src, expected_commit=_PIN)
    assert local
    assert not local._check_preview(query, "org", "code-a", preview)


@pytest.mark.parametrize(
    "activity",
    [
        "checked out an older snapshot",
        "switched branches",
        "switched to main",
        "switched to an older build",
        "tested main vs stable",
        "tried main versus stable",
        "tested main alongside stable",
        "tested main side by side with stable",
        "tested main relative to stable",
        "tested both tags",
        "switched worktrees",
        "tried two versions",
        "compared revisions",
        "tried a different release",
        "compared two commits",
    ],
)
@pytest.mark.parametrize("observation", [_REPORT, "saw Mailbox lose the region of a short tuple. "])
async def test_a_checkout_change_skips_the_read(activity: str, observation: str) -> None:
    rows, preview = _evidence(_OBSERVED)
    reader = Mock(side_effect=AssertionError)
    local = _catalog(rows).defer_sources(reader, expected_commit=_PIN)
    assert local
    question = f"I {activity} and " + observation + _DECISION
    assert not await local._check_preview(question, "org", "code-a", preview)
    reader.assert_not_called()


@pytest.mark.parametrize(
    ("statement", "ok"), [("self.region: str", False), ('self.region: str = ""', True)]
)
def test_an_annotation_needs_a_value_to_support_the_assignment(statement: str, ok: bool) -> None:
    src = {
        **_OBSERVED,
        _ONE: _OBSERVED[_ONE].replace(
            "self.region = stamp[2] if len(stamp) > 2 else None", statement
        ),
    }
    rows, preview = _evidence(src)
    local = _catalog(rows).with_sources(src, expected_commit=_PIN)
    assert local
    assert local._check_preview(_REPORT + _DECISION, "org", "code-a", preview) == (
        (_ONE,) if ok else ()
    )


@pytest.mark.parametrize("defer", [True, False])
@pytest.mark.parametrize("field", ["region", "other"])
@pytest.mark.parametrize("via", ["both", "lexical"])
async def test_an_operation_on_the_wrong_owner_cannot_replace_the_requested_class(
    defer: bool, field: str, via: str
) -> None:
    sources = {
        **_OBSERVED,
        _ONE: _OBSERVED[_ONE].replace("self.region =", f"self.{field} ="),
        _TWO: """class Account:
    def choose_region(self, stamp, region):
        if isinstance(stamp, tuple) and not region:
            return self.default_region
        return region
""",
    }
    rows, preview = _evidence(sources)
    preview["results"][-1]["via"] = via
    catalog = _catalog(rows)
    local = (
        catalog.defer_sources(Mock(return_value=sources), expected_commit=_PIN)
        if defer
        else catalog.with_sources(sources, expected_commit=_PIN)
    )
    assert local
    agent = Mock(org="org")
    agent.transport.post = AsyncMock(return_value=preview)
    result = await CodeClient(agent).file_selection(
        "I gave Mailbox a short tuple and saw the region was empty. "
        "Where does Ticket choose the default region?",
        namespace="code-a",
        sources=local,
    )
    assert result.shortlist == ((_ONE,) if field == "region" and via == "both" else ())


@pytest.mark.parametrize("same_file", [True, False])
def test_a_joint_input_cannot_move_a_match_to_another_class(same_file: bool) -> None:
    other = """class Address:
    def choose_region(self, envelope):
        if envelope.broken and not envelope.region:
            return self.default_region
        return envelope.region
"""
    sources = {**_OBSERVED, _TWO: other}
    if same_file:
        sources = {**_OBSERVED, _ONE: _OBSERVED[_ONE] + "\n" + other}
    rows, preview = _evidence(sources)
    if same_file:
        ticket, init = rows[0]["declarations"]
        ticket["end_line"] = init["end_line"] = preview["results"][-1]["end_line"] = 6
        address = {
            **ticket,
            "name": "Address",
            "qualified_name": "src.east::Address",
            "start_line": 8,
            "end_line": 12,
        }
        method = {
            **init,
            "name": "choose_region",
            "qualified_name": "src.east::Address::choose_region",
            "start_line": 9,
            "end_line": 12,
        }
        rows[0]["declarations"].extend((address, method))
    local = _catalog(rows).with_sources(sources, expected_commit=_PIN)
    assert local
    query = (
        "I tested Mailbox with a broken envelope together with the receipt. "
        "Where does Ticket choose the default region?"
    )
    assert not local._check_preview(query, "org", "code-a", preview)


@pytest.mark.parametrize(
    "report",
    [
        "I tested the new checkout flow.",
        "I used an envelope with a shipping tag.",
        "I tried the checkout flow with a different card.",
        "I used two shipping tags.",
        "I compared two shipping tags.",
        "I compared the shipping tag with the tracking tag.",
        "I switched to a shipping tag.",
        "I switched from a shipping tag to a tracking tag.",
        "I tried the checkout flow with a shipping tag.",
        "I tested two checkout flows.",
        "I tested the shipping tag alongside the tracking tag.",
        "I tested shipping tags alongside tracking tags.",
        "I tested two baggage tags.",
        "I tried the new checkout experience.",
        "I tried envelopes together with receipts.",
        "I tested checkout with a shipping tag.",
        "I tested the checkout against a payment gateway.",
        "I tested the main form alongside the payment form.",
        "I tested the payment form against the stable gateway.",
        "I tried the main screen side by side with the old form.",
        "I switched to a different payment gateway.",
        "I tested Mailbox against a broken envelope.",
        "I tested two forms side by side.",
        "I tested a receipt in parallel with a second input.",
        "I tried customer names relative to invoice numbers.",
        "I tested the checkout with the shipping tag alongside a receipt.",
    ],
)
async def test_an_input_can_mention_a_tag_or_checkout(report: str) -> None:
    rows, preview = _evidence()
    reader = Mock(side_effect=AssertionError)
    local = _catalog(rows).defer_sources(reader, expected_commit=_PIN)
    assert local
    assert await local._check_preview(f"{report} {_ASK}", "org", "code-a", preview) == (_TWO, _ONE)
    reader.assert_not_called()


@pytest.mark.parametrize("call", ["disable", "log"])
@pytest.mark.parametrize("joint", [True, False])
def test_a_branch_cannot_replace_the_explicit_operation(call: str, joint: bool) -> None:
    sources = {
        **_OBSERVED,
        _ONE: f"""class Ticket:
    def handle_envelope_error(self, envelope):
        if self.debug and envelope.broken:
            self.{call}_envelope_error()
""",
    }
    rows, preview = _evidence(sources)
    local = _catalog(rows).with_sources(sources, expected_commit=_PIN)
    assert local
    extra = " alongside a receipt" if joint else ""
    query = (
        f"I sent Mailbox a broken envelope{extra} in debug mode. "
        "Where does Ticket decide to enable the special error?"
    )
    assert not local._check_preview(query, "org", "code-a", preview)


@pytest.mark.parametrize("joint", [True, False])
@pytest.mark.parametrize("name", ["currency", "region"])
@pytest.mark.parametrize(
    "guard",
    [
        "broken_envelope.region",
        "broken_envelope",
        "broken_envelope.limit_for_region",
        "broken_envelope.region_count",
        "broken_envelope.region.enabled",
        "broken_envelope.has_region",
    ],
)
def test_a_decision_needs_the_field_in_the_test(name: str, joint: bool, guard: str) -> None:
    sources = {
        **_OBSERVED,
        _ONE: f"""class Ticket:
    def choose_default_{name}(self, broken_envelope):
        if {guard}:
            return self.default_{name}
        return self.{name}
""",
    }
    rows, preview = _evidence(sources)
    local = _catalog(rows).with_sources(sources, expected_commit=_PIN)
    assert local
    report = (
        "I tested Mailbox with a broken envelope together with the receipt."
        if joint
        else "I sent Mailbox a broken envelope."
    )
    query = f"{report} Where does Ticket choose the default region?"
    valid = name == "region" and guard == "broken_envelope.region"
    assert local._check_preview(query, "org", "code-a", preview) == ((_ONE,) if valid else ())


@pytest.mark.parametrize("defer", [True, False])
@pytest.mark.parametrize("verb", ["load", "read"])
@pytest.mark.parametrize("demonstrative", [False, True])
@pytest.mark.parametrize("field", ["region", "default_region"])
async def test_an_ordinary_action_still_uses_the_named_method(
    verb: str, defer: bool, demonstrative: bool, field: str
) -> None:
    sources = {
        **_OBSERVED,
        _ONE: f"""class Ticket:
    def {verb}_{field}(self, envelope):
        if envelope.broken and not envelope.region:
            return self.default_region
        return envelope.region
""",
    }
    rows, preview = _evidence(sources)
    catalog = _catalog(rows)
    local = (
        catalog.defer_sources(Mock(return_value=sources), expected_commit=_PIN)
        if defer
        else catalog.with_sources(sources, expected_commit=_PIN)
    )
    assert local
    agent = Mock(org="org")
    agent.transport.post = AsyncMock(return_value=preview)
    query = (
        "I sent Mailbox a broken envelope and saw the default region was empty. "
        f"Where does Ticket {verb} that region?"
        if demonstrative
        else f"I sent Mailbox a broken envelope. Where does Ticket {verb} the default region?"
    )
    result = await CodeClient(agent).file_selection(
        query,
        namespace="code-a",
        sources=local,
    )
    assert result.shortlist == (_ONE,)


@pytest.mark.parametrize(
    "guard",
    [
        "self.region",
        "self.region is None",
        "check((self.region))",
        "check(self.region)",
        "check((broken_envelope.region))",
        "broken_envelope.region",
    ],
)
@pytest.mark.parametrize("defer", [True, False])
async def test_a_second_guard_cannot_supply_the_decision_field(guard: str, defer: bool) -> None:
    sources = {
        **_OBSERVED,
        _ONE: f"""class Ticket:
    def choose_default_region(self, broken_envelope):
        if {guard}:
            log()
        if broken_envelope.region_count:
            return self.default_region
        return self.region
""",
    }
    rows, preview = _evidence(sources)
    catalog = _catalog(rows)
    local = (
        catalog.defer_sources(Mock(return_value=sources), expected_commit=_PIN)
        if defer
        else catalog.with_sources(sources, expected_commit=_PIN)
    )
    assert local
    agent = Mock(org="org")
    agent.transport.post = AsyncMock(return_value=preview)
    result = await CodeClient(agent).file_selection(
        "I sent Mailbox a broken envelope. Where does Ticket choose the default region?",
        namespace="code-a",
        sources=local,
    )
    assert not result.shortlist


@pytest.mark.parametrize(
    "value", ["self.default_region", "self.default_currency", "self.region_count", "", "None"]
)
@pytest.mark.parametrize("log", [False, True])
@pytest.mark.parametrize("parentheses", [False, True])
def test_a_field_test_must_control_the_requested_result(
    value: str, log: bool, parentheses: bool
) -> None:
    statement = "return " + ("(" + value + ")" if parentheses else value)
    if log:
        statement = 'self.logger.debug("fallback")\n            ' + statement
    sources = {
        **_OBSERVED,
        _ONE: f"""class Ticket:
    def choose_region(self, envelope):
        if envelope.broken and not envelope.region:
            {statement}
        return envelope.region
""",
    }
    rows, preview = _evidence(sources)
    local = _catalog(rows).with_sources(sources, expected_commit=_PIN)
    assert local
    query = "I sent Mailbox a broken envelope. Where does Ticket choose the default region?"
    paths = local._check_preview(query, "org", "code-a", preview)
    assert paths == ((_ONE,) if value == "self.default_region" else ())


@pytest.mark.parametrize("field", ["shipping_region", "billing_region", "region", "region_count"])
@pytest.mark.parametrize(
    "report", ["a broken envelope", "a broken envelope with a shipping region"]
)
def test_a_qualifier_can_come_from_a_matching_method_and_value(field: str, report: str) -> None:
    sources = {
        **_OBSERVED,
        _ONE: f"""class Ticket:
    def choose_shipping_region(self, envelope):
        if envelope.broken and not envelope.{field}:
            return self.{field}
        return envelope.{field}
""",
    }
    rows, preview = _evidence(sources)
    local = _catalog(rows).with_sources(sources, expected_commit=_PIN)
    assert local
    query = f"I sent Mailbox {report}. Where does Ticket choose the shipping region?"
    paths = local._check_preview(query, "org", "code-a", preview)
    assert paths == ((_ONE,) if field == "shipping_region" else ())


@pytest.mark.parametrize("defer", [False, True])
@pytest.mark.parametrize(
    ("action", "field", "wanted"),
    [
        ("assign", "shipping_region", (_ONE,)),
        ("assign", "shippingRegion", (_ONE,)),
        ("assign", "billing_region", ()),
        ("assign", "region", ()),
        ("call", "enable_envelope_error", (_TWO, _ONE)),
        ("call", "enable_payment_error", ()),
        ("call", "enable_error", ()),
    ],
)
async def test_repeated_qualifier_must_match_the_operation(
    action: str, field: str, wanted: tuple[str, ...], defer: bool
) -> None:
    source = _OBSERVED[_ONE]
    if action == "assign":
        source = source.replace("self.region =", f"self.{field} =")
        query = (
            _REPORT.replace("region", "shipping region")
            + "Where does Ticket choose the shipping region?"
        )
    else:
        source = source.replace("self.debug", "self.envelope.debug").replace(
            "enable_envelope_error", field
        )
        query = _MIXED + _TWO_ACTIONS.replace("special error", "envelope error")
    sources = {**_OBSERVED, _ONE: source}
    rows, preview = _evidence(sources)
    catalog = _catalog(rows)
    local = (
        catalog.defer_sources(Mock(return_value=sources), expected_commit=_PIN)
        if defer
        else catalog.with_sources(sources, expected_commit=_PIN)
    )
    assert local
    agent = Mock(org="org")
    agent.transport.post = AsyncMock(return_value=preview)
    result = await CodeClient(agent).file_selection(query, namespace="code-a", sources=local)
    assert result.shortlist == wanted


async def test_long_queries_skip_the_checkout_check(monkeypatch: pytest.MonkeyPatch) -> None:
    rows, preview = _evidence()
    local = _catalog(rows).defer_sources(Mock(side_effect=AssertionError), expected_commit=_PIN)
    assert local
    monkeypatch.setattr("loom.file_sources.comparing_runs", Mock(side_effect=AssertionError))
    query = "I tested " + "a revision with " * 20 + _ASK
    assert not await local._check_preview(query, "org", "code-a", preview)


def _shared_preview(
    other: str = _TWO, *, caller: bool = False, owner: str = _ONE, second: str = "Account"
) -> tuple[FileCatalog, dict[str, str], dict[str, Any]]:
    files = {
        owner: _FILES[_ONE],
        other: "class Ledger:\n    def load_balance(self, account):\n        return self.read(account)\n",
    }
    if caller:
        files[other] = (
            "class Ledger:\n    def load_balance(self, ticket: Ticket):\n"
            "        return ticket.store_receipt(self.read())\n"
        )
    rows, preview = _evidence(files)
    files[owner] += f"class {second}:\n    def fetch(self):\n        return self.balance\n"
    rows[0].update(loc=7, size_bytes=len(files[owner].encode()))
    module = owner[:-3].replace("/", ".")
    rows[0]["declarations"].extend(
        [
            dict(
                name=second,
                qualified_name=f"{module}::{second}",
                kind="class",
                start_line=4,
                end_line=6,
                tier="treesitter",
            ),
            dict(
                name="fetch",
                qualified_name=f"{module}::{second}::fetch",
                kind="function",
                start_line=5,
                end_line=6,
                tier="treesitter",
            ),
        ]
    )
    return _catalog(rows), files, preview


@pytest.mark.parametrize(
    "lead", ["", "The lookup hit a missing balance. ", "An API error hid the next 10 results. "]
)
@pytest.mark.parametrize("reverse", [False, True])
async def test_a_competing_preview_cannot_add_a_third_owner(lead: str, reverse: bool) -> None:
    cat, files, preview = _shared_preview()
    if reverse:
        preview["results"].reverse()
    local = cat.with_sources(files, expected_commit=_PIN)
    reader = Mock(return_value=files)
    deferred = cat.defer_sources(reader, expected_commit=_PIN)
    assert local and deferred
    for mode in (local, deferred):
        assert not mode.shortlist(lead + _ASK, expected_commit=_PIN)
    assert local._check_preview(lead + _ASK, "org", "code-a", preview) == (_ONE,)
    assert await deferred._check_preview(lead + _ASK, "org", "code-a", preview) == (_ONE,)
    reader.assert_called_once()


def test_two_preview_files_are_kept_when_a_class_has_no_checked_member() -> None:
    cat, files, preview = _shared_preview()
    files[_ONE] = files[_ONE].replace("def fetch(", "def check(")
    local = cat.with_sources(files, expected_commit=_PIN)
    assert local
    assert local._check_preview(_ASK, "org", "code-a", preview) == (_TWO, _ONE)


@pytest.mark.parametrize(
    "lead",
    [
        "I opened two files. ",
        "A Ledger recorded the balance. ",
        "I checked the separate modules. ",
    ],
)
def test_a_competing_request_cannot_be_collapsed_to_the_shared_path(lead: str) -> None:
    cat, files, preview = _shared_preview()
    local = cat.with_sources(files, expected_commit=_PIN)
    assert local
    assert local._check_preview(lead + _ASK, "org", "code-a", preview) == (_TWO, _ONE)


@pytest.mark.parametrize("change", ["commit", "via", "namespace"])
async def test_a_shared_file_still_requires_the_live_pair(change: str) -> None:
    cat, files, preview = _shared_preview()
    if change == "commit":
        preview["as_of"]["commit"] = "f" * 40
    elif change == "via":
        preview["results"][0]["via"] = "lexical"
    else:
        preview["results"][0]["namespace"] = "code-b"
    reader = Mock(return_value=files)
    deferred = cat.defer_sources(reader, expected_commit=_PIN)
    assert deferred
    assert not await deferred._check_preview(_ASK, "org", "code-a", preview)
    reader.assert_not_called()


@pytest.mark.parametrize(
    "query, other",
    [
        ("Callers must be included. " + _ASK, _TWO),
        (_ASK.replace("the receipt", "the receipt along with the calling method"), _TWO),
        (_ASK.replace("the receipt", "the receipt as well as the calling code"), _TWO),
        (_ASK.replace("the balance", "the balance in the Old Code"), "Old Code/west.py"),
        (_ASK.replace("the balance", "the balance in the west"), _TWO),
        ("Call sites must be included. " + _ASK, _TWO),
        ("The sites referencing Ticket belong in the answer. " + _ASK, _TWO),
        (_ASK.replace("the receipt", "the receipt with all places it is referenced"), _TWO),
        ("Include any code that calls Ticket. " + _ASK, _TWO),
        ("I want every invocation. " + _ASK, _TWO),
        (
            _ASK.replace("the receipt", "the receipt under src").replace(
                "the balance", "the balance under Old Code"
            ),
            "Old Code/west.py",
        ),
        (_ASK.replace("the receipt", "the receipt including all callers"), _TWO),
        (_ASK.replace("the receipt", "the receipt with all use sites"), _TWO),
        (_ASK.replace("the receipt", "the receipt with its use-sites"), _TWO),
        (
            _ASK.replace("the receipt", "the receipt under src").replace(
                "the balance", "the balance under legacy"
            ),
            "legacy/west.py",
        ),
    ],
)
@pytest.mark.parametrize("reverse", [True, False])
async def test_explicit_targets_keep_both_live_results(
    query: str, other: str, reverse: bool
) -> None:
    cat, files, preview = _shared_preview(other, caller=True)
    if reverse:
        preview["results"].reverse()
    expected = (_ONE, other) if reverse else (other, _ONE)
    local = cat.with_sources(files, expected_commit=_PIN)
    deferred = cat.defer_sources(lambda *_: files, expected_commit=_PIN)
    assert local and deferred
    assert local._check_preview(query, "org", "code-a", preview) == expected
    assert await deferred._check_preview(query, "org", "code-a", preview) == expected


async def test_a_filename_cannot_mask_a_named_competing_directory() -> None:
    owner, other = "src/old_code.py", "Old Code/west.py"
    query = _ASK.replace("the balance", "the balance in the Old Code")
    cat, files, preview = _shared_preview(other, caller=True, owner=owner)
    local = cat.with_sources(files, expected_commit=_PIN)
    deferred = cat.defer_sources(lambda *_: files, expected_commit=_PIN)
    assert local and deferred
    assert local._check_preview(query, "org", "code-a", preview) == (other, owner)
    assert await deferred._check_preview(query, "org", "code-a", preview) == (other, owner)


@pytest.mark.parametrize("directory", ["Old Code", "legacy"])
async def test_only_shared_parent_directories_can_be_ignored(directory: str) -> None:
    owner, other = f"src/{directory}/east.py", f"{directory}/west.py"
    query = _ASK.replace("the balance", f"the balance in the top-level {directory}")
    cat, files, preview = _shared_preview(other, caller=True, owner=owner)
    local = cat.with_sources(files, expected_commit=_PIN)
    deferred = cat.defer_sources(lambda *_: files, expected_commit=_PIN)
    assert local and deferred
    assert local._check_preview(query, "org", "code-a", preview) == (other, owner)
    assert await deferred._check_preview(query, "org", "code-a", preview) == (other, owner)


@pytest.mark.parametrize("name", ["User", "UserAccount", "Account", "Path", "Reference", "Caller"])
@pytest.mark.parametrize("other", [_TWO, "src/load_balance.py"])
async def test_class_names_and_action_words_do_not_ask_for_callers(name: str, other: str) -> None:
    cat, files, preview = _shared_preview(other, second=name)
    query = _ASK.replace("Account", name)
    local = cat.with_sources(files, expected_commit=_PIN)
    deferred = cat.defer_sources(lambda *_: files, expected_commit=_PIN)
    assert local and deferred
    assert local._check_preview(query, "org", "code-a", preview) == (_ONE,)
    assert await deferred._check_preview(query, "org", "code-a", preview) == (_ONE,)


@pytest.mark.parametrize(
    "owner,other,where",
    [
        (_ONE, "west.py", "in the project root"),
        ("src/legacy/east.py", _TWO, "directly in the src root"),
        (_ONE, "west.py", "in the top level"),
        (_ONE, "west.py", "in the top  level"),
        (_ONE, "west.py", "in the parent"),
    ],
)
@pytest.mark.parametrize("reverse", [False, True])
async def test_a_parent_location_can_have_no_distinct_path_component(
    owner: str, other: str, where: str, reverse: bool
) -> None:
    cat, files, preview = _shared_preview(other, owner=owner, caller=True)
    if reverse:
        preview["results"].reverse()
    expected = (owner, other) if reverse else (other, owner)
    query = _ASK.replace("the balance", f"the balance {where}")
    local = cat.with_sources(files, expected_commit=_PIN)
    deferred = cat.defer_sources(lambda *_: files, expected_commit=_PIN)
    assert local and deferred
    assert local._check_preview(query, "org", "code-a", preview) == expected
    assert await deferred._check_preview(query, "org", "code-a", preview) == expected
