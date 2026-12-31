"""A local reading plan selects source ranges without exposing the source."""

from __future__ import annotations

from collections import defaultdict

import pytest
from loom import file_reading
from loom.file_reading import ReadingRange, reading_ranges


def _selected(texts: dict[str, str], question: str) -> dict[str, set[int]]:
    intervals = reading_ranges(question, texts)
    assert intervals == reading_ranges(question, texts)
    by_path: dict[str, set[int]] = defaultdict(set)
    size = 0
    for row in intervals:
        lines = texts[row.path].split("\n")
        assert row.start_line > max(by_path[row.path], default=0)
        assert row.start_line <= row.end_line <= len(lines) - int(not lines[-1])
        if not by_path[row.path]:
            size += len(row.path.encode()) + 1
        else:
            size += 4
        for n in range(row.start_line, row.end_line + 1):
            by_path[row.path].add(n)
            size += len(f"{n}\t{lines[n - 1]}\n".encode())
    assert sum(map(len, by_path.values())) <= 96
    assert size <= 4800
    return dict(by_path)


def test_short_helper_survives_a_busy_first_file() -> None:
    sender = "def send_delivery(order):\n    return post(order)\n"
    texts = {"queue.py": sender * 80, "net.py": "def post(x):\r\n    return client.write(x)"}
    found = _selected(texts, "How does the queue send a delivery?")
    assert list(found) == list(texts)
    assert found["net.py"] == {1, 2}
    assert {1, 2} <= found["queue.py"]


def test_a_long_docstring_cannot_separate_the_signature_from_a_short_body() -> None:
    docs = (
        '    """Cancel a pending reservation.\n'
        + ("    A reservation with changes.\n" * 60)
        + '    """\n'
    )
    source = (
        "def cancel_reservation(booking):\n"
        + docs
        + "    if booking.pending:\n        release(booking)\n    return booking\n"
    )
    words = "How does cancel_reservation release a pending booking?"
    hits = _selected({"cancel.py": source}, words)
    assert {1, 64, 65, 66} <= hits["cancel.py"]
    assert len(hits["cancel.py"]) < 20


@pytest.mark.parametrize(
    "description",
    [
        "    A reservation with changes. " * 180 + "\n",
        "    A reservation may be canceled when the customer changes their mind.\n" * 24,
    ],
)
def test_a_short_file_can_still_exceed_its_share_of_the_bytes(description: str) -> None:
    text = (
        'def cancel_reservation(booking):\n    """Cancel a pending reservation.\n'
        + description
        + '    """\n    if booking.pending:\n        release(booking)\n    return booking\n'
    )
    sources = {
        "orders.py": text,
        "billing.py": "def release(booking):\n    return booking.unlock()\n",
        "client.py": "def cancel(booking):\n    return cancel_reservation(booking)\n",
    }
    plan = _selected(sources, "How does cancel_reservation release a pending booking?")
    last = text.count("\n")
    assert {1, last - 2, last - 1, last} <= plan["orders.py"]
    assert list(plan) == list(sources)


@pytest.mark.parametrize("br", ["", "\n"])
def test_a_wide_description_can_use_just_one_or_two_lines(br: str) -> None:
    text = (
        'def cancel_reservation(booking):\n    """'
        + "Description. " * 430
        + br
        + '"""\n    if booking.pending:\n        release(booking)\n    return booking\n'
    )
    plan = _selected({"orders.py": text}, "How does cancel_reservation release a pending booking?")
    last = text.count("\n")
    assert {1, last - 2, last - 1, last} <= plan["orders.py"]


@pytest.mark.parametrize("comments", [0, 1, 4])
def test_a_late_result_keeps_the_declaration_after_its_comments(comments: int) -> None:
    text = (
        "# Count items.\n" * comments
        + "def process(items):\n"
        + "    total += 1\n" * 70
        + "    return send_order(items)\n"
    )
    plan = _selected({"app.py": text}, "Where is the order sent?")
    assert {comments + 1, comments + 72} <= plan["app.py"]


def test_empty_space_cannot_stand_in_for_an_oversized_line() -> None:
    source = '\ndata = "' + "a" * 4900 + '"\n'
    assert not reading_ranges("Where is saveInvoice called?", {"store.py": source})


@pytest.mark.parametrize("prefix", ["f", "fr", "RF"])
def test_an_interpolation_can_execute_a_call(prefix: str) -> None:
    source = (
        "def process(ticket):\n    "
        + prefix
        + '"""\n    {charge(ticket)}\n    """\n    return True\n'
        + "\n" * 40
    )
    assert 3 in _selected({"orders.py": source}, "Where does charge run?")["orders.py"]


def test_a_java_constructor_call_keeps_the_caller() -> None:
    sources = {
        "src/App.java": "\n" * 40 + "class App { void run() { new Worker(); } }",
        "src/Worker.java": "\n" * 40 + "class Worker { Worker() { applyRetryDelay(); } }",
    }
    assert _selected(sources, "Where is the retry delay?") == {p: {41} for p in sources}


def test_headers_share_the_byte_limit_without_displacing_short_source_lines() -> None:
    sources = {p + ".py": "total = 3\n" * 32 for p in "abc"}
    assert _selected(sources, "Where is the total?") == {p: set(range(1, 33)) for p in sources}


def test_a_named_routine_keeps_a_second_check_of_the_same_field() -> None:
    source = (
        "# Ship this package under the terms of the default license.\n"
        + "import calendar\n" * 30
        + "def prepare_batch(batch):\n"
        "    if batch.deadline is None:\n"
        "        batch.deadline = default_deadline()\n"
        + "    inspect(batch)\n"
        * 52
        + "    for item in batch:\n"
        "        if item.deadline is None:\n"
        "            item.deadline = batch.deadline\n"
        "        enqueue(item)\n"
        "\ndef ship_package():\n    return terms.deadline\n"
    )
    question = (
        "What default deadline does prepare_batch set? Under what terms is the deadline copied?"
    )
    selected = _selected({"jobs.py": source}, question)["jobs.py"]
    assert selected == set(range(1, 91)) | {92, 93}


