"""Local line suggestions keep the server's file order and original replies."""

from __future__ import annotations

from copy import deepcopy
from io import StringIO
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from loom.code import CodeClient
from loom.file_selection import FileSelection

pytestmark = pytest.mark.asyncio
_HEAD = "a" * 40
_PATH = "src/jobs.py"
_ASK = "Which check handles a parcel with a missing route_code?"
_BODY = "def handle(parcel):\n    queue = pending()\n    first = queue.pop()\n    return route_code(parcel)\n"


def _row(path: str = _PATH, text: str = _BODY, **changes: Any) -> dict[str, Any]:
    lines = list(StringIO(text, newline="\n"))
    return {
        "path": path,
        "symbol": "",
        "kind": "function",
        "start_line": 1,
        "end_line": len(lines),
        "body": "".join(f"{n}\t{line}" for n, line in enumerate(lines[:3], 1)),
        "granularity": "preview",
        "elided": False,
        "next": f"code.read expected_commit={_HEAD}",
        "via": "both",
        **changes,
    }


def _answer(*rows: dict[str, Any], **changes: Any) -> dict[str, Any]:
    return {
        "results": list(rows) or [_row()],
        "as_of": {"status": "fresh", "commit": _HEAD},
        "retrieval_risk": "low",
        **changes,
    }


async def _choice(reply: dict[str, Any], query: str = _ASK) -> FileSelection:
    agent = Mock(org="test")
    agent.transport.post = AsyncMock(return_value=reply)
    choice = await CodeClient(agent).file_selection(query, namespace="code-lib")
    assert choice.preview is reply and choice.path is None and not choice.shortlist
    agent.transport.post.assert_awaited_once()
    return choice


async def test_show_the_matching_line_after_the_opening_without_changing_the_preview() -> None:
    reply = _answer()
    before = deepcopy(reply)
    choice = await _choice(reply)
    result = choice.preview_lines(
        _ASK, namespace="code-lib", sources={_PATH: _BODY}, expected_commit=_HEAD
    )
    assert result == ((_PATH, (1, 4)),)
    assert reply == before and not choice.shortlist and choice.path is None


@pytest.mark.parametrize(
    ("path", "query", "detail", "expected"),
    [
        ("src/jobs.rs", "Which comparator sorts ranks 080 and 80?", "// 80 precedes 080", (1, 4)),
        (
            "src/Limit.java",
            "How are archived reports published?",
            "archived = 0;\npublish();",
            (1, 4, 5),
        ),
    ],
)
async def test_new_clues_can_be_numbers_or_adjacent_words(
    path: str, query: str, detail: str, expected: tuple[int, ...]
) -> None:
    text = "start() {\n    initialize();\n    process();\n" + detail + "\n}"
    choice = await _choice(_answer(_row(path, text)), query)
    assert choice.preview_lines(
        query, namespace="code-lib", sources={path: text}, expected_commit=_HEAD
    ) == ((path, expected),)


async def test_sharing_bytes_keeps_the_other_path_its_anchor_and_its_matching_line() -> None:
    other = "src/helper.py"
    helper = "def load():\n    entries = list(queue.pending())\n    return parcel\n"
    text = "def run():\n    a\n    b\n    return route_code(parcel)\n"
    choice = await _choice(_answer(_row(other, helper), _row(text=text)))
    assert choice.preview_lines(
        _ASK, namespace="code-lib", sources={other: helper, _PATH: text}, expected_commit=_HEAD
    ) == ((other, (1, 3)), (_PATH, (1, 4)))
    # One path cannot draw bytes from an unseen file.
    alone = await _choice(_answer(_row(text=text)))
    assert not alone.preview_lines(
        _ASK, namespace="code-lib", sources={other: helper, _PATH: text}, expected_commit=_HEAD
    )


