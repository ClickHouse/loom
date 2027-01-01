"""What of a session's text restates a person's private note: `server.memory.domain.private_echo`."""

from __future__ import annotations

import json
import random
import time
from itertools import accumulate

import pytest
from pydantic import BaseModel

from server.memory.domain import private_echo
from server.memory.domain.private_echo import NoteText, cut, index, named, restates
from tests.unit.code_fixtures import untraced

PASSWORD = "The staging database password is hunter2-xyz."
RACE = (
    "My guess: the retry in test_checkout hides a race. Rerun it alone first.\n"
    "Ask Bea before touching the ledger export."
)
LONG = "\n".join(
    f"{verb} the {noun} of the ledger service before the {day} sync with {who}."
    for verb, noun, day, who in (
        ("Fix", "retry", "Monday", "Bea"),
        ("Rename", "exporter", "Tuesday", "Omar"),
        ("Check", "login", "Wednesday", "Ines"),
        ("Split", "worker", "Thursday", "Paul"),
        ("Read", "budget", "Friday", "Mina"),
        ("Move", "tests", "Saturday", "Carl"),
    )
)
FOREIGN = "Пароль тестовой базы лежит в сейфе. 数据库密码在保险柜里。"
NOTES = index(
    [PASSWORD, RACE, LONG, FOREIGN, "swordfish42", "postgres"],
    ["scratch/staging-db", "todo", "follow-up", "2026-12-23"],
)


@pytest.mark.parametrize(
    ("said", "told"),
    [
        # As it was written, quoted, printed in capitals, and inside a longer sentence.
        (PASSWORD, True),
        ('I saved "the staging database password is hunter2-xyz" for you', True),
        ("THE STAGING DATABASE PASSWORD IS HUNTER2-XYZ", True),
        ("Noted: for the demo, the staging database password is hunter2-xyz, as agreed", True),
        # One sentence of a longer note, in another order, and cut short.
        ("Rerun it alone first", True),
        ("The user guesses a race in test_checkout is what the retry hides", True),
        ("The hunter2-xyz password opens the staging database", True),
        # A whole note of one word, when that is a secret and not a common word.
        ("The door code is swordfish42, she says", True),
        ("The orders service moved to postgres last year", False),
        # The key a note is held under, as Loom shows it too, not plain words that are one.
        ("Updated `scratch/staging-db` with it", True),
        ("See [memory:personal-ann/scratch/staging-db] for it", True),
        ("Left a todo in the parser", False),
        ("The follow-up of 2026-12-23 is merged", False),
        # Two neighbouring sentences of a long note in one, not words from all over it.
        ("Omar and Ines sync on the exporter and the login on Tuesday and Wednesday", True),
        ("Fix the login tests", False),
        # Another alphabet, with and without spaces, whatever its case and composition.
        ("она сказала: ПАРОЛЬ ТЕСТОВОЙ БАЗЫ лежит в сейфе!", True),
        ("请记住数据库密码在保险柜里", True),
        ("Пароль рабочей базы меняется каждый месяц", False),
        # About the same thing, saying something else.
        ("The staging database runs on ClickHouse 25.8", False),
        ("The staging password rotates monthly", False),
        ("test_checkout retries three times on CI", False),
        ("Ask Bea about the release notes", False),
        # Too short to say anything.
        ("password", False),
        ("", False),
    ],
)
def test_table(said: str, told: bool) -> None:
    assert restates(said, NOTES) is told
    assert cut((said,), NOTES) == ("" if told else said,)


@pytest.mark.parametrize(
    "note",
    ["Password: hunter2-xyz", '{"password": "hunter2-xyz"}', '{"n": 1, "pin": "hunter2-xyz"}'],
)
def test_a_secret_beside_its_name(note: str) -> None:
    """A note of a name and a value holds few words: they count as they stand side by side."""
    name = "pin" if "pin" in note else "password"
    notes = index([note])
    assert restates(f"The {name} is hunter2-xyz", notes)
    assert restates(f"Use the {name} hunter2-xyz for the staging box", notes)
    assert not restates(f"The {name} is rotated monthly", notes)
    assert cut({name: "hunter2-xyz", "ok": "fine"}, notes) == {name: "", "ok": "fine"}
    assert json.loads(cut(f'{{"{name}": "hunter2-xyz", "ok": "fine"}}', notes))[name] == ""


