"""Distinguish a Python class in a report from the class named in a question."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from tests.unit.test_sdk_file_scoped_pairs import _COMMIT, _PAIR, _catalog, _listing

_PAGE = """class OrderPage:
    def submit(self, basket):
        return basket.submit()
"""
_SERVICE = """class TaxService:
    def record_charge(self, charge):
        if charge.pending:
            return self.store(charge.amount)
        return None
"""

_FILES = dict(zip(_PAIR, (_PAGE, _SERVICE), strict=True))
_ASK = "Where does TaxService record the pending charge?"
_REPORT = "My OrderPage returns a receipt."
_TEST = "In an OrderPage test, sending a pending charge records the amount but sending an empty one does nothing."
_AGAIN = "Where does TaxService make this distinction?"


@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.parametrize(
    "query",
    [
        f"{_ASK} {_REPORT}",
        f"{_TEST} {_AGAIN}",
        f"In an OrderPage test, sending the last charge entry sets a pending amount. {_AGAIN}",
        "My basket has a pending charge, but the amount is missing in my OrderPage test. Can you point me to the part of TaxService that records the charge?",
        "I registered an OrderPage for a new account. Which part of TaxService records the pending charge?",
    ],
)
def test_the_class_with_the_requested_action_supplies_the_file(query: str, deferred: bool) -> None:
    c = _catalog(_listing(_FILES))
    reader = Mock(return_value=_FILES)
    local = (
        c.defer_sources(reader, expected_commit=_COMMIT)
        if deferred
        else c.with_sources(_FILES, expected_commit=_COMMIT)
    )
    assert local
    assert not c.shortlist(query, expected_commit=_COMMIT)
    assert not local.shortlist(query, expected_commit="b" * 40)
    reader.assert_not_called()
    assert local.shortlist(query, expected_commit=_COMMIT) == (_PAIR[1],)
    if deferred:
        reader.assert_called_once_with(_COMMIT, c.source_paths)


def test_a_titlecase_name_identifies_a_class_in_the_subject_position() -> None:
    files = {**_FILES, _PAIR[1]: _SERVICE.replace("TaxService", "Ledger")}
    c = _catalog(_listing(files))
    local = c.with_sources(files, expected_commit=_COMMIT)
    assert local
    query = "I registered an OrderPage for a new account. Which part of Ledger records the pending charge?"
    assert local.shortlist(query, expected_commit=_COMMIT) == (_PAIR[1],)


@pytest.mark.parametrize(
    "query",
    [
        f"{_ASK} Please locate OrderPage.",
        f"{_ASK} My OrderPage is also required.",
        f"{_ASK} My OrderPage returns a receipt and I want the source.",
        f"{_ASK} My OrderPage returns a receipt, then show its caller.",
        f"{_ASK} My OrderPage in a different package returns a receipt.",
        f"{_ASK} My OrderPage tests return a receipt.",
        f"{_ASK} My OrderPage returns a receipt. Locate its caller.",
        f"Where does TaxService record the pending charge in tests? {_REPORT}",
        f"Where does TaxService never record the pending charge? {_REPORT}",
        f"Where does TaxService record the pending charge and print the amount? {_REPORT}",
        f"Where does TaxService record the pending charge on another branch? {_REPORT}",
        f"Where do callers of TaxService record the pending charge? {_REPORT}",
        f"Where does TaxService submit a basket? {_REPORT}",
        f"Where does TaxService issue a refund? {_REPORT}",
        f"{_TEST} Where does TaxService send the refund?",
        f"{_TEST} Where does TaxService record the pending charge except in billing?",
    ],
)
def test_another_action_or_scope_cannot_be_discarded(query: str) -> None:
    c = _catalog(_listing(_FILES))
    local = c.with_sources(_FILES, expected_commit=_COMMIT)
    assert local
    assert local.shortlist(query, expected_commit=_COMMIT) != (_PAIR[1],)


def test_terms_outside_a_direct_method_do_not_verify_the_action() -> None:
    files = {
        **_FILES,
        _PAIR[
            1
        ]: "class TaxService:\n    def process(self, item):\n        # record a pending charge\n        return item\n",
    }
    c = _catalog(_listing(files))
    local = c.with_sources(files, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(f"{_ASK} {_REPORT}", expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "question",
    [
        "Where does TaxService delete the pending charge?",
        "Where does TaxService store the pending charge in legacy?",
        "Where does TaxService charge the pending record?",
        "Where does TaxService email that receipt?",
        "Where does TaxService record the pending charge with its caller?",
        "Where does TaxService record the pending charge on staging?",
    ],
)
def test_two_shared_terms_cannot_supply_a_different_action(question: str) -> None:
    files = _FILES
    c = _catalog(_listing(files))
    local = c.with_sources(files, expected_commit=_COMMIT)
    assert local
    assert local.shortlist(f"{question} {_REPORT}", expected_commit=_COMMIT) != (_PAIR[1],)


def test_an_explicit_decision_needs_a_matching_condition() -> None:
    question = "Where does TaxService decide to round the final charge in retail mode? My OrderPage returns a receipt."
    for name, expected in [("retail", (_PAIR[1],)), ("wholesale", ())]:
        files = {
            **_FILES,
            _PAIR[1]: _SERVICE.replace("charge.pending", "charge." + name).replace(
                "store", "round"
            ),
        }
        c = _catalog(_listing(files))
        local = c.with_sources(files, expected_commit=_COMMIT)
        assert local and local.shortlist(question, expected_commit=_COMMIT) == expected


@pytest.mark.parametrize("part", ["class", "method"])
def test_verify_both_class_and_method_spans(part: str) -> None:
    rows = _listing(_FILES)
    entry = rows[1]["declarations"][int(part == "method")]
    entry["end_line"] -= 1
    c = _catalog(rows)
    local = c.with_sources(_FILES, expected_commit=_COMMIT)
    assert local and not local.shortlist(f"{_ASK} {_REPORT}", expected_commit=_COMMIT)


def test_both_requested_classes_are_retained() -> None:
    c = _catalog(_listing(_FILES))
    local = c.with_sources(_FILES, expected_commit=_COMMIT)
    assert local
    question = (
        "Where does OrderPage submit a basket and where does TaxService record a pending charge?"
    )
    assert local.shortlist(question, expected_commit=_COMMIT) == _PAIR


@pytest.mark.parametrize(
    "query",
    [
        "Where does TaxService delete that charge? My OrderPage shows a pending charge.",
        "Where does TaxService record a pending refund? My OrderPage returns a receipt.",
        "Where does TaxService store a pending refund? My OrderPage returns a receipt.",
        "Where does TaxService record the pending charge? I registered an OrderPage and I request its code.",
        "Where does TaxService record the pending charge? My OrderPage class in legacy returns a receipt.",
        "Where does TaxService record the pending charge? I registered an OrderPage on staging.",
    ],
)
def test_a_pronoun_modifier_or_second_request_does_not_prove_the_action(query: str) -> None:
    c = _catalog(_listing(_FILES))
    local = c.with_sources(_FILES, expected_commit=_COMMIT)
    assert local and local.shortlist(query, expected_commit=_COMMIT) != (_PAIR[1],)


def test_the_condition_and_operation_have_to_agree() -> None:
    files = {**_FILES, _PAIR[1]: _SERVICE.replace("pending", "retail")}
    c = _catalog(_listing(files))
    local = c.with_sources(files, expected_commit=_COMMIT)
    q = "Where does TaxService decide to round the final charge in retail mode? My OrderPage returns a receipt."
    assert local and not local.shortlist(q, expected_commit=_COMMIT)


@pytest.mark.parametrize("key", ["round", "label", "skip_rounding", "last_round"])
def test_a_default_option_can_name_the_action(key: str) -> None:
    service = _SERVICE.replace("pending", "retail").replace(
        "return self.store(charge.amount)", f"charge.options.setdefault('{key}', 1)"
    )
    files = {**_FILES, _PAIR[1]: service}
    c = _catalog(_listing(files))
    local = c.with_sources(files, expected_commit=_COMMIT)
    q = "Where does TaxService decide to round the charge in retail mode? My OrderPage returns a receipt."
    assert local
    assert local.shortlist(q, expected_commit=_COMMIT) == ((_PAIR[1],) if key == "round" else ())


def test_a_bare_return_is_not_a_guarded_action() -> None:
    files = {
        **_FILES,
        _PAIR[1]: _SERVICE.replace("return self.store(charge.amount)", "return").replace(
            "pending", "retail"
        ),
    }
    c = _catalog(_listing(files))
    local = c.with_sources(files, expected_commit=_COMMIT)
    assert local
    q = "Where does TaxService decide to store the charge in retail mode? My OrderPage returns a receipt."
    assert not local.shortlist(q, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "text",
    [
        "write  to the log",
        "deal  with a pending charge",
        "record a refund when I pay a charge",
        "record a refund in pending mode",
        "record a charge for a customer",
        "record a refund using a charge",
    ],
)
def test_a_modifier_cannot_change_the_requested_object(text: str) -> None:
    c = _catalog(_listing(_FILES))
    local = c.with_sources(_FILES, expected_commit=_COMMIT)
    assert local
    assert local.shortlist(f"Where does TaxService {text}? {_REPORT}", expected_commit=_COMMIT) != (
        _PAIR[1],
    )


def test_a_called_method_has_a_verb_and_an_object() -> None:
    files = {
        **_FILES,
        _PAIR[
            1
        ]: "class TaxService:\n    def process(self,item):\n        return self.record_charge(item)\n",
    }
    c = _catalog(_listing(files))
    local = c.with_sources(files, expected_commit=_COMMIT)
    assert local
    question = f"Where does TaxService record the charge? {_REPORT}"
    assert local.shortlist(question, expected_commit=_COMMIT) == (_PAIR[1],)
    assert not local.shortlist(
        question.replace("record the charge", "charge the record"), expected_commit=_COMMIT
    )


def test_the_first_word_of_a_guarded_call_must_supply_the_verb() -> None:
    files = {
        **_FILES,
        _PAIR[1]: _SERVICE.replace("pending", "retail").replace("self.store", "self.skip_rounding"),
    }
    c = _catalog(_listing(files))
    local = c.with_sources(files, expected_commit=_COMMIT)
    q = "Where does TaxService decide to round the final charge in retail mode? My OrderPage returns a receipt."
    assert local and not local.shortlist(q, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "action",
    [
        "record a refund whenever I pay a charge",
        "record a refund upon receiving a charge",
        "record the total for another charge",
        "record the completed charge",
        "record the charge upon review",
        "record the amount until the charge",
        "record the pending charge alongside the balance",
    ],
)
def test_the_object_phrase_must_be_complete(action: str) -> None:
    c = _catalog(_listing(_FILES))
    local = c.with_sources(_FILES, expected_commit=_COMMIT)
    assert local and local.shortlist(
        f"Where does TaxService {action}? {_REPORT}", expected_commit=_COMMIT
    ) != (_PAIR[1],)


@pytest.mark.parametrize(
    "report",
    [
        "I registered an OrderPage as of main.",
        "In an OrderPage test, sending a charge returns a receipt on HEAD.",
        "I added an OrderPage against the current tag.",
    ],
)
def test_a_test_or_setup_step_can_restrict_the_revision(report: str) -> None:
    c = _catalog(_listing(_FILES))
    local = c.with_sources(_FILES, expected_commit=_COMMIT)
    assert local and local.shortlist(f"{_ASK} {report}", expected_commit=_COMMIT) != (_PAIR[1],)


@pytest.mark.parametrize("article", ["its", "the"])
def test_an_implicit_option_keeps_the_condition(article: str) -> None:
    files = {
        **_FILES,
        _PAIR[1]: _SERVICE.replace("pending", "retail").replace("self.store", "self.round"),
    }
    c = _catalog(_listing(files))
    local = c.with_sources(files, expected_commit=_COMMIT)
    q = f"Where does TaxService decide to round the charge in retail mode when I leave rounding at {article} default? {_REPORT}"
    assert local and local.shortlist(q, expected_commit=_COMMIT) == (_PAIR[1],)


@pytest.mark.parametrize(
    "statement,accepted",
    [
        ("self.items[entry] = self.items.pop(entry)", True),
        ("entry = self.moves.pop()", False),
        ("self.items[entry] = self.removed.pop(entry)", False),
        ("self.items[entry] = self.items.pop(other)", False),
        ("self.items[entry] = self.items.pop(entry, None)", False),
    ],
)
def test_moving_entries_requires_a_write_back_to_the_same_key(
    statement: str, accepted: bool
) -> None:
    source = f"""class MoveStack:
    def undo(self):
        for entry in self.moves:
            {statement}
        return entry
