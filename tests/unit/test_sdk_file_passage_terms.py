"""Identify two actions in the same verified checkout or leave the request open."""

from __future__ import annotations

import sys
from collections.abc import Mapping

import pytest
from loom import file_headers, file_passage_terms, file_passages
from loom.file_catalog import from_files
from loom.file_sources import _digest

from tests.unit.test_sdk_file_handoffs import _catalog as _calls
from tests.unit.test_sdk_file_sources import _COMMIT, _catalog, _row

_REPORT = (
    "An expired coupon on my online order still earns a loyalty credit. "
    "Where does checkout validate the coupon expiration, and where does the wallet "
    "apply the loyalty credit to the account balance?"
)
_CHECKOUT = (
    "def process(order, coupon):\n"
    "    if not checkout.validate(coupon.expiration):\n"
    "        raise ExpiredCoupon()\n"
    "    return deposit(order, coupon.credit)\n"
)
_WALLET = (
    "def deposit(order, loyalty_credit):\n"
    "    wallet = order.wallet\n"
    "    if loyalty_credit:\n"
    "        wallet.account_balance += loyalty_credit\n"
    "    else:\n"
    "        raise ValueError()\n"
    "    return wallet.account_balance\n"
)
_TEXT = {
    "src/payments.py": _CHECKOUT,
    "src/ledger.py": _WALLET,
    "src/audit.py": "def audit(order):\n    return order.id\n",
    "src/client.py": "def client():\n    return session()\n",
}


def test_the_checkout_must_match_before_an_action_pair_can_use_the_reader() -> None:
    catalog = _catalog(_TEXT, links=[[0, 1, 0, "calls"]])
    calls = []

    def read(commit: str, paths: tuple[str, ...]) -> Mapping[str, str]:
        calls.append((commit, paths))
        return _TEXT

    deferred = catalog.defer_sources(read, expected_commit=_COMMIT)
    eager = catalog.with_sources(_TEXT, expected_commit=_COMMIT)
    assert eager and deferred
    assert not catalog.shortlist(_REPORT, expected_commit=_COMMIT)
    assert catalog.source_paths_for(_REPORT, expected_commit=_COMMIT) == tuple(_TEXT)
    assert not deferred.shortlist(_REPORT, expected_commit="c" * 40)
    assert not calls
    for source in (deferred, eager, deferred):
        assert set(source.shortlist(_REPORT, expected_commit=_COMMIT)) == set(tuple(_TEXT)[:2])
    assert calls == [(_COMMIT, tuple(_TEXT))]
    assert len(eager._passage_links) == 1
    assert "loyalty" not in repr(eager)
    assert "coupon" not in repr(eager._passage_docs)


@pytest.mark.parametrize(
    "suffix",
    [
        " Where are the tests?",
        " Is this correct?",
        " Where is the caller?",
        " Do not read the ledger.",
        " Then list the users.",
    ],
)
def test_a_third_request_is_not_a_report(suffix: str) -> None:
    assert not file_passages.actions(_REPORT + suffix)


@pytest.mark.parametrize(
    "context",
    [
        "Exclude the checkout layer.",
        "I do not want the checkout layer.",
        "Without the checkout layer.",
        "Ignore the first operation.",
        "Compare the two implementations.",
        "Please give me a summary.",
        "Use src/ledger.py instead.",
        "Show me the tests.",
    ],
)
def test_an_instruction_must_not_be_discarded_as_an_observation(context: str) -> None:
    assert not file_passages.actions(context + " " + _REPORT)


def test_a_comment_or_docstring_cannot_supply_the_only_match() -> None:
    text = {
        **_TEXT,
        "src/ledger.py": 'def deposit(order, value):\n    """wallet apply loyalty credit to account balance"""\n    return 0\n',
    }
    local = _catalog(text, links=[[0, 1, 0, "calls"]]).with_sources(text, expected_commit=_COMMIT)
    assert local and not local.shortlist(_REPORT, expected_commit=_COMMIT)


_SIGNATURES = """{
    applyLoyaltyCredit: (wallet: number) => number;
    getAccountBalance: () => number;
    checkWalletCredit: () => boolean;
};
"""