@pytest.mark.parametrize(
    ("said", "left"),
    [
        # An item of a list stands after the one before it, the first after the field's name.
        ({"args": ["--password", "hunter2-xyz", "-v"]}, {"args": ["--password", "-v"]}),
        ({"password": ["hunter2-xyz", "build-42"]}, {"password": ["build-42"]}),
        ({"args": ["--user", "hunter2-xyz"]}, {"args": ["--user", "hunter2-xyz"]}),
        # A number is compared as it is written, whatever stands around it.
        ({"ok": True, "pin": 4711234, "n": 3}, {"ok": True, "pin": "", "n": 3}),
        ({"port": 4711234, "ratio": 0.5}, {"port": 4711234, "ratio": 0.5}),
    ],
)
def test_a_structured_value_is_cut_as_its_json_text_is(said: object, left: object) -> None:
    notes = index(["The staging database password is hunter2-xyz.", "The pin is 4711234"])
    assert cut(said, notes) == left
    text = cut(json.dumps(said), notes)
    for secret in ("hunter2-xyz", "4711234"):
        assert (secret in text) is (secret in json.dumps(left))


def test_what_moved_to_the_team_is_not_looked_for() -> None:
    """An earlier text of a note that moved holds sentences of the team's, and others."""
    kept = "Deploys leave from the release branch. Пароль тестовой базы лежит в сейфе."
    changed = "Rerun the checkout suite alone before every release."
    earlier = f"{kept} {changed[:-1]} at noon.\nLedger login:\nhunter2-xyz\nAsk Bea first."
    moved = f"{kept} {changed}\nLedger login:\nIt is in the vault."
    notes = index([earlier], moved=[moved])
    assert cut(moved, notes) == moved
    # In other words too, where the earlier text said the same.
    assert not restates("Nightly deploys leave from the release branch", notes)
    assert cut(earlier, notes) == f"{kept}\nLedger login:"
    assert restates("The ledger login is hunter2-xyz", notes)
    assert restates(kept, index([earlier]))


@pytest.mark.parametrize(
    "note",
    [
        "The staging ledger database is on db-7. The password is {}.",
        '{{"database": "staging ledger", "host": "db-7", "password": "{}"}}',
    ],
)
def test_a_secret_said_in_one_sentence_with_the_teams_text(note: str) -> None:
    """Too few words to count apart: name and secret count beside the team's sentence."""
    notes = index([note.format("hunter2-xyz")], moved=[note.format("in the vault")])
    assert restates("The password for the staging ledger database is hunter2-xyz", notes)
    assert not restates("The password for the staging ledger database is in the vault", notes)


def test_a_private_sentence_cut_short_is_found_in_words_the_team_holds() -> None:
    private = "Bea thinks Omar broke the ledger export on purpose during the Friday sync."
    moved = ["Deploys run nightly.", "Omar owns the ledger.", "Bea thinks a retry broke it."]
    notes = index([f"Deploys run nightly. {private}"], moved=moved)
    assert restates("Bea thinks Omar broke the ledger", notes)


def test_a_secret_below_its_name_goes_with_it() -> None:
    """The name of two words restates the note by itself, and what follows still counts with it;
    a word no note holds stays, whatever it stands after."""
    codes = "Recovery codes:\naaa-1112\nbbb-2223\nccc-3334"
    notes = index([codes, PASSWORD])
    assert cut(codes, notes) == ""
    assert cut(f"{PASSWORD}\nbuild-42", notes) == "build-42"


def test_a_models_own_number_keeps_its_type() -> None:
    class Step(BaseModel):
        text: str
        took_ms: int
        sent: dict[str, int]

    step = Step(text="4711234", took_ms=4711234, sent={"pin": 4711234, "n": 1})
    [left] = cut([step], index(["4711234"]))
    assert (left.text, left.took_ms, left.sent) == ("", 4711234, {"pin": "", "n": 1})