@pytest.mark.parametrize(
    ("lent", "ending", "fits"),
    [
        ("11", "\n", False),  # The last line can lend only 13 bytes.
        ("1\n", "", False),  # A separator between lines would cost one byte too many.
        ("11\n", "\n", True),
        ("11", "", True),
        ("11\n", "", True),
        ("11\n", "\r\n", False),
        ("1\r\n", "\n", False),
    ],
)
async def test_lending_fits_both_physical_endings_and_lf_separators(
    lent: str, ending: str, fits: bool
) -> None:
    other = "src/other.py"
    texts = {
        other: "def fetch():\n    x\n    return " + lent,
        _PATH: "def run():\n    a\n    b\n    return route_code(parcel)" + ending,
    }
    choice = await _choice(_answer(*(_row(path, text) for path, text in texts.items())))
    selected = choice.preview_lines(
        _ASK, namespace="code-lib", sources=texts, expected_commit=_HEAD
    )
    assert selected == (((other, (1, 2)), (_PATH, (1, 4))) if fits else ())


async def test_normalizing_crlf_cannot_create_an_extra_byte_to_lend() -> None:
    texts = {
        "src/other.py": "def fetch():\n    x\n    return 11",
        _PATH: "def run():\n    a\r\n    b\n    return route_code(parcel)\n",
    }
    choice = await _choice(_answer(*(_row(path, text) for path, text in texts.items())))
    # A reader may normalize CRLF and keep the final line unterminated.
    assert not choice.preview_lines(
        _ASK, namespace="code-lib", sources=texts, expected_commit=_HEAD
    )


async def test_an_internal_crlf_and_unterminated_final_line_cannot_cancel_out() -> None:
    texts = {
        "src/other.py": "def fetch():\n    x\n    return 11111\n",
        _PATH: "def run():\n    a\n    b\n    route_code = 0\r\n    missing",
    }
    choice = await _choice(_answer(*(_row(path, text) for path, text in texts.items())))
    # Splitting on LF keeps the CR in line four. Joining numbered lines
    # would then cost one extra byte even though the physical sizes match.
    assert not choice.preview_lines(
        _ASK, namespace="code-lib", sources=texts, expected_commit=_HEAD
    )


async def test_only_read_the_visible_implementation_once() -> None:
    class ReadOnce(dict[str, str]):
        def get(self, key: str, default: Any = None) -> Any:
            return self.pop(key)

    hidden = "tests/test_jobs.py"
    choice = await _choice(_answer(_row(hidden), _row()))
    texts = ReadOnce({_PATH: _BODY})
    assert choice.preview_lines(
        _ASK, namespace="code-lib", sources=texts, expected_commit=_HEAD
    ) == ((_PATH, (1, 4)),)
    assert not texts


async def test_an_equal_rival_or_an_unverified_other_opening_keeps_the_preview() -> None:
    other = "src/other.py"
    choice = await _choice(_answer(_row(), _row(other)))
    for text in (_BODY, _BODY.replace("pending", "waiting"), ""):
        assert not choice.preview_lines(
            _ASK, namespace="code-lib", sources={_PATH: _BODY, other: text}, expected_commit=_HEAD
        )


@pytest.mark.parametrize(
    "change",
    [
        {"ambiguous": True},
        {"partial": True},
        {"has_more": True},
        {"next_cursor": "opaque"},
        {"coverage": {"complete": False}},
        {"as_of": {"status": "fresh", "commit": _HEAD, "namespace": "elsewhere"}},
        {"as_of": {"status": "fresh", "commit": _HEAD, "stale": True}},
        {"namespace": "elsewhere"},
        {"org": "elsewhere"},
        {"retrieval_risk": "high"},
        {"results": [_row(namespace="elsewhere")]},
        {"results": [_row(tier="overlay")]},
        {"results": [_row(elided=True)]},
        {"results": [_row(path="../jobs.py")]},
        {"results": [_row(), _row()]},
        {"results": [_row(next="code.read")]},
        {"results": [_row(body="1\tdef handle(parcel):\n4\tbad\n")]},
    ],
)
async def test_uncertain_replies_do_not_consult_sources(change: dict[str, Any]) -> None:
    choice = await _choice(_answer(**change))
    sources = Mock(spec=dict)
    assert not choice.preview_lines(
        _ASK, namespace="code-lib", sources=sources, expected_commit=_HEAD
    )
    sources.get.assert_not_called()