def test_overlapping_matches_leave_room_for_the_later_branch_body() -> None:
    source = (
        "def archive(entries):\n"
        + "    prepare()\n" * 18
        + "    if entries.expired:\n"
        + "        release_expired()\n" * 6
        + "    if entries.pending:\n"
        + "        archive_pending()\n" * 13
        + "    flush()\n" * 17
        + "    receipt = issue()\n"
        "    if not receipt.label:\n"
        "        receipt.label = derive(\n"
        "            receipt.serial,\n"
        "            clock(),\n"
        "        )\n"
        "    return receipt\n"
        '\ndef format_label():\n    return "Could not get receipt label"\n'
    )
    question = "How are expired and pending entries archived? What label does a receipt get?"
    selected = _selected({"archive.py": source}, question)["archive.py"]
    assert selected == set(range(1, 65)) | {66, 67}


_PROCESS_ITEMS = (
    "def process(items):\n    if items.expired:\n        discard(items)\n"
    + "    prepare()\n" * 48
    + "    if items.pending:\n        enqueue(items)\n\n"
)


@pytest.mark.parametrize(
    "fallback",
    [
        "function fallback(timeout) { return new Retry(timeout); }",
        "function fallback(timeout) { return jobs.retry(timeout); }",
    ],
)
def test_a_call_keeps_its_range_when_its_terms_also_name_fields(fallback: str) -> None:
    source = (
        "function process(items) {\n  if (items.expired) discard(items);\n"
        + "  prepare();\n" * 23
        + "  const retry = items.retry;\n  const timeout = items.timeout;\n"
        + "  prepare();\n" * 23
        + "  if (items.pending) enqueue(items);\n}\n"
        + fallback
        + "\n"
    )
    question = (
        "How does process() handle expired and pending items? Who constructs Retry with a timeout?"
    )
    assert _selected({"jobs.ts": source}, question)["jobs.ts"] == set(range(1, 24)) | set(
        range(37, 54)
    )


@pytest.mark.parametrize("name", ["process()", "`process`"])
@pytest.mark.parametrize(
    "middle",
    [
        "peek() if items.ready else None",
        "[item for item in items if item.ready]",
    ],
)
def test_an_explicit_routine_adds_the_whole_control_and_keeps_other_ranges(
    name: str, middle: str
) -> None:
    source = (
        "def process(items):\n    if items.ready:\n        inspect(items)\n"
        + "    prepare()\n" * 24
        + f"    value = {middle}\n"
        + "    prepare()\n" * 23
        + "    if items.ready:\n        submit(items)\n    else:\n        restore(items)\n"
        "\ndef display(receipt):\n    if receipt.empty:\n        clear()\n"
    )
    question = f"How does {name} handle ready items? What happens with an empty receipt?"
    selected = _selected({"jobs.py": source}, question)["jobs.py"]
    original = set(range(1, 24)) | {57, 58, 59}
    assert selected == original | {28, 52, 53, 54, 55}


_READY_QUESTION = "How does process() handle ready items?"


@pytest.mark.parametrize(
    ("branch", "first", "last"),
    [
        ("    match items:\n        case item if item.ready:\n            submit(item)\n", 53, 54),
        (
            "    return [\n        submit(item)\n        for item in items\n        if item.ready\n    ]\n",
            52,
            56,
        ),
        (
            "    return (\n        submit(item)\n        for item in items\n        if item.ready\n    )\n",
            52,
            56,
        ),
    ],
)
def test_a_python_filter_keeps_the_case_or_expression_it_controls(
    branch: str, first: int, last: int
) -> None:
    source = (
        "def process(items):\n    if items.ready:\n        inspect(items)\n"
        + "    prepare()\n" * 48
        + branch
    )
    selected = _selected({"jobs.py": source}, _READY_QUESTION)["jobs.py"]
    assert selected == set(range(1, 24)) | set(range(first, last + 1))


def test_a_go_loop_header_keeps_the_loop_body() -> None:
    source = (
        "package jobs\nfunc process(items Items) {\n  if items.Ready { inspect(items) }\n"
        + "  prepare()\n" * 48
        + "  for j := 0; items.Ready; j++ {\n    submit(items)\n  }\n}\n"
    )
    selected = _selected({"jobs.go": source}, _READY_QUESTION)["jobs.go"]
    assert selected == set(range(2, 25)) | {52, 53, 54}


@pytest.mark.parametrize(
    ("steps", "branch"),
    [
        (18, "    if (\n        enabled\n        and items.ready\n    ):\n        submit(items)\n"),
        (19, "    if items.ready:\n        submit(items)\n"),
        (18, "    if items.ready:\n        submit(items)\n    else:\n        reset(items)\n"),
    ],
)
def test_a_window_can_end_inside_a_condition_or_before_its_action(steps: int, branch: str) -> None:
    source = (
        "def process(items):\n    if items.ready:\n        inspect(items)\n"
        + "    prepare()\n" * steps
        + branch
        + "    finish()\n" * 15
    )
    selected = _selected({"jobs.py": source}, _READY_QUESTION)["jobs.py"]
    assert selected == set(range(1, 4 + steps + branch.count("\n")))


def test_one_multiline_condition_is_still_one_check() -> None:
    source = (
        "def process(items):\n    if (\n        items.ready\n"
        + "        and enabled\n" * 48
        + "        and items.ready\n    ):\n        submit(items)\n"
    )
    assert _selected({"jobs.py": source}, _READY_QUESTION)["jobs.py"] == set(range(1, 24))


@pytest.mark.parametrize("term", ["files", "method"])
def test_a_skipped_word_can_name_a_test_in_an_explicit_routine(term: str) -> None:
    name = f"process_{term}"
    source = (
        f"def {name}(items, {term}):\n    if items.ready:\n        inspect(items)\n"
        + "    prepare()\n" * 48
        + f"    if not {term}:\n        return None\n"
    )
    files = {"jobs.py": source}
    question = f"How does {name}() handle ready items and missing {term}?"
    first = set(range(1, 24))
    assert _selected(files, question)["jobs.py"] == first | {52, 53}
    assert _selected(files, f"How does {name}() handle ready items?")["jobs.py"] == first
    assert _selected(files, question.replace("()", ""))["jobs.py"] == first