@pytest.mark.parametrize(
    ("ext", "declaration", "extra"),
    [
        ("ts", "export type Wallet =", ""),
        ("ts", "type Wallet =", "export { type Wallet };"),
        ("ts", "interface Wallet", "export { type Wallet as Account, /* note */ type Wallet };"),
        ("ts", "interface Wallet", "export {};"),
        ("mts", "export interface Wallet", ""),
        ("cts", "export type Wallet =", 'import type { Credit } from "./ledger";'),
        ("ts", "export interface Wallet", 'export type { Credit } from "./ledger";'),
        ("ts", "export type Wallet =", "export declare const defaults: Wallet;"),
        ("ts", "export interface Wallet", "// The implementation lives elsewhere."),
    ],
)
def test_type_signatures_cannot_implement_an_action(ext: str, declaration: str, extra: str) -> None:
    _wallet_report(ext, declaration, extra, runtime=False)


@pytest.mark.parametrize(
    "extra",
    [
        "export const apply = (wallet: Wallet, n: number) => wallet.applyLoyaltyCredit(n);",
        "export function apply(wallet: Wallet, n: number) { wallet.applyLoyaltyCredit(n); }",
        "export class Ledger { apply(w: Wallet, n: number) { w.applyLoyaltyCredit(n); } }",
    ],
)
def test_a_module_can_declare_a_type_and_implement_an_action(extra: str) -> None:
    _wallet_report("ts", "export type Wallet =", extra, runtime=True)


@pytest.mark.parametrize(
    "extra",
    [
        'import { type Credit } from "./ledger";',
        'export { type Credit } from "./ledger";',
        'import "./ledger";',
        'export {} from "./ledger";',
        "declare const value: Wallet; export { type Wallet, value };",
    ],
)
def test_an_export_or_import_with_possible_runtime_effects_keeps_the_ranking(extra: str) -> None:
    _wallet_report("ts", "interface Wallet", extra, runtime=True)


@pytest.mark.parametrize("failure", [None, ValueError, OverflowError])
def test_runtime_actions_remain_available_when_parsing_is_unavailable(
    monkeypatch: pytest.MonkeyPatch, failure: type[Exception] | None
) -> None:
    from unittest.mock import Mock

    if failure is None:
        monkeypatch.setitem(sys.modules, "tree_sitter_typescript", None)
    else:
        parser = Mock()
        parser.parse.side_effect = failure
        monkeypatch.setattr(file_passage_terms, "_parser", lambda _: parser)
    _wallet_report(
        "ts",
        "export interface Wallet",
        "export const apply = (w: Wallet, n: number) => w.applyLoyaltyCredit(n);",
        runtime=True,
    )


def _wallet_report(ext: str, declaration: str, extra: str, *, runtime: bool) -> None:
    shape, payment = f"src/shape.{ext}", f"src/payments.{ext}"
    text = {
        shape: declaration + " " + _SIGNATURES + extra,
        payment: (
            "function process(checkout, order, coupon) {\n"
            "    if (!checkout.validate(coupon.expiration)) throw new Error('expired coupon');\n"
            "    return order.deposit(coupon.credit);\n}\n"
        ),
        f"src/ledger.{ext}": (
            "function deposit(order, amount) {\n"
            "    order.wallet.accountBalance += amount;\n    return order.wallet.accountBalance;\n}\n"
            "export type Credit = number;\n"
        ),
        f"src/audit.{ext}": "function audit(order) { return order.id; }\n",
    }
    wallet = dict(
        name="Wallet",
        qualified_name="src.shape::Wallet",
        kind="interface" if "interface" in declaration else "type",
        tier="treesitter",
        start_line=1,
        end_line=len(_SIGNATURES.splitlines()),
    )
    catalog = _catalog(text, declarations=[wallet])
    eager = catalog.with_sources(text, expected_commit=_COMMIT)
    deferred = catalog.defer_sources(lambda *_: text, expected_commit=_COMMIT)
    for local in eager, deferred:
        assert local
        assert local.shortlist("Where is Wallet defined?", expected_commit=_COMMIT) == (shape,)
        expected = (shape, payment) if runtime else ()
        assert local.shortlist(_REPORT, expected_commit=_COMMIT) == expected
        if not runtime:
            single = "Where does the wallet apply the loyalty credit to the account balance?"
            for prefix in (
                "",
                "An expired coupon on my online order still earns a loyalty credit. ",
            ):
                assert not local.shortlist(prefix + single, expected_commit=_COMMIT)