"""
    files = {**_FILES, _PAIR[1]: source}
    c = _catalog(_listing(files))
    local = c.with_sources(files, expected_commit=_COMMIT)
    query = "Where does MoveStack move older entries behind the newer one? My OrderPage returns a receipt."
    assert local
    assert local.shortlist(query, expected_commit=_COMMIT) == ((_PAIR[1],) if accepted else ())
    assert not local.shortlist(query.replace("newer one", "refunded one"), expected_commit=_COMMIT)
    other = query.replace("older entries", "older refund entries")
    assert not local.shortlist(other, expected_commit=_COMMIT)
    assert not local.shortlist(query.replace("older", "customer"), expected_commit=_COMMIT)


@pytest.mark.parametrize("obj,accepted", [("charge amount", True), ("refund amount", False)])
def test_a_decision_needs_evidence_for_the_whole_object(obj: str, accepted: bool) -> None:
    service = _SERVICE.replace("pending", "retail").replace("self.store", "self.round")
    files = {**_FILES, _PAIR[1]: service}
    c = _catalog(_listing(files))
    local = c.with_sources(files, expected_commit=_COMMIT)
    query = f"Where does TaxService decide to round the {obj} in retail mode? My OrderPage returns a receipt."
    assert local
    assert local.shortlist(query, expected_commit=_COMMIT) == ((_PAIR[1],) if accepted else ())


@pytest.mark.parametrize(
    "question",
    [
        _ASK,
        "Where does TaxService decide to round the charge in retail mode?",
    ],
)
def test_unrelated_calls_cannot_supply_an_action_object(question: str) -> None:
    source = """class TaxService:
    def process(self, charge, refund):
        if charge.pending:
            return self.cancel_charge(charge)
        if charge.retail:
            return self.round_refund(refund)
        return self.record_refund(refund)