async def test_request_scope_and_revision_must_match_even_for_unlabelled_hits() -> None:
    choice = await _choice(_answer())
    for namespace, head in (("elsewhere", _HEAD), ("code-lib", "b" * 40)):
        assert not choice.preview_lines(
            _ASK, namespace=namespace, sources={_PATH: _BODY}, expected_commit=head
        )


async def test_an_existing_shortlist_does_not_trigger_a_local_read() -> None:
    agent = Mock(org="test")
    agent.transport.post = AsyncMock(return_value=_answer(_row()))
    choice = await CodeClient(agent).file_selection("jobs", namespace="code-lib")
    assert choice.shortlist == (_PATH,)
    sources = Mock(spec=dict)
    assert not choice.preview_lines(
        "jobs", namespace="code-lib", sources=sources, expected_commit=_HEAD
    )
    sources.get.assert_not_called()


async def test_a_reader_cannot_extend_another_hit_during_the_check() -> None:
    other = "src/other.py"
    row = _row(other, end_line=3)
    opener = "def run():\n    pass\n"
    choice = await _choice(_answer(_row(text=opener), row))

    class Reader(dict[str, str]):
        def get(self, key: str, default: Any = None) -> Any:
            row["end_line"] = 4
            return self[key]

    assert not choice.preview_lines(
        _ASK,
        namespace="code-lib",
        sources=Reader({_PATH: opener, other: _BODY}),
        expected_commit=_HEAD,
    )


@pytest.mark.parametrize(
    "text",
    [
        _BODY.replace("route_code", "unknown"),
        _BODY.replace("pending", "missing"),  # The extra line would discard a query term.
        _BODY.replace("route_code", "route_code\x1b"),
        _BODY.replace("route_code", "route_code\u202e"),
        _BODY.replace("route_code", "route_code\x00"),
        _BODY.replace("route_code", "route_code\ud800"),
        _BODY + ("é" * 131_072),
    ],
)
async def test_unhelpful_unsafe_or_oversized_text_keeps_the_opening(text: str) -> None:
    choice = await _choice(_answer(_row(text=text)))
    assert not choice.preview_lines(
        _ASK, namespace="code-lib", sources={_PATH: text}, expected_commit=_HEAD
    )


@pytest.mark.parametrize(
    "changes",
    [{"end_line": 3}, {"end_line": 5}, {"kind": "class_skeleton"}, {"kind": "unknown"}],
)
async def test_do_not_cross_the_visible_unit_extent(changes: dict[str, Any]) -> None:
    choice = await _choice(_answer(_row(**changes)))
    assert not choice.preview_lines(
        _ASK, namespace="code-lib", sources={_PATH: _BODY}, expected_commit=_HEAD
    )


async def test_limit_characters_per_line_and_utf8_bytes_in_total() -> None:
    prefix = "def start():\n" + "    # " + "a" * 85 + "\n" + "    # " + "b" * 85 + "\n"
    for last, allowed in (
        ("route_code " + "a" * 133, True),
        ("route_code " + "a" * 134, False),
        ("route_code " + "é" * 125, False),
    ):
        text = prefix + last
        choice = await _choice(_answer(_row(text=text)))
        result = choice.preview_lines(
            _ASK, namespace="code-lib", sources={_PATH: text}, expected_commit=_HEAD
        )
        assert bool(result) is allowed


async def test_physical_lines_survive_the_omission_of_a_long_line_and_crlf() -> None:
    opening = "9\tdef send():\r\n10\t    data = load_and_parse_payload()\r\n"
    text = (
        "\r\n" * 7
        + "#" * 145
        + "\r\n"
        + "def send():\r\n    data = load_and_parse_payload()\r\n    return route_code(data)\r\n"
    )
    choice = await _choice(_answer(_row(start_line=8, end_line=11, body=opening)))
    assert choice.preview_lines(
        _ASK, namespace="code-lib", sources={_PATH: text}, expected_commit=_HEAD
    ) == ((_PATH, (9, 11)),)
    assert not choice.preview_lines(
        _ASK, namespace="code-lib", sources={_PATH: text.replace("\r", "")}, expected_commit=_HEAD
    )