@pytest.mark.parametrize(
    "branch",
    [
        "        submit(items)\n" * 120,
        '        note = "' + "文" * 1600 + '"\n',
    ],
)
def test_a_control_that_cannot_fit_leaves_the_original_ranges(branch: str) -> None:
    source = (
        "def process(items):\n    if items.ready:\n        inspect(items)\n"
        + "    prepare()\n" * 48
        + "    if items.ready:\n"
        + branch
        + "\ndef display(receipt):\n    if receipt.empty:\n        clear()\n"
    )
    question = "How does process() handle ready items? What happens with an empty receipt?"
    last = source.count("\n")
    assert _selected({"jobs.py": source}, question)["jobs.py"] == set(range(1, 24)) | {
        last - 2,
        last - 1,
        last,
    }


_TIMEOUT_HELPER = "def fallback():\n    return retry(timeout)\n"
_TIMEOUT_QUESTION = (
    "How does process handle expired and pending items? Who retries after a timeout?"
)


@pytest.mark.parametrize("extra", [0, 1])
def test_the_combined_read_must_fit_the_line_limit(extra: int) -> None:
    source = _PROCESS_ITEMS.replace("    prepare()\n" * 48, "    prepare()\n" * (89 + extra))
    selected = _selected({"jobs.py": source + _TIMEOUT_HELPER}, _TIMEOUT_QUESTION)["jobs.py"]
    # The routine alone fits in both cases. The helper needs two more lines.
    if extra:
        assert selected == set(range(1, 24)) | set(range(73, 96)) | {97, 98}
    else:
        assert selected == set(range(1, 95)) | {96, 97}


@pytest.mark.parametrize("extra", [0, 1])
def test_the_combined_read_charges_only_the_final_gaps(extra: int) -> None:
    path = "jobs/文.py"
    rows = (_PROCESS_ITEMS + _TIMEOUT_HELPER).splitlines()
    rows[27] = "    note = '文'"
    # One gap separates the routine from the helper. The path appears once.
    size = len(path.encode()) + 1 + 4
    size += sum(len(f"{i}\t{line}\n".encode()) for i, line in enumerate(rows, 1) if line)
    rows[27] = rows[27].replace("文", "文" + "x" * (4800 - size + extra))
    source = "\n".join(rows) + "\n"
    selected = _selected({path: source}, _TIMEOUT_QUESTION)[path]
    if extra:
        assert selected == set(range(1, 24)) | set(range(37, 54)) | {55, 56}
    else:
        assert selected == set(range(1, 54)) | {55, 56}


@pytest.mark.parametrize(
    "question",
    [
        "How are expired and pending items processed? What happens with an empty receipt?",
        "How does process handle expired and pending items? How does notify use an empty receipt?",
    ],
)
def test_separate_routines_with_distinct_checks_keep_both_bodies(question: str) -> None:
    source = _PROCESS_ITEMS + "def notify(receipt):\n    if receipt.empty:\n        cancel()\n"
    selected = _selected({"jobs.py": source}, question)["jobs.py"]
    assert {1, 2, 3, 52, 53, 55, 56, 57} <= selected


@pytest.mark.parametrize(
    ("question", "helper"),
    [
        (
            "How does notify() report expired and pending items?",
            "def notify(receipt):\n    return receipt.expired, receipt.pending\n",
        ),
        (
            "How does process() handle expired and pending items? How does notify() use an empty receipt?",
            "notify = lambda receipt: receipt.empty\n",
        ),
        (
            "How does process() handle expired and pending items? How does run() use an empty receipt?",
            "def run(receipt):\n    return receipt.empty\n",
        ),
        (
            "How does process() handle expired and pending items? How does run() use an empty receipt?",
            "def run(receipt):\n    if receipt.empty:\n        cancel()\n",
        ),
        (
            "How are expired and pending items processed? What happens with an empty receipt?",
            "def notify(receipt):\n    if (\n        receipt.empty\n    ):\n        cancel()\n",
        ),
        (
            "How does process() handle expired and pending items? What happens with an empty receipt?",
            "def notify(receipt):\n    if receipt.empty:\n        cancel()\n",
        ),
    ],
)
def test_a_separately_requested_helper_stays_in_view(question: str, helper: str) -> None:
    source = _PROCESS_ITEMS + helper
    selected = _selected({"jobs.py": source}, question)["jobs.py"]
    assert set(range(55, 55 + helper.count("\n"))) <= selected


@pytest.mark.parametrize(
    ("name", "helper"),
    [
        ("notify", "const notify = (receipt) => { if (receipt.empty) { cancel(); } };"),
        ("notify", "const notify = (receipt) => receipt.empty;"),
        ("helpers.notify", "const helpers = { notify: (receipt) => receipt.empty };"),
        ("notify", "module.exports.notify = (receipt) => receipt.empty;"),
        ("$notify", "function $notify(receipt) { return receipt.empty; }"),
        ("send$receipt", "function send$receipt(receipt) { return receipt.empty; }"),
    ],
)
def test_an_explicit_call_keeps_a_helper_across_binding_forms(name: str, helper: str) -> None:
    source = (
        "function process(items) {\n  if (items.expired) discard(items);\n"
        + "  prepare();\n" * 48
        + "  if (items.pending) enqueue(items);\n}\n"
        + helper
        + "\n"
    )
    both = f"How does process() handle expired and pending items? How does {name}() use an empty receipt?"
    single = f"How does {name}() report expired and pending items with empty receipts?"
    quoted = f"How does `process` handle expired and pending items? How does `{name}` use an empty receipt?"
    for question in (both, single, quoted):
        assert 53 in _selected({"jobs.ts": source}, question)["jobs.ts"]