"""
    files = {**_FILES, _PAIR[1]: source}
    c = _catalog(_listing(files))
    local = c.with_sources(files, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(f"{question} {_REPORT}", expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "extra", ["the failing method has to be listed", "I would appreciate its method"]
)
def test_a_report_about_a_test_cannot_hide_a_second_request(extra: str) -> None:
    report = f"In an OrderPage test, sending a charge fails and {extra} as well."
    c = _catalog(_listing(_FILES))
    local = c.with_sources(_FILES, expected_commit=_COMMIT)
    assert local and local.shortlist(f"{report} {_ASK}", expected_commit=_COMMIT) != (_PAIR[1],)


@pytest.mark.parametrize(
    "name,steps,task",
    [
        (
            "ChargeService",
            "if refund.retail: return self.round_refund(refund)",
            "decide to round the charge in retail mode",
        ),
        (
            "TaxService",
            "self.cancel_refund(refund.pending)\n        return self.record_completed_charge(charge)",
            "record the pending charge",
        ),
        (
            "TaxService",
            "self.cancel_refund(refund)\n        return self.record_charge_amount(charge.amount)",
            "record the refund amount",
        ),
        (
            "MoveStack",
            "for entry in self.moves: self.archive(entry)\n        self.options[key] = self.options.pop(key)",
            "move older entries behind the newer one",
        ),
    ],
)
def test_a_qualifier_or_class_cannot_identify_an_unrelated_action(
    name: str, steps: str, task: str
) -> None:
    source = f"class {name}:\n    def process(self, key, charge, refund):\n        {steps}\n"
    files = {**_FILES, _PAIR[1]: source}
    c = _catalog(_listing(files))
    local = c.with_sources(files, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(f"Where does {name} {task}? {_REPORT}", expected_commit=_COMMIT)


@pytest.mark.parametrize(
    "step,action",
    [
        (
            "if charge.retail: return self.round(charge)",
            "decide to round the charge in retail mode when I leave currency at its default",
        ),
        (
            "if charge.retail: return self.store(charge.amount)",
            "decide to store the charge in retail mode when I leave formatting at its default",
        ),
        (
            "return self.record_completed_charge(charge, include_pending_refunds=False)",
            "record the pending charge",
        ),
        ("return self.record_charge_amount(charge.amount, refund.id)", "record the refund amount"),
        (
            "if charge.retail: return self.round_charge_amount(charge.amount, refund.id)",
            "decide to round the refund amount in retail mode",
        ),
    ],
)
def test_separate_operands_cannot_supply_one_qualified_object(step: str, action: str) -> None:
    source = f"class TaxService:\n    def process(self, charge, refund):\n        {step}\n"
    files = {**_FILES, _PAIR[1]: source}
    c = _catalog(_listing(files))
    local = c.with_sources(files, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(
        f"Where does TaxService {action}? {_REPORT}", expected_commit=_COMMIT
    )


def test_an_observation_in_a_test_needs_evidence_beyond_the_test_itself() -> None:
    service = """class TaxService:
    def test_delivery(self, test):
        if test:
            return self.send_email()