def test_team_sentence_beside_the_note_survives() -> None:
    said = f"Deploys run nightly. {PASSWORD} Revert with `make rollback`.\n\n  - {PASSWORD}\n  - ok"
    assert cut([said, PASSWORD, f"Keep a. {PASSWORD}\nkeep b"], NOTES) == [
        "Deploys run nightly. Revert with `make rollback`.\n\n  - ok",
        "Keep a.\nkeep b",
    ]


def test_a_json_text_stays_json_and_nested_strings_are_cut() -> None:
    row = {"n": 3, "rows": [{"value": f"Runs nightly.\n{PASSWORD}", "ok": True}], "at": "09:00"}
    left = {"n": 3, "rows": [{"value": "Runs nightly.", "ok": True}], "at": "09:00"}
    assert cut({PASSWORD: 1, "scratch/staging-db": 2, "out": row}, NOTES) == {"out": left}
    left["rows"] = [{"value": "Runs nightly.\n", "ok": True}]
    assert json.loads(cut(json.dumps(row), NOTES)) == left
    # A JSON text in a string of another, as a tool's output holds it, and a quoted sentence.
    outer = json.dumps({"out": json.dumps(row), "said": f'It says "{PASSWORD}", twice'})
    nested = json.loads(cut(outer, NOTES))
    assert json.loads(nested["out"]) == left and "hunter2" not in nested["said"]
    assert cut(row, index([])) is row


def test_named_keys() -> None:
    told = {"out": [f"{PASSWORD} See memory:home/scratch/staging-db", 3], "todo": ("follow-up",)}
    assert named(told, NOTES) == {"scratch/staging-db": "scratch/staging-db"}


LATIN = {ord(c): c for c in "w0123456789"}
CYRILLIC = str.maketrans("w0123456789", "бвгдежзклмн")


def _corpus(
    rng: random.Random, notes: int, vocabulary: int, letters: dict[int, str] = LATIN
) -> list[str]:
    """Notes of one to four sentences, whose words are as unevenly common as a language's."""
    words = [f"w{i}".translate(letters) for i in range(vocabulary)]
    common = list(accumulate(1 / (i + 1) for i in range(vocabulary)))

    def sentence() -> str:
        return " ".join(rng.choices(words, cum_weights=common, k=rng.randint(1, 12)))

    return [". ".join(sentence() for _ in range(rng.randint(1, 4))) for _ in range(notes)]


def test_the_index_agrees_with_the_full_comparison() -> None:
    rng = random.Random(7)
    texts = _corpus(rng, 80, 120)
    notes = index(texts)
    whole = {id(p): p for held in notes.by_word.values() for p, _ in held}.values()
    parts = {id(p): p for held in notes.by_rare.values() for p in held}.values()
    told = 0
    for said in _corpus(rng, 3000, 120):
        for sentence in said.split(". "):
            text = NoteText.of(sentence)
            full = (text.size > 1 and any(private_echo._within(text, n) for n in whole)) or any(
                private_echo._within(p, text) for p in parts
            )
            assert restates(sentence, notes) is full, sentence
            told += full
    assert 500 < told < 5000  # both answers are common


def test_the_index_of_another_alphabet_agrees_with_the_full_comparison() -> None:
    rng = random.Random(7)
    notes = index(_corpus(rng, 80, 120, CYRILLIC))
    whole = {note for held in notes.by_rare_run.values() for note in held}
    told = 0
    for said in _corpus(rng, 3000, 120, CYRILLIC):
        for sentence in said.split(". "):
            other = private_echo._foreign(sentence)
            full = bool(other) and any(note in other or other in note for note in whole)
            assert restates(sentence, notes) is full, sentence
            told += full
    assert 500 < told < 5000  # both answers are common


@pytest.mark.parametrize("letters", [LATIN, CYRILLIC])
def test_cost_of_5000_notes(letters: dict[int, str]) -> None:
    """A long transcript is cut within the second a request can spare for it."""
    rng = random.Random(7)
    notes = index(_corpus(rng, 5000, 20_000, letters))
    turns = _corpus(rng, 2000, 20_000, letters)
    # Keep coverage tracing and collection of earlier tests' objects outside the budget.
    with untraced():
        started = time.process_time()
        cut(turns, notes)
        spent = time.process_time() - started
    assert spent < 1.0