def test_terms_include_numeric_values_and_do_not_join_across_clauses() -> None:
    text = {**_TEXT, "src/ledger.py": _WALLET + "\nLIMIT = 413\n"}
    docs, links = file_passage_terms.build(_catalog(text), text, _digest)
    assert docs and links
    wallet = next(d for d in docs if d.path == "src/ledger.py")
    assert _digest("#413") in wallet.positions
    assert _digest("@loyalty_credit") in wallet.positions
    phrase = file_passage_terms.ranked(docs, ("loyalty credit",), _digest)
    separate = file_passage_terms.ranked(docs, ("loyalty", "credit"), _digest)
    assert phrase[0].score > separate[0].score
    for raw in (b"", b"loyalty_credit", b"loyalty"):
        assert raw not in wallet.positions


def test_invalid_syntax_does_not_leave_a_partial_action_index() -> None:
    text = {**_TEXT, "src/ledger.py": 'def deposit():\n    """never closed'}
    docs, links = file_passage_terms.build(_catalog(text), text, _digest)
    assert not docs and not links


@pytest.mark.parametrize("phrase", ["An X-Change header", "An x-change response header"])
def test_literal_header_stays_on_the_checked_write_path(phrase: str) -> None:
    question = (
        phrase
        + " was added to my response. Where is the filter applied and where does the header disappear?"
    )
    assert file_headers._mentions_write(question)


def test_a_compound_adjective_in_the_report_is_not_a_header_write() -> None:
    note = "An extra-long response added a flag. "
    assert not file_headers._mentions_write(
        note + "Where does the filter fail and where does the header disappear?"
    )
    assert file_headers._mentions_write(
        note + "Where does the filter run and where does it write the header?"
    )