"""
    files = {**_FILES, _PAIR[1]: service}
    c = _catalog(_listing(files))
    local = c.with_sources(files, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(f"{_TEST} {_AGAIN}", expected_commit=_COMMIT)


def test_a_condition_requires_the_modifier_on_the_same_operand() -> None:
    source = """class TaxService:
    def record_charge(self, charge, refund):
        if refund.pending and charge.completed:
            return self.save(charge)
"""
    files = {**_FILES, _PAIR[1]: source}
    c = _catalog(_listing(files))
    local = c.with_sources(files, expected_commit=_COMMIT)
    assert local
    assert not local.shortlist(f"{_ASK} {_REPORT}", expected_commit=_COMMIT)


@pytest.mark.parametrize("source_name,accepted", [("items", True), ("other", False)])
def test_compare_only_keys_selected_from_the_reordered_mapping(
    source_name: str, accepted: bool
) -> None:
    service = f"""class MoveStack:
    def move(self, entry, item):
        self.items[entry] = item
        keys = [key for key in self.{source_name} if len(key) < len(entry)]
        for header in keys:
            self.items[header] = self.items.pop(header)
"""
    files = {**_FILES, _PAIR[1]: service}
    c = _catalog(_listing(files))
    local = c.with_sources(files, expected_commit=_COMMIT)
    question = f"Where does MoveStack move shorter entries behind the longer one? {_REPORT}"
    assert local
    assert local.shortlist(question, expected_commit=_COMMIT) == ((_PAIR[1],) if accepted else ())


@pytest.mark.parametrize(
    "obj,valid",
    [
        ("pending entries", False),
        ("completed refunds", False),
        ("pending refunds", True),
        ("completed entries", True),
    ],
)
@pytest.mark.parametrize(
    "source",
    [
        """class MoveStack:
    def move(self, completed_entry, item):
        self.items[completed_entry] = item
        keys = [key for key in self.items if len(key) < len(completed_entry)]
        for pending_refund in keys:
            self.items[pending_refund] = self.items.pop(pending_refund)