@pytest.mark.parametrize("name", ["通知", "_notify", "zoe\u0308", "n" * 68])
def test_identifier_spelling_is_independent_of_search_terms(name: str) -> None:
    source = _PROCESS_ITEMS + f"def {name}(receipt): return receipt.empty\n"
    for mention in (name, f"`{name}`"):
        question = f"How does process handle expired and pending items? How does {mention} use an empty receipt?"
        assert 55 in _selected({"jobs.py": source}, question)["jobs.py"]


@pytest.mark.parametrize(
    "body",
    [
        "    return cancel() if receipt.empty else send()\n",
        "    return [item for item in receipt if item.empty]\n",
        "    match receipt:\n        case item if item.empty:\n            return cancel()\n",
    ],
)
def test_a_python_expression_guard_can_require_another_routine(body: str) -> None:
    source = _PROCESS_ITEMS + "def notify(receipt):\n" + body
    question = (
        "How does process() handle expired and pending items? What happens with an empty receipt?"
    )
    assert source.count("\n") in _selected({"jobs.py": source}, question)["jobs.py"]


_PROCESS_STATUS = (
    "def process(response):\n    if response.status == 401:\n        reject()\n"
    + "    prepare()\n" * 48
    + "    if response.status == 429:\n        pause()\n"
    "\ndef fallback(other):\n"
)


@pytest.mark.parametrize(
    ("question", "field"),
    [
        ("How does process() deal with 401 and 429 responses? Where is 503 checked?", "status"),
        ("How does process() deal with 401 and 429? What about 503?", "status"),
        ("How is response status 401 or 429 checked? Where is 503?", "code"),
    ],
)
def test_distinct_numeric_conditions_keep_both_routines(question: str, field: str) -> None:
    source = _PROCESS_STATUS + f"    if other.{field} == 503:\n        reschedule()\n"
    selected = _selected({"jobs.py": source}, question)["jobs.py"]
    assert {1, 2, 3, 52, 53, 55, 56, 57} <= selected


@pytest.mark.parametrize(
    "body",
    [
        "    return reschedule() if other.status == 503 else stop()\n",
        "    return other.status == 503\n",
        "    match other.status:\n        case 503:\n            return reschedule()\n",
    ],
)
def test_a_distinct_number_outside_a_statement_condition_keeps_its_range(body: str) -> None:
    source = _PROCESS_STATUS + body
    question = "How does process() deal with 401 and 429? What about 503?"
    selected = _selected({"jobs.py": source}, question)["jobs.py"]
    assert {1, 2, 3, 52, 53, 55, source.count("\n")} <= selected


@pytest.mark.parametrize(
    "mention",
    [
        "# 503 is handled elsewhere",
        "prepare()  # 503 is handled elsewhere",
        'note = """Elsewhere\n    503\n    """',
        'def message():\n        """503 is handled elsewhere."""\n        pass',
        "record(503)",
    ],
)
@pytest.mark.parametrize(
    "body",
    [
        "    return other.status == 503\n",
        "    match other.status:\n        case 503:\n            return reschedule()\n",
    ],
)
def test_another_mention_cannot_replace_a_status_check(mention: str, body: str) -> None:
    lines = _PROCESS_STATUS.splitlines(keepends=True)
    lines[27] = f"    {mention}\n"
    source = "".join(lines) + body
    question = "How does process() deal with 401 and 429? What about 503?"
    selected = _selected({"jobs.py": source}, question)["jobs.py"]
    last = source.count("\n")
    assert {1, 2, 3, last - body.count("\n"), last} <= selected


def test_a_comment_cannot_replace_a_matching_identifier() -> None:
    lines = _PROCESS_ITEMS.splitlines(keepends=True)
    lines[27] = "    # deliver_batch is called separately\n"
    source = "".join(lines) + "def notify(receipt):\n    return deliver_batch(receipt)\n"
    question = "How does process() handle expired and pending items? Where is deliver_batch called?"
    assert {55, 56} <= _selected({"jobs.py": source}, question)["jobs.py"]


_EMPTY_RECEIPT = (
    "How does process() handle expired and pending items? What happens with an empty receipt?"
)


@pytest.mark.parametrize(
    "helper",
    [
        "const ping = () => 0, notify = receipt => {\n  if (receipt.empty) cancel();\n};\n",
        "const notify = receipt => receipt.empty;\n",
        "const helpers = { notify: receipt => receipt.empty };\n",
        "export const notify = r => r.empty || cancel();\n",
        "function notify(r) { const cancel = r.empty; return cancel; }\n",
        "function notify(r) { const cancel = r.empty(); return cancel; }\n",
        "function notify(r) { const cancel = empty(r); return cancel; }\n",
        "function notify(r) { const cancel = empties(r); return cancel; }\n",
        "const state = 'empty';\n",
        "type State = 'empty' | 'ready';\n",
        "type Message = Receipt;\n",
    ],
)
def test_a_second_check_can_start_in_a_declaration(helper: str) -> None:
    source = (
        "function process(items) {\n  if (items.expired) discard(items);\n"
        + "  prepare();\n" * 48
        + "  if (items.pending) enqueue(items);\n}\n"
        + helper
    )
    assert source.count("\n") in _selected({"jobs.ts": source}, _EMPTY_RECEIPT)["jobs.ts"]


@pytest.mark.parametrize(
    ("name", "statement"),
    [
        ("Retry", "return new Retry();"),
        ("Timeout", "throw new Timeout();"),
        ("Retry", "return new jobs.Retry<Item>();"),
    ],
)
def test_a_requested_constructor_keeps_its_call(name: str, statement: str) -> None:
    source = (
        "class Jobs {\n  void process(Items items) {\n    if (items.expired) discard(items);\n"
        + "    prepare();\n" * 48
        + "    if (items.pending) enqueue(items);\n  }\n"
        f"  Object fallback() {{\n    {statement}\n  }}\n}}\n"
    )
    question = "How does process() handle expired and pending items?"
    files = {"Jobs.java": source}
    assert _selected(files, question.replace("()", ""))["Jobs.java"] == set(range(2, 54))
    both = f"{question} Where is {name} constructed?"
    assert {54, 55, 56} <= _selected(files, both)["Jobs.java"]