@pytest.mark.parametrize("limit", ["_MAX_TOKENS", "_MAX_FEATURES"])
def test_an_incomplete_feature_index_cannot_return_a_partner(
    limit: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(file_passage_terms, limit, 4)
    view = _catalog(_TEXT).with_sources(_TEXT, expected_commit=_COMMIT)
    assert view and not view._passage_docs and not view._passage_links
    assert not view.shortlist(_REPORT, expected_commit=_COMMIT)


def test_an_unsupported_competitor_blocks_the_comparison() -> None:
    sources = {**_TEXT, "src/another.rb": "refund()\n"}
    docs, links = file_passage_terms.build(_catalog(_TEXT), sources, _digest)
    assert not docs and not links


_LIMITS = [
    "Exclude the checkout layer.",
    "Please exclude the worker.",
    "Please, exclude the worker.",
    "Leave the checkout out.",
    "Please leave the checkout layer out.",
    "Keep the checkout out of the search.",
    "Never open the second module.",
    "I do not want the checkout layer.",
    "Without the checkout layer.",
    "Ignore the first operation.",
    "I don't want the second module.",
    "Exclude the job queue from this.",
    "The second module should be excluded.",
    "The second module is off limits.",
    "No results from the worker.",
    "You must skip the second module.",
    "I want the first module and nothing else.",
    "I am only interested in the second module.",
]


@pytest.mark.parametrize(
    "directive",
    _LIMITS
    + [
        "Answer without opening the ledger.",
        "Work without reading the ledger.",
        "Reply without mentioning the wallet.",
        "Only the wallet is in scope.",
        "I only want the wallet.",
        "I want the wallet only.",
        "Focus only on the wallet.",
        "I need an answer without inspecting my wallet.",
        "I want only the wallet.",
        "The search should cover just the ledger.",
        "The wallet is the only thing in scope.",
        "Answer without an explanation of the checkout.",
        "Only search ledger.py.",
        "Restrict the search to ledger.py.",
        "Leave out the checkout layer.",
        "Limit the review to the wallet.",
        "Just inspect the wallet.",
        "Stay within the ledger.",
        "Search the wallet alone.",
        "Please omit payments.",
        "Use just the wallet.",
    ],
)
def test_a_directive_cannot_be_dropped_from_the_report(directive: str) -> None:
    question = directive + " " + _REPORT
    cat = _catalog(_TEXT, links=[[0, 1, 0, "calls"]])
    view = cat.with_sources(_TEXT, expected_commit=_COMMIT)
    assert view
    assert not view.shortlist(question, expected_commit=_COMMIT)
    assert not file_passages.actions(question)
    assert not cat.source_paths_for(question, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "extra", ["", "\n# shipped\n", "\n" * 120 + "# shipped\n", '\n"""the order shipped"""\n']
)
@pytest.mark.parametrize(
    "questions",
    [
        "Where does checkout validate an order for coupon expiration, and where is the order shipped?",
        "Where does checkout validate the coupon before the credit, and where is the credit encrypted before mailing?",
        "Where is the order shipped, and where does checkout validate an order for coupon expiration?",
    ],
)
def test_a_shared_word_cannot_support_an_unrelated_action(questions: str, extra: str) -> None:
    text = {**_TEXT, "src/ledger.py": _WALLET + extra}
    view = _catalog(text, links=[[0, 1, 0, "calls"]]).with_sources(text, expected_commit=_COMMIT)
    query = _REPORT.partition("Where")[0] + questions
    assert view and not view.shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize("extra", ["", "    # checked current\n", '    log("checked current")\n'])
def test_repeating_the_report_cannot_locate_two_operations(extra: str) -> None:
    query = (
        "My encrypted backups have a rotating key for the same server. "
        "Where is the backup checked and how is the current key chosen?"
    )
    text = {
        "src/store.py": (
            "def save(encrypted_backups, rotating_key, server):\n"
            + extra
            + "    if server:\n        return encrypted_backups[rotating_key]\n"
        ),
        "src/worker.py": "def run():\n    return task()\n",
        "src/reader.py": "def load():\n    return stream()\n",
    }
    source = _catalog(text).with_sources(text, expected_commit=_COMMIT)
    assert source and not source.shortlist(query, expected_commit=_COMMIT)
    text["src/store.py"] = text["src/store.py"].replace(
        "    if server:",
        "    check(encrypted_backups)\n    rotating_key = current_key()\n    if server:",
    )
    source = _catalog(text).with_sources(text, expected_commit=_COMMIT)
    assert source and source.shortlist(query, expected_commit=_COMMIT) == ("src/store.py",)


_DELIVERY = (
    "I finish an audio session with an output monitor attached. "
    "Where does finishing reject a muted session, and when does the monitor receive the recorded samples?"
)
_CALL = "session.audio_monitor(session.recorded_samples)"
_SETUP = (
    "def prepare(session, monitor):\n"
    "    if monitor:\n        session.audio_monitor = monitor\n"
    "        session.recorded_samples = []\n    return session\n"
)
_PUBLISH = (
    "def publish(session):\n    if session.ready:\n        " + _CALL + "\n    return session\n"
)


def _audio(
    statement: str = _CALL,
    query: str = _DELIVERY,
    *,
    setup: str = _SETUP,
    publish: str = _PUBLISH,
    field: str = "recorded_samples",
    split: bool = False,
    named: bool = False,
    suffix: str = "",
) -> tuple[str, ...]:
    text = {
        "src/main.py": (
            "def finish_session(session, monitor):\n"
            "    if session.muted:\n        raise ValueError()\n"
            "    prepare(session, monitor)\n    return publish(session)\n"
        ),
        "src/setup.py": setup.replace("recorded_samples", field),
        "src/result.py": publish.replace(_CALL, statement).replace("recorded_samples", field),
        "src/other.py": "def clean():\n    return None\n",
    }
    if split:
        text["src/main.py"] = text["src/main.py"].replace(
            "    return publish",
            "    return session\n\ndef next_step(session):\n    return publish",
        )
    if suffix:
        text = {
            p: t.replace("prepare", "prepare_" + suffix).replace("publish", "publish_" + suffix)
            for p, t in text.items()
        }
    if named:
        text = {p: t.replace("publish", "receive_samples") for p, t in text.items()}
    catalog = _calls(
        text,
        (
            (0, 0, 1, int(not setup.startswith("def prepare"))),
            (0, int(split), 2, int(not publish.startswith("def publish"))),
        ),
    )
    source = catalog.with_sources(text, expected_commit=_COMMIT)
    assert source
    return source.shortlist(query, expected_commit=_COMMIT)


def test_unnamed_calls_cannot_distinguish_receiving_from_setup() -> None:
    assert not _audio()
    assert _audio(named=True) == ("src/main.py", "src/result.py")
    setting = _DELIVERY.replace("when does the monitor receive", "where does the monitor store")
    assert _audio(_CALL, setting) == ("src/main.py", "src/setup.py")
    assert not _audio(split=True)


@pytest.mark.parametrize(
    "statement",
    [
        "log(session.audio_monitor, session.recorded_samples)",
        "session.audio_monitor(other.recorded_samples)",
        "session.audio_monitor(session.unrelated)",
        "session.new_monitor(session.recorded_samples)",
        _CALL + "\n        session.old_monitor(session.recorded_samples)",
        _CALL + "\n        session.old_monitor( session.recorded_samples )",
        _CALL + "\n        session.old_monitor(session.recorded_samples) # other",
        _CALL + "\n        session.old_monitor(\n            session.recorded_samples\n        )",
        "def unrelated(session):\n            " + _CALL,
        '"""\n' + _CALL + '\n"""',
        "# " + _CALL + "\n        pass",
    ],
)
def test_a_field_mention_cannot_prove_delivery(statement: str) -> None:
    assert not _audio(statement)


@pytest.mark.parametrize(
    "field", ["recorded_count", "rejected_samples", "audio_samples", "recorded_sample_count"]
)
def test_partial_argument_names_cannot_identify_the_input(field: str) -> None:
    assert not _audio(field=field)


@pytest.mark.parametrize(
    "binding",
    [
        "session.AUDIO_MONITOR = monitor",
        "session.audio_monitor = None",
        "session.audio_monitor = other_monitor",
        "audio_monitor = monitor",
        "other.audio_monitor = monitor",
        "session.old_monitor = monitor\n        check(session.audio_monitor)",
    ],
)
def test_the_recipient_must_be_written_on_the_object_holding_the_argument(binding: str) -> None:
    assert not _audio(setup=_SETUP.replace("session.audio_monitor = monitor", binding))


@pytest.mark.parametrize(
    "inputs", ["raw and normalized streams", "encrypted and normalized customer records"]
)
def test_a_qualifier_on_one_argument_cannot_explain_both_inputs(inputs: str) -> None:
    query = _DELIVERY.replace("recorded samples", inputs)
    call = "session.audio_monitor(session.audio, session.normalized_audio)"
    only_one = _SETUP.replace("recorded_samples", "normalized_audio")
    both = only_one.replace("    return session", "        session.audio = []\n    return session")
    assert not _audio(call, query, setup=both)
    assert not _audio(call, query, setup=only_one)


@pytest.mark.parametrize("gap", [0, 4, 16])
@pytest.mark.parametrize(
    "update", ["session.audio_monitor = None", "session . audio_monitor = None"]
)
def test_an_overwritten_recipient_in_any_section_keeps_the_request_open(
    gap: int, update: str
) -> None:
    setup = _SETUP.replace("    return", "\n" * gap + "        " + update + "\n    return")
    assert not _audio(setup=setup)


@pytest.mark.parametrize("before", [False, True])
@pytest.mark.parametrize("reader", [False, True])
def test_an_adjacent_declaration_cannot_supply_the_read_or_write(
    reader: bool, before: bool
) -> None:
    original, fn = (_PUBLISH, "publish") if reader else (_SETUP, "prepare")
    extra = original.replace("def " + fn, "def elsewhere")
    empty = f"def {fn}(session, monitor=None):\n    return session\n"
    source = extra + empty if before else empty + extra
    assert not (_audio(publish=source) if reader else _audio(setup=source))


@pytest.mark.parametrize(
    "case", ["ambiguous", "different", "nested", "absent", "malformed", "named"]
)
def test_local_functions_cannot_explain_the_role_of_an_unnamed_call(case: str) -> None:
    query = (
        "I seal an archive with an attached progress handler. "
        "Where does sealing reject a corrupt archive, and how does the handler accept the summary bytes?"
    )
    recipient = "exceptionHandler" if case == "different" else "progressHandler"
    text = {
        "src/studio.ts": (
            "function sealArchive(archive, handler) {\n"
            "    if (archive.corrupt) throw RejectCorruptArchive();\n"
            "    prepare(archive, handler);\n    return emit(archive);\n}\n"
        ),
        "src/setup.ts": (
            "function prepare(archive, handler) {\n    if (handler) {\n"
            "        archive.progressHandler = handler;\n        archive.summaryBytes = [];\n"
            "    }\n    return archive;\n}\n"
        ),
        "src/result.ts": (
            "function emit(archive) {\n    if (archive.ready) {\n"
            f"        archive.{recipient}!(archive.header, archive.summaryBytes!);\n"
            "    }\n    return archive;\n}\n"
        ),
        "src/other.ts": "function clean() {\n    return false;\n}\n",
    }
    if case in ("nested", "absent", "malformed"):
        text["src/result.ts"] = text["src/result.ts"].replace(
            "if (archive.ready) {", "function unrelated(archive) {"
        )
    if case == "named":
        text = {p: t.replace("emit", "acceptSummaryBytes") for p, t in text.items()}
    rows = [dict(_row(p, t), links=[]) for p, t in text.items()]
    rows[0]["links"] = [[0, 1, 0, "calls"], [0, 2, 0, "calls"]]
    if case in ("nested", "malformed"):
        rows[2]["local_functions"] = {
            "total": 1 if case == "nested" else 2,
            "spans": [[0, "unrelated", 2, 4]],
        }
    catalog = from_files(
        "org",
        "code-a",
        {
            "files": rows,
            "total": len(rows),
            "truncated": False,
            "as_of": {"commit": _COMMIT, "status": "fresh"},
        },
        include_links=True,
    )
    assert catalog
    source = catalog.defer_sources(lambda *_: text, expected_commit=_COMMIT)
    expected = ("src/studio.ts", "src/result.ts") if case == "named" else ()
    assert source and source.shortlist(query, expected_commit=_COMMIT) == expected


def test_wrapping_an_argument_cannot_create_a_second_location() -> None:
    text = {
        **_TEXT,
        "src/payments.py": (
            "def process(order, coupon):\n    configure(\n        RETRY_LIMIT=3,\n    )\n"
            "    if not checkout.validate(coupon.expiration):\n        raise ExpiredCoupon()\n"
            "    return coupon.credit\n"
        ),
        "src/ledger.py": _WALLET.replace(
            "if loyalty_credit:", "if loyalty_credit and RETRY_LIMIT:"
        ),
    }
    local = _catalog(text).with_sources(text, expected_commit=_COMMIT)
    assert local and not local.shortlist(
        "Where" + _REPORT.partition("Where")[2], expected_commit=_COMMIT
    )


@pytest.mark.parametrize("prefix", ["", "The service exits after a failed payment. "])
def test_an_unused_parameter_cannot_complete_a_pair(prefix: str) -> None:
    text = {
        **_TEXT,
        "src/payments.py": _CHECKOUT.replace(
            "    if not", "    RETRY_LIMIT = 3\n    if not"
        ).replace("return deposit(order, coupon.credit)", "return coupon.credit"),
        "src/ledger.py": _WALLET.replace("loyalty_credit):", "loyalty_credit, RETRY_LIMIT):"),
    }
    local = _catalog(text).with_sources(text, expected_commit=_COMMIT)
    assert local and not local.shortlist(
        prefix + "Where" + _REPORT.partition("Where")[2], expected_commit=_COMMIT
    )


@pytest.mark.parametrize("ext", ["c", "tsx", "swift"])
@pytest.mark.parametrize("mixed", [True, False])
def test_an_unusable_action_index_does_not_charge_a_reader(ext: str, mixed: bool) -> None:
    text = {
        **(_TEXT if mixed else {}),
        "src/a." + ext: "void foo(void) {}\n",
        "src/b." + ext: "void bar(void) {}\n",
    }
    catalog = _catalog(text)
    assert catalog.source_paths
    # The separate live preview path may still request source later.
    view = catalog.defer_sources(
        lambda *_: pytest.fail("unnecessary read"), expected_commit=_COMMIT
    )
    assert view and not view.shortlist(_REPORT, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "limit",
    _LIMITS
    + [
        "Only the jobs module is in scope.",
        "Leave out the checkout layer.",
        "I only want the first module.",
        "Use just the jobs module.",
        "Limit this to jobs.",
        "I want an answer without opening my worker.",
    ],
)
async def test_a_live_preview_cannot_override_the_requested_scope(limit: str) -> None:
    from unittest.mock import AsyncMock, Mock

    from loom.code import CodeClient

    from tests.unit.test_sdk_file_sources import _QUEUE, _TWO_STEPS, _preview

    q = limit + " " + _TWO_STEPS
    catalog = _catalog(_QUEUE)
    read = Mock(return_value=_QUEUE)
    deferred = catalog.defer_sources(read, expected_commit=_COMMIT)
    eager = catalog.with_sources(_QUEUE, expected_commit=_COMMIT)
    assert eager and deferred
    for local in deferred, eager:
        agent = Mock(org="org")
        preview = _preview()
        agent.transport.post = AsyncMock(return_value=preview)
        result = await CodeClient(agent).file_selection(q, namespace="code-a", sources=local)
        assert result.preview is preview
        assert not result.shortlist
        read.assert_not_called()
    assert not catalog.source_paths_for(q, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "option",
    [
        "policy=KEEP",
        "response_mode = HOLD",
        "mode=activate",
        "max_items=128",
        "load(policy=KEEP)",
        'label = "in progress"',
        "label='ready'",
    ],
)
@pytest.mark.parametrize(
    "ask",
    [
        "Where does checkout validate an order after the coupon expires?",
        "Where does checkout validate each order and where does the wallet charge it?",
        "Where does checkout validate each order? Which class receives it?",
    ],
)
def test_passage_matching_cannot_verify_a_setting(option: str, ask: str) -> None:
    query = f"When I import a large transaction with {option}, " + ask
    assert not file_passages.question(query)
    assert not file_passages.actions(query)


def test_form_data_is_not_an_assignment_to_a_setting() -> None:
    query = "I see flag=true&flag=&flag=false in the encoded form data sent to the server. Where is the list of booleans converted?"
    assert file_passages.question(query) == "Where is the list of booleans converted"


@pytest.mark.parametrize(
    "statement",
    [
        "policy=KEEP!",
        "policy=KEEP: it failed.",
        "--policy=KEEP.",
        "response-mode=HOLD.",
        "'policy=KEEP'.",
        "checkout.policy=KEEP.",
        'policy = "keep all".',
        "option[enabled]=true.",
        "mode=apply&retry.",
        'label="active&mode=GO".',
        "'label=GO&mode=WAIT'.",
        "mode=ON&mode=OFF.",
        "policy=[]",
        "policy=DROP&retry=true",
        "mode=apply and flag=yes&flag=no.",
    ],
)
@pytest.mark.parametrize("paired", [True, False])
def test_a_setting_cannot_trigger_an_unverified_read(statement: str, paired: bool) -> None:
    from unittest.mock import Mock

    query = "I import a large transaction with " + statement + " "
    query += (
        "Where" + _REPORT.partition("Where")[2]
        if paired
        else "Where does checkout validate the coupon expiration before a credit?"
    )
    cat = _catalog(_TEXT, links=[[0, 1, 0, "calls"]])
    read = Mock(return_value=_TEXT)
    deferred = cat.defer_sources(read, expected_commit=_COMMIT)
    assert deferred and not deferred.shortlist(query, expected_commit=_COMMIT)
    read.assert_not_called()
    eager = cat.with_sources(_TEXT, expected_commit=_COMMIT)
    assert eager and not eager.shortlist(query, expected_commit=_COMMIT)


@pytest.mark.parametrize("suffix", ["samples", "monitor", "session", "receive"])
def test_shared_helper_words_cannot_disambiguate_delivery(suffix: str) -> None:
    assert not _audio(suffix=suffix)


def test_reported_recipient_can_have_a_modifier_and_repeat_the_input() -> None:
    query = _DELIVERY.replace("the monitor receive", "the output monitor receive")
    assert not _audio(query=query)
    assert not _audio(
        query=query.replace("monitor attached", "monitor attached for recorded samples")
    )


@pytest.mark.parametrize(
    "phrase", ["monitor  receive", "output-monitor receive", "output   monitor   receive"]
)
def test_spacing_cannot_turn_ambiguous_delivery_into_an_answer(phrase: str) -> None:
    assert not _audio(query=_DELIVERY.replace("monitor receive", phrase))


def test_repeated_spellings_keep_each_offset_and_the_preceding_term() -> None:
    memo: dict[str, file_passage_terms._Spelling] = {}
    line = "Api apiKey 42 planÉ x_id apiKey"
    want = [
        ("api", 0),
        ("@apikey", 4),
        ("api", 4),
        (":api key", 4),
        ("key", 4),
        ("#42", 11),
        ("@plané", 14),
        (":key plan", 14),
        ("plan", 14),
        ("@x_id", 20),
        (":plan id", 20),
        ("id", 20),
        ("@apikey", 25),
        (":id api", 25),
        ("api", 25),
        (":api key", 25),
        ("key", 25),
    ]
    for _ in range(2):
        assert list(file_passage_terms._tokens(line, memo)) == want
    assert len(memo) == 4


def test_passage_cache_stays_bounded_when_spellings_change(monkeypatch: pytest.MonkeyPatch) -> None:
    memo: dict[str, file_passage_terms._Spelling] = {}
    line = "orderID account_id TaxRate orderID"
    expected = list(file_passage_terms._tokens(line, {}))
    monkeypatch.setattr(file_passage_terms, "_MEMO_WORDS", 2)
    assert list(file_passage_terms._tokens(line, memo)) == expected
    assert len(memo) <= 2


@pytest.mark.parametrize("extension", [".js", ".ts"])
def test_a_method_declaration_cannot_confirm_a_role_call(extension: str) -> None:
    files = {
        "src/tax" + extension: "class Tax { Calculator() {} }\n",
        "src/bill" + extension: "function charge(x) { return new Calculator(x) }\n",
    }
    docs, _ = file_passage_terms.build(_catalog(files), files, _digest)
    calls = {d.path: d.routines for d in docs}
    assert not calls["src/tax" + extension]
    assert calls["src/bill" + extension][0].role_calls == {(_digest("calculator"), 0)}


@pytest.mark.parametrize(
    ("path", "source"),
    [
        ("tax.py", b"def charge():\n    return tax.Calculator(amount())\n"),
        ("tax.ts", b"function charge() {\n return new tax.Calculator(amount()) }\n"),
        ("tax.go", b"package tax\nfunc charge() { pricing.Calculator(amount()) }\n"),
        ("Tax.java", b"class Tax { void charge() {\n new Calculator(amount()); } }\n"),
        ("Tax.java", b"class Tax { void charge() { new billing.Calculator(amount()); } }"),
        ("Tax.java", b"class Tax { void charge() { new Calculator<>(amount()); } }"),
        ("Tax.java", b"class Tax { void charge() { new billing.Calculator<Fee>(amount()); } }"),
    ],
)
def test_a_role_call_and_nested_call_share_a_routine(path: str, source: bytes) -> None:
    (routine,) = file_passage_terms._role_evidence(path, source, _digest)
    assert routine.role_calls == {(_digest("calculator"), 0)}
    assert routine.action_uses == {(_digest("amount"), 0, "call")}


@pytest.mark.parametrize("name", ["Other<Calculator>", "Calculator<Fee>.Other"])
def test_a_type_argument_or_qualifier_is_not_the_constructor(name: str) -> None:
    source = f"class Tax {{ void charge() {{ new {name}(amount()); }} }}".encode()
    assert not file_passage_terms._role_evidence("Tax.java", source, _digest)


def test_only_role_candidates_need_a_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    source = b"def charge(): return Calculator(amount)"
    assert not file_passage_terms._role_evidence("tax.py", source + b"\nif (", _digest)
    requested = []

    def unavailable(extension: str) -> None:
        requested.append(extension)

    monkeypatch.setattr(file_passage_terms, "_parser", unavailable)
    docs, _ = file_passage_terms.build(_catalog(_TEXT), _TEXT, _digest)
    assert docs and not requested
    assert not file_passage_terms._role_evidence("tax.py", source, _digest)
    assert requested == [".py"]