""",
        """class MoveStack:
    def move(self, pending_refund, completed_entry):
        self.refunds[pending_refund] = self.refunds.pop(pending_refund)
        self.entries[completed_entry] = self.entries.pop(completed_entry)
""",
    ],
)
def test_a_modifier_has_to_qualify_the_key_being_moved(obj: str, valid: bool, source: str) -> None:
    files = {**_FILES, _PAIR[1]: source}
    c = _catalog(_listing(files))
    local = c.with_sources(files, expected_commit=_COMMIT)
    question = f"Where does MoveStack move older {obj} behind the newer one? {_REPORT}"
    assert local
    assert local.shortlist(question, expected_commit=_COMMIT) == ((_PAIR[1],) if valid else ())


@pytest.mark.parametrize(
    "label, valid",
    [
        ("CSV records", False),
        ("JSON entries", False),
        ("CSV entries", True),
        ("JSON records", True),
    ],
)
@pytest.mark.parametrize("protocols", [False, True])
def test_acronyms_cannot_cross_reinsertions(label: str, valid: bool, protocols: bool) -> None:
    source = """class MoveStack:
    def move(self, csv_entry, json_record):
        self.entries[csv_entry] = self.entries.pop(csv_entry)
        self.records[json_record] = self.records.pop(json_record)
"""
    if protocols:
        source = source.replace("csv", "http").replace("json", "https")
        label = label.replace("CSV", "HTTP").replace("JSON", "HTTPS")
    files = {**_FILES, _PAIR[1]: source}
    local = _catalog(_listing(files)).with_sources(files, expected_commit=_COMMIT)
    question = f"Where does MoveStack move older {label} behind the newer one? {_REPORT}"
    assert local and local.shortlist(question, expected_commit=_COMMIT) == (
        (_PAIR[1],) if valid else ()
    )


@pytest.mark.parametrize(
    "table, value, valid",
    [
        ("items", "entry", True),
        ("older", "entry", False),
        ("_items", "entry", False),
        ("items2", "entry", False),
        ("Items", "entry", False),
        ("items", "record", False),
    ],
)
@pytest.mark.parametrize("protocol", ["http", "https"])
def test_an_acronym_can_name_a_value_checked_against_the_same_key(
    table: str, value: str, valid: bool, protocol: str
) -> None:
    source = f"""class MoveStack:
    def move(self, entry):
        self.items[entry] = self.items.pop(entry)

    def find(self, {protocol}):
        for entry, record in self.{table}.items():
            if {protocol}.contains({value}):
                return record