@pytest.mark.parametrize(
    ("middle", "body"),
    [
        ("prepare()", "    return status == 'suspended'\n"),
        ("prepare()", "    assert status != 'suspended'\n"),
        ("prepare()", "    match status:\n        case 'suspended': return False\n"),
        ("prepare()", "    return labels['suspended']\n"),
        ("prepare()", "    return status == 'temporarily suspended'\n"),
        ("suspended = True", "    return status == 'suspended-account'\n"),
        ("suspended = True", "    return status == 'suspended'\n"),
        ("record('suspended')", "    return status == 'suspended'\n"),
    ],
)
def test_a_requested_string_keeps_its_use_outside_the_routine(middle: str, body: str) -> None:
    source = (
        "def process(status):\n    if status == 'expired':\n        discard()\n"
        + "    prepare()\n" * 24
        + f"    {middle}\n"
        + "    prepare()\n" * 23
        + "    if status == 'pending':\n        enqueue()\n\ndef fallback(status):\n"
        + body
    )
    question = (
        "How does process() handle expired and pending status? Where is suspended status checked?"
    )
    selected = _selected({"jobs.py": source}, question)["jobs.py"]
    assert {1, 2, 3, 52, 53, 55, source.count("\n")} <= selected


def test_a_loop_check_can_need_a_separate_routine() -> None:
    source = (
        "package jobs\nfunc process(items Items) {\n  if items.Expired { discard(items) }\n"
        + "  prepare()\n" * 48
        + "  if items.Pending { enqueue(items) }\n}\n"
        "func notify(receipt Receipt) {\n  for receipt.Empty { cancel() }\n}\n"
    )
    assert {54, 55, 56} <= _selected({"jobs.go": source}, _EMPTY_RECEIPT)["jobs.go"]


@pytest.mark.parametrize("test", ["receipt.empty", "receipt.ready", "empty()"])
def test_prose_cannot_replace_an_assertion(test: str) -> None:
    lines = _PROCESS_ITEMS.splitlines(keepends=True)
    lines[27] = '    note = "empty"\n'
    source = "".join(lines) + f"def notify(receipt):\n    assert {test}\n"
    assert {55, 56} <= _selected({"jobs.py": source}, _EMPTY_RECEIPT)["jobs.py"]


def test_a_shared_condition_word_only_names_a_helper_when_marked_as_code() -> None:
    source = (
        "def prepare(batch):\n    if batch.expired:\n        discard(batch)\n"
        + "    step()\n" * 48
        + "    if batch.pending and batch.label:\n        write(batch)\n"
        "\ndef label(entry):\n    if entry.label:\n        return prefix + entry.label\n"
    )
    files = {"jobs.py": source}
    field = "How does a label affect expired and pending batches?"
    call = "How does label() handle expired and pending batches with a prefix?"
    assert _selected(files, field)["jobs.py"] == set(range(1, 54))
    assert {55, 56, 57} <= _selected(files, call)["jobs.py"]


@pytest.mark.parametrize("check", ["    if {}:  # {}\n", "    if ({}  # {}\n    ):\n"])
def test_comments_cannot_supply_condition_terms(check: str) -> None:
    source = (
        "def process(enabled, retry):\n"
        + check.format("enabled", "scheduled archive")
        + "        step()\n"
        + "    prepare()\n" * 48
        + check.format("retry", "pending items")
        + "        step()\n"
        "\ndef notify(receipt):\n    return scheduled_archive(receipt.pending_items)\n"
    )
    selected = _selected({"jobs.py": source}, "Which pending items go to the scheduled archive?")[
        "jobs.py"
    ]
    assert source.count("\n") in selected


@pytest.mark.parametrize(
    "middle",
    [
        "    step()\n" * 96,
        "    step()\n" * 24 + "    label = '" + "文" * 1600 + "'\n" + "    step()\n" * 24,
    ],
)
def test_a_focused_routine_that_exceeds_either_limit_still_uses_windows(middle: str) -> None:
    source = (
        "def apply_rules(order):\n"
        "    if order.expired:\n        discard(order)\n"
        + middle
        + "    if order.pending:\n        defer(order)\n"
    )
    question = "How does apply_rules handle an expired or pending order?"
    selected = _selected({"orders.py": source}, question)["orders.py"]
    last = source.count("\n")
    assert {1, 2, 3, last - 1, last} <= selected


def test_separated_actions_keep_their_own_code() -> None:
    noise = "    pending = pending.next\n" * 130
    text = (
        "def reserve(items):\n    if not items:\n        raise Empty()\n"
        + noise
        + "    return pending\n\ndef publish(receipt):\n    return queue.push(receipt)\n"
    )
    ns = _selected(
        {"orders.py": text}, "Where do empty items stop reserve? How does publish push a receipt?"
    )["orders.py"]
    assert {1, 2, 3, 136, 137} <= ns


def test_numbered_lines_fit_the_byte_budget_with_non_ascii_and_a_final_newline() -> None:
    text = "def update_payment():\n" + ("    receipt = '文'*2 # " + "文" * 30 + "\n") * 160
    src = {"receipts.py": text, "audit.py": text, "fees.py": text}
    hits = _selected(src, "How does update_payment change a receipt?")
    assert hits and list(hits) == list(src)
    assert all(1 in ns and len(ns) > 1 for ns in hits.values())


