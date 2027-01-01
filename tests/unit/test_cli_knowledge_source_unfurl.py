"""`loom knowledge source update`'s unfurl flags: the option is read first and sent whole
with what the run names changed, `--no-unfurl` turns it off, and every refusal the CLI
answers on its own comes before any update."""

from __future__ import annotations

from typing import Any

import pytest

from server.cli import knowledge_source as cli
from tests.unit.knowledge_source_cli import run_source
from tests.unit.test_cli_knowledge_source import _inspect_answers, _updates

UPDATE = ["update", "--namespace", "docs", "--org", "acme", "--name", "wiki"]
STORED = {
    "hosts": ["docs.example.com"],
    "per_item": 2,
    "timeout_s": None,
    "max_chars": None,
    "key_patterns": ["/s/[a-z]+"],
}


def _inspected(stored: dict[str, Any] | None = STORED, **view: Any) -> dict[str, Any]:
    if stored is None and not view:
        return {}
    return {"unfurl": {"hosts": (stored or {}).get("hosts", []), "stored": stored, **view}}


@pytest.mark.parametrize(
    ("flags", "option"),
    [
        (
            ["--unfurl-host", "wiki.example.com", "--unfurl-host", "docs.example.com"],
            {**STORED, "hosts": ["wiki.example.com", "docs.example.com"]},
        ),
        (["--unfurl-per-item", "3"], {**STORED, "per_item": 3}),
        (["--unfurl-per-item", "setting"], {**STORED, "per_item": None}),
        (
            ["--unfurl-timeout-s", "5", "--unfurl-max-chars", "2000"],
            {**STORED, "timeout_s": 5, "max_chars": 2000},
        ),
        (["--unfurl-key-pattern", "token="], {**STORED, "key_patterns": ["token="]}),
        (["--no-unfurl-key-patterns"], {**STORED, "key_patterns": []}),
    ],
)
def test_an_unfurl_update_changes_only_what_its_flags_name(
    monkeypatch: pytest.MonkeyPatch, flags: list[str], option: dict[str, Any]
) -> None:
    """Fails when the flags are sent alone, which the server stores whole, so a host, limit
    or key pattern the run does not name would be dropped."""
    sent = _inspect_answers(monkeypatch, _inspected())
    assert run_source([*UPDATE, *flags]) == 0
    assert [s["op"] for s in sent] == ["knowledge.source.inspect", "knowledge.source.update"]
    assert _updates(sent) == [{"unfurl": option}]


def test_a_source_with_no_option_takes_one_with_its_hosts(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sent = _inspect_answers(monkeypatch, _inspected(None))
    assert run_source([*UPDATE, "--unfurl-host", "docs.example.com"]) == 0
    assert _updates(sent) == [
        {
            "unfurl": {
                "hosts": ["docs.example.com"],
                "per_item": None,
                "timeout_s": None,
                "max_chars": None,
                "key_patterns": [],
            }
        }
    ]
    assert run_source([*UPDATE, "--unfurl-per-item", "2"]) == 2
    assert "--unfurl-host" in capsys.readouterr().err
    assert len(_updates(sent)) == 1


def test_no_unfurl_turns_it_off_without_reading_it(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _inspect_answers(monkeypatch, _inspected())
    assert run_source([*UPDATE, "--no-unfurl"]) == 0
    assert [s["op"] for s in sent] == ["knowledge.source.update"]
    assert _updates(sent) == [{"unfurl": {"hosts": []}}]


def test_an_option_inspect_shows_no_stored_form_of_is_not_replaced(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an update sends its flags though the caller could not read the stored
    option, which would drop its key patterns."""
    sent = _inspect_answers(monkeypatch, _inspected(None, hosts=["docs.example.com"]))
    assert run_source([*UPDATE, "--unfurl-per-item", "1"]) == 1
    assert [s["op"] for s in sent] == ["knowledge.source.inspect"]
    assert capsys.readouterr().err.splitlines()[-1] == cli._UNFURL_UNREAD


def test_an_unreadable_option_is_replaced_by_one_that_names_its_hosts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = _inspect_answers(monkeypatch, _inspected(None, readable=False))
    assert run_source([*UPDATE, "--unfurl-host", "docs.example.com"]) == 0
    assert _updates(sent)[0]["unfurl"]["hosts"] == ["docs.example.com"]


@pytest.mark.parametrize(
    ("flags", "says"),
    [
        (["--unfurl-host", "a.example.com", "--pause"], "alone"),
        (["--unfurl-host", "a.example.com", "--no-mining"], "alone"),
        (["--no-unfurl", "--unfurl-per-item", "1"], "--no-unfurl"),
        (["--no-unfurl-key-patterns", "--unfurl-key-pattern", "x"], "--unfurl-key-pattern"),
    ],
)
def test_unfurl_flags_that_cannot_go_together_exit_2_before_any_call(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    says: str,
) -> None:
    sent = _inspect_answers(monkeypatch, _inspected())
    assert run_source([*UPDATE, *flags]) == 2
    assert sent == []
    assert says in capsys.readouterr().err


def test_a_limit_that_is_no_whole_number_is_refused_by_the_parser(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit):
        run_source([*UPDATE, "--unfurl-per-item", "two"])
    assert "setting" in capsys.readouterr().err