"""
    files = {**_FILES, _PAIR[1]: source}
    local = _catalog(_listing(files)).with_sources(files, expected_commit=_COMMIT)
    assert local
    for label in ("HTTP", "HTTPS"):
        question = (
            f"Where does MoveStack move older {label} entries behind the newer one? {_REPORT}"
        )
        assert local.shortlist(question, expected_commit=_COMMIT) == (
            (_PAIR[1],) if valid and label == protocol.upper() else ()
        )


def test_a_formatting_default_can_describe_a_guarded_indent() -> None:
    service = _SERVICE.replace("pending", "retail").replace("self.store", "self.indent")
    files = {**_FILES, _PAIR[1]: service}
    local = _catalog(_listing(files)).with_sources(files, expected_commit=_COMMIT)
    q = f"Where does TaxService decide to indent the charge in retail mode when I leave formatting at its default? {_REPORT}"
    assert local and local.shortlist(q, expected_commit=_COMMIT) == (_PAIR[1],)


@pytest.mark.parametrize("protocol", ["http", "https"])
def test_a_guard_keeps_the_exact_protocol_on_its_operand(protocol: str) -> None:
    service = f"""class RequestLogger:
    def emit(self, {protocol}_request):
        if self.debug:
            return self.log({protocol}_request)
"""
    files = {**_FILES, _PAIR[1]: service}
    catalog = _catalog(_listing(files))
    for local in (
        catalog.with_sources(files, expected_commit=_COMMIT),
        catalog.defer_sources(Mock(return_value=files), expected_commit=_COMMIT),
    ):
        assert local
        for label in ("HTTP", "HTTPS"):
            query = f"Where does RequestLogger decide to log the {label} request in debug mode? {_REPORT}"
            expected = (_PAIR[1],) if label == protocol.upper() else ()
            assert local.shortlist(query, expected_commit=_COMMIT) == expected


@pytest.mark.parametrize("owner, protocol", [("HTTP", "https"), ("HTTPS", "http")])
@pytest.mark.parametrize("generic", [True, False])
def test_an_explicit_domain_takes_precedence_over_the_owner(
    owner: str, protocol: str, generic: bool
) -> None:
    name = "options" if generic else f"{protocol}_options"
    service = f"""class {owner}Logger:
    def emit(self, {name}):
        if self.debug:
            {name}.setdefault("log", True)
"""
    files = {**_FILES, _PAIR[1]: service}
    catalog = _catalog(_listing(files))
    for local in (
        catalog.with_sources(files, expected_commit=_COMMIT),
        catalog.defer_sources(Mock(return_value=files), expected_commit=_COMMIT),
    ):
        assert local
        for label in ("HTTP", "HTTPS"):
            query = f"Where does {owner}Logger decide to log {label} in debug mode? {_REPORT}"
            expected = (_PAIR[1],) if label == (owner if generic else protocol.upper()) else ()
            assert local.shortlist(query, expected_commit=_COMMIT) == expected


@pytest.mark.parametrize(
    "statement",
    [
        'self.https[0].options.setdefault("log", True)',
        'self.https().options.setdefault("log", True)',
        'options.setdefault("log", self.https[0])',
        'options.setdefault("log", self.https())',
        'options.setdefault("log", f"{self.https}")',
    ],
)
def test_a_partial_operand_cannot_inherit_the_class_domain(statement: str) -> None:
    service = f"""class HTTPLogger:
    def emit(self, options):
        if self.debug:
            {statement}
"""
    files = {**_FILES, _PAIR[1]: service}
    catalog = _catalog(_listing(files))
    for local in (
        catalog.with_sources(files, expected_commit=_COMMIT),
        catalog.defer_sources(Mock(return_value=files), expected_commit=_COMMIT),
    ):
        assert local
        query = f"Where does HTTPLogger decide to log HTTP in debug mode? {_REPORT}"
        assert not local.shortlist(query, expected_commit=_COMMIT)