def test_without_a_grammar_there_are_still_line_hints(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(file_reading, "_root", lambda path, text: None)
    text = "ready = false\n" * 80 + "if priorityReady { deliverNow() }\n"
    assert 81 in _selected({"src/orders.go": text}, "Where does deliverNow run?")["src/orders.go"]


def test_reading_does_not_require_a_final_newline_or_emit_content() -> None:
    result = reading_ranges(
        "Where does confirm run?", {"cart.py": "def confirm():\n    return 'accepted'"}
    )
    assert result == (ReadingRange("cart.py", 1, 2),)
    assert "accepted" not in repr(result)


_POLICY = (
    "After I register a policy on a tree, how does it reach existing children? "
    "When I insert a child later, how is it saved in storage?"
)


def _policy_files(repeat: int = 12) -> dict[str, str]:
    checks = "".join(
        f"    if status == {i}:\n        status = report(status)\n\n" for i in range(repeat)
    )
    tree = (
        "def register(policy, tree):\n"
        "    tree.policy = policy\n"
        "    for node in tree.children:\n"
        "        register(policy, node)\n"
        "    return tree\n\n"
        "def insert(parent, child):\n"
        "    parent.children.append(child)\n"
        "    if parent.policy:\n"
        "        register(parent.policy, child)\n"
        "    save(child)\n\n"
        "def report(status):\n"
        "    # register policy tree child insert parent policy storage\n"
        "    # show and save parent policy reports to storage\n"
        f"{checks}    return status\n"
    )
    store = (
        "def save(child):\n"
        "    if child.changed:\n"
        "        storage.append(child)\n"
        "    return child\n"
        "def audit(status):\n"
        "    # register policy tree child insert parent policy storage\n"
        f"{checks}    return status\n"
    )
    return {"tree.py": tree, "store.py": store}


@pytest.mark.parametrize("reverse", [False, True])
def test_a_pair_of_calls_can_replace_partial_matches_in_unrelated_reports(reverse: bool) -> None:
    files = _policy_files()
    if reverse:
        files = dict(reversed(files.items()))
    found = _selected(files, _POLICY)
    assert list(found) == list(files)
    assert found == {
        "tree.py": set(range(1, 6)) | set(range(7, 12)),
        "store.py": set(range(1, 5)),
    }


@pytest.mark.parametrize(
    "mention", ["tree.py", "`tree.py`", "src/tree.py", "'src/tree.py'", "tree.py (in this repo)"]
)
def test_a_filename_does_not_make_its_stem_an_explicit_reference(mention: str) -> None:
    files = _policy_files()
    files["src/tree.py"] = files.pop("tree.py")
    found = _selected(files, _POLICY + f" In {mention}?")
    assert found["src/tree.py"] == set(range(1, 6)) | set(range(7, 12))
    assert found["store.py"] == set(range(1, 5))


@pytest.mark.parametrize("name", ["tree.py", "tree.py()"])
def test_an_explicit_call_can_have_the_same_spelling_as_a_filename(name: str) -> None:
    files = _policy_files()
    files["tree.py"] = (
        files["tree.py"]
        .replace("# show and save parent policy reports to storage", "tree.py(status)")
        .replace("    save(child)", "    # tree.py(status)\n    save(child)")
    )
    found = _selected(files, _POLICY + f" Where is {name} called?")
    assert 16 in found["tree.py"]


@pytest.mark.parametrize("callee", ["save", "storage.save"])
@pytest.mark.parametrize(
    "question",
    [
        "Which routines call save for a child in storage?",
        "Which callers of save handle a child in storage?",
        "Where is save used for a child in storage?",
        "Which functions invoke save for a child in storage?",
    ],
)
def test_a_bare_name_keeps_a_second_call_in_a_partial_routine(callee: str, question: str) -> None:
    files = _policy_files()
    files["tree.py"] = files["tree.py"].replace(
        "# show and save parent policy reports to storage",
        f"child = status.child\n    if child.expired:\n        {callee}(child)",
    )
    found = _selected(files, question)
    assert {13, 15, 16, 17} <= found["tree.py"]
    if callee == "save":
        assert {7, 11} <= found["tree.py"]


def test_a_match_only_in_the_report_keeps_the_wider_read() -> None:
    files = _policy_files()
    files["tree.py"] = files["tree.py"].replace("policy reports", "existing policy reports")
    assert 15 in _selected(files, _POLICY)["tree.py"]


@pytest.mark.parametrize(
    "decoy", ["# save_one(status)", "note = 'save_one(status)'", "saved = save_one"]
)
@pytest.mark.parametrize("name", ["save_one()", "api.write"])
def test_a_mention_cannot_replace_an_explicit_call(decoy: str, name: str) -> None:
    files = _policy_files()
    files["tree.py"] = (
        files["tree.py"]
        .replace("# show and save parent policy reports to storage", "save_one(status)")
        .replace("    save(child)", f"    {decoy}\n    save(child)")
        .replace("save_one", name.removesuffix("()"))
    )
    found = _selected(files, _POLICY + f" Where is {name} called?")
    assert 16 in found["tree.py"]


def test_a_called_helper_can_finish_without_following_another_hop() -> None:
    files = _policy_files()
    store = files["store.py"].replace("    return child", "    commit(child)\n    return child")
    files["store.py"] = (
        store
        + "\ndef commit(child):\n    storage.add(child)\n"
        + "    tick()\n" * 28
        + "    return receipt(child)\n\ndef receipt(child):\n    return child.id\n"
    )
    found = _selected(files, _POLICY)
    assert found["store.py"] == set(range(1, 6)) | set(range(46, 77))


def test_a_comment_and_another_files_substitutions_cannot_replace_a_group() -> None:
    files = _policy_files(11)
    files["tree.py"] = (
        files["tree.py"]
        .replace(
            "# register policy tree child insert parent policy storage",
            "display('$2')\n    display('$5')",
        )
        .replace("save(child)", "save(child)  # $2 $5")
    )
    files["store.py"] = files["store.py"].replace(
        "storage.append(child)",
        "storage.append(child)\n        display('$2')\n        display('$5')",
    )
    found = _selected(files, _POLICY + " What about $2 and $5?")
    assert {14, 15} <= found["tree.py"]
    assert {4, 5} <= found["store.py"]


def test_a_homonym_in_another_language_cannot_shorten_the_read() -> None:
    files = _policy_files()
    files["store.ts"] = (
        "function save(child) {\n    if (child.changed) storage.append(child);\n}\n"
        "function audit(status) {\n    // register tree policy child insert storage\n"
        + "    status = report(status);\n" * 36
        + "}\n"
    )
    del files["store.py"]
    assert 15 in _selected(files, _POLICY)["tree.py"]


def test_a_complete_report_keeps_its_body() -> None:
    files = _policy_files(9)
    found = _selected(files, _POLICY)
    assert len(files["tree.py"].splitlines()) in found["tree.py"]
    assert len(files["store.py"].splitlines()) in found["store.py"]


@pytest.mark.parametrize(
    ("code", "keep"),
    [
        ("def sample(st):\n        return st", True),
        ("sample = lambda st: st", True),
        ("list(map(lambda st: st, values))", False),
        ("sorted(values, key=lambda st: st)", False),
        ("run(callback=lambda st: st)", False),
        ("run(callback=lambda st: (\n        st\n    ))", False),
        ("helpers = Helpers(callback=lambda st: st)", True),
        ("helpers = Helpers(lambda st: st)", True),
        ("run(save=lambda st: st)", True),
        ("def sample(st, key=lambda x: x):\n        return key(st)", True),
    ],
)
def test_dropping_a_call_can_omit_its_inline_callback_but_keeps_definitions(
    code: str, keep: bool
) -> None:
    files = _policy_files()
    files["tree.py"] = files["tree.py"].replace(
        "# show and save parent policy reports to storage", code
    )
    found = _selected(files, _POLICY)
    assert (15 in found["tree.py"]) == keep


_QUEUE_SOURCE = "function enqueue(job) {\n    job.pending = false;\n    queue.add(job);\n}\n"


@pytest.mark.parametrize("extension", ["js", "ts"])
@pytest.mark.parametrize(
    ("statement", "keep"),
    [
        ("new Filter(job => job)", False),
        ("const filter = new Filter(job => job)", True),
        ("f(x=>x," * 4 + "0" + ")" * 4, False),
        ("f(x=>x," * 12 + "0" + ")" * 12, True),
        ("f(" * 40 + "f(x=>x,0)" + ")" * 40, True),
    ],
)
def test_callbacks_in_bound_or_deep_calls_keep_the_wider_read(
    extension: str, statement: str, keep: bool
) -> None:
    path = f"tasks.{extension}"
    files = {
        f"queue.{extension}": _QUEUE_SOURCE,
        path: (
            "function diagnose(job) {\n"
            f"    {statement};\n"
            "    if (job.pending) enqueue(job);\n" + "    tick();\n" * 45 + "}\n\n"
            "function retry(job) {\n"
            "    if (job.failed) return;\n"
            "    enqueue(job);\n}\n"
        ),
    }
    found = _selected(files, "When does retry() enqueue a pending job?")
    assert (2 in found[path]) == keep
    assert {51, 52, 53, 54} <= found[path]


@pytest.mark.parametrize("name", ["submit", r"\u0073ubmit", "sub\u200dmit", "sub\u200cmit"])
def test_a_call_keeps_a_declaration_even_when_words_split_its_name(name: str) -> None:
    files = {
        "tasks.ts": (
            f"function {name}(job) {{\n"
            "    if (job.pending) enqueue(job);\n"
            "    else archive(job);\n" + "    tick();\n" * 45 + "}\n\n"
            "function retry(job) {\n"
            f"    if (job.failed) return {name}(job);\n"
            "    enqueue(job);\n}\n"
        ),
        "queue.ts": _QUEUE_SOURCE,
    }
    found = _selected(files, "When does retry() enqueue a pending job?")
    assert {1, 2, 3, 51, 52, 53, 54} <= found["tasks.ts"]


@pytest.mark.parametrize("extra", [0, 23])
def test_a_complete_predicate_can_explain_the_limit_without_repeating_a_word(extra: int) -> None:
    filler = "".join(f"\ndef other_{i}(x):\n    return x + {i}\n" for i in range(extra))
    files = {
        "orders.py": (
            "from shipping import send, should_retry\n\n"
            "def process(order):\n"
            "    if should_retry(order):\n"
            "        return send(order)\n" + filler
        ),
        "shipping.py": (
            "def should_retry(item):\n"
            "    return item.failed and item.attempts < 5\n\n"
            "def send(order):\n"
            "    return api.send(order)\n" + filler
        ),
    }
    found = _selected(files, "How many times will process retry an order?")
    assert {1, 2, 4, 5} <= found["shipping.py"]


def test_a_use_cannot_replace_the_definition_of_a_constant() -> None:
    files = {
        "jobs.py": "from queue import enqueue\n\ndef submit(job):\n    return enqueue(job)\n",
        "queue.py": (
            "RETRY_DELAY = 15\n\ndef enqueue(job):\n    return queue.put(job, delay=RETRY_DELAY)\n"
        ),
    }
    found = _selected(files, "What value of RETRY_DELAY does enqueue() use for a job?")
    assert {1, 3, 4} <= found["queue.py"]


@pytest.mark.parametrize("padding", [42, 112])
@pytest.mark.parametrize("name", ["submit()", "submit", "retry()"])
def test_a_call_cannot_replace_a_nested_function(padding: int, name: str) -> None:
    files = {
        "jobs.py": (
            "from queue import enqueue\n\n"
            "def build():\n"
            "    def submit(job):\n"
            "        if job.pending:\n"
            "            enqueue(job)\n"
            "        else:\n"
            "            archive(job)\n" + "    tick()\n" * padding + "    return submit\n\n"
            "def retry(job):\n"
            "    submit = build()\n"
            "    if job.failed:\n"
            "        return submit(job)\n"
            "    return enqueue(job)\n"
        ),
        "queue.py": "def enqueue(job):\n    return queue.put(job, pending=False)\n",
    }
    found = _selected(files, f"When does {name} enqueue a pending job?")
    assert set(range(4, 9)) <= found["jobs.py"]


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("const helpers = {\n  submit: job => {", "  }\n};"),
        ("const helpers = {\n  'submit': job => {", "  }\n};"),
        ("const helpers = {};\nhelpers.submit = job => {", "};"),
        ("const helpers = {};\nhelpers['submit'] = job => {", "};"),
        ("const helpers = {\n  'submit'(job) {", "  }\n};"),
        ("const helpers = {\n  ['submit'](job) {", "  }\n};"),
        ("const helpers = {};\nhelpers.submit = (function other(job) {", "});"),
    ],
)
@pytest.mark.parametrize("name", ["helpers.submit()", "submit", "retry()"])
def test_indirect_names_cannot_hide_a_selected_method(start: str, end: str, name: str) -> None:
    files = {
        "jobs.ts": (
            "import { enqueue } from './queue'\n\n"
            + start
            + "\n    if (job.pending) enqueue(job)\n    else archive(job)\n"
            + "    tick()\n" * 42
            + f"    return job\n{end}\n\n"
            "function retry(job) {\n"
            "    if (job.failed) return helpers.submit(job)\n"
            "    return enqueue(job)\n}\n"
        ),
        "queue.ts": "export function enqueue(job) {\n    return queue.put(job, {pending: false})\n}\n",
    }
    found = _selected(files, f"When does {name} enqueue a pending job?")
    assert {4, 5, 6} <= found["jobs.ts"]


@pytest.mark.parametrize(
    ("key", "padding", "keep"),
    [
        ("submit: ", 0, True),
        ("submit: ", 42, True),
        ("", 42, True),
        ("report: ", 0, True),
        ("report: ", 42, False),
    ],
)
@pytest.mark.parametrize("name", ["submit", "retry()"])
def test_a_go_struct_field_can_bind_a_function_literal(
    name: str, key: str, padding: int, keep: bool
) -> None:
    files = {
        "jobs.go": (
            "package app\n\nvar helpers = build()\n\n"
            "func build() Helpers {\n"
            "    helpers := Helpers{\n"
            f"        {key}func(job Job) {{\n"
            "            if job.pending { enqueue(job) } else { archive(job) }\n"
            + "            tick()\n"
            * padding
            + "        },\n"
            "    }\n" + "    tick()\n" * 42 + "    return helpers\n}\n\n"
            "func retry(job Job) {\n"
            "    if job.failed { helpers.submit(job); return }\n"
            "    enqueue(job)\n}\n"
        ),
        "queue.go": (
            "package app\n\nfunc enqueue(job Job) {\n"
            "    job.pending = false\n"
            "    queue = append(queue, job)\n}\n\n"
            "func unrelated() {\n" + "    tick()\n" * 36 + "}\n"
        ),
    }
    found = _selected(files, f"When does {name} enqueue a pending job?")
    assert ({7, 8, 9} <= found["jobs.go"]) == keep
    assert "helpers.submit(job)" in "\n".join(
        files["jobs.go"].splitlines()[i - 1] for i in sorted(found["jobs.go"])
    )


@pytest.mark.parametrize("padding", [42, 112])
@pytest.mark.parametrize("others", [0, 7, 8])
@pytest.mark.parametrize("name", ["submit()", "retry()"])
def test_a_call_cannot_replace_the_branch_in_a_named_long_routine(
    padding: int, others: int, name: str
) -> None:
    files = {
        "jobs.py": (
            "from queue import enqueue\n\n"
            "def submit(job):\n"
            "    if job.pending:\n"
            "        enqueue(job)\n"
            "    else:\n"
            "        archive(job)\n" + "    tick()\n" * padding + "    return job\n\n"
            "def retry(job):\n"
            "    if job.failed:\n"
            "        return submit(job)\n"
            "    return enqueue(job)\n"
        ),
        "queue.py": "def enqueue(job):\n    return queue.put(job, pending=False)\n",
    }
    files["jobs.py"] += "".join(
        f"\ndef other{i}(record):\n    return submit(record)\n" for i in range(others)
    )
    found = _selected(files, f"When does {name} enqueue a pending job?")
    assert {3, 4, 5} <= found["jobs.py"]


@pytest.mark.parametrize(
    "other",
    [
        "def save(item):\n    return item\n",
        "def incomplete(:\n    return 3\n",
    ],
)
def test_the_only_link_must_be_unambiguous_in_parsed_files(other: str) -> None:
    files = _policy_files()
    files["tree.py"] += other
    found = _selected(files, _POLICY)
    assert 15 in found["tree.py"]
    assert 6 in found["store.py"]


def test_explicit_name_keeps_its_original_file_even_when_it_occurs_elsewhere() -> None:
    files = _policy_files()
    files["tree.py"] = files["tree.py"].replace("policy reports", "save_one policy reports")
    files["store.py"] = files["store.py"].replace(
        "storage.append(child)", "storage.save_one(child)"
    )
    found = _selected(files, _POLICY + " Where is save_one used?")
    assert 15 in found["tree.py"]
    assert 3 in found["store.py"]


def test_caller_can_use_a_different_vocabulary_from_the_report() -> None:
    filler = "def unrelated():\n    return 0\n" * 45
    client = filler + "def run(item):\n    if not ready(item):\n        return defer_item(item)\n"
    worker = filler + "def defer_item(item):\n    queue.push(item, retry_delay)\n"
    found = _selected(
        {"runner.py": client, "queue.py": worker}, "Where does the queue apply the retry delay?"
    )
    assert {91, 92, 93} <= found["runner.py"]
    assert {91, 92} <= found["queue.py"]


def test_a_name_in_a_comment_cannot_supply_the_only_cross_file_match() -> None:
    filler = "def unrelated():\n    return 0\n" * 45
    client = filler + "# defer_item(item)\n"
    worker = filler + "def defer_item(item):\n    queue.push(item, retry_delay)\n"
    assert not reading_ranges(
        "Where does the queue apply the retry delay?", {"runner.py": client, "queue.py": worker}
    )


@pytest.mark.parametrize("question", ["", " ", "a" * 257, "a\nb", "a\0b"])
def test_invalid_questions_leave_the_read_open(question: str) -> None:
    assert not reading_ranges(question, {"x.py": "import a"})


@pytest.mark.parametrize(
    "sources",
    [
        {},
        {"bad/path/../x": "x"},
        {"untrusted\npath": "x"},
        {"a.py": "x\0x"},
        {"huge.py": "é" * 131073},
        {"a.py": "\udcff"},
        {"a.py": ""},
        {"a": "x", "b": "x", "c": "x", "d": "x"},
    ],
)
def test_an_invalid_input_does_not_return_a_partial_plan(sources: dict[str, str]) -> None:
    assert not reading_ranges("Where is the total?", sources)
