"""The fixtures a spec pins: their digest, which names and bytes move and nothing else
does, and the bounds and layout the harness refuses them past."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest
from loom_source_worker.conformance.fixtures import (
    FIXTURE_FILE_BYTES_MAX,
    FIXTURE_FILES_MAX,
    FixtureRefused,
    PersonName,
    fixtures_digest,
    load_fixtures,
)
from loom_source_worker.mapping import load
from loom_source_worker.readers.mcp_mapped import mcp_reader
from pydantic import TypeAdapter, ValidationError

_PAIR = Path(__file__).parent / "fixtures" / "conformance" / "listing" / "meets" / "fixtures"


def _written(directory: Path, files: dict[str, bytes]) -> Path:
    for name, data in files.items():
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return directory


def _refused(directory: Path) -> str:
    with pytest.raises(FixtureRefused) as refused:
        fixtures_digest(directory)
    return refused.value.rule


def test_the_digest_follows_names_and_bytes_only(tmp_path: Path) -> None:
    files = {"manifest.json": b"{}", "e0/a.json": b"[1]", "e0/b.json": b"[2]", "e1/c.json": b"3"}
    one = _written(tmp_path / "one", files)
    two = _written(tmp_path / "two", dict(reversed(files.items())))
    os.utime(two / "e0" / "a.json", (1_000_000, 1_000_000))
    (two / "e1" / "c.json").chmod(0o600)
    assert fixtures_digest(one) == fixtures_digest(two)

    (two / "e0" / "b.json").write_bytes(b"[3]")
    assert fixtures_digest(one) != fixtures_digest(two)
    (two / "e0" / "b.json").write_bytes(b"[2]")
    (two / "e0" / "b.json").rename(two / "e0" / "d.json")
    assert fixtures_digest(one) != fixtures_digest(two)


def test_a_symlink_anywhere_is_refused(tmp_path: Path) -> None:
    directory = _written(tmp_path / "fixtures", {"manifest.json": b"{}", "e0/a.json": b"{}"})
    (directory / "e0" / "b.json").symlink_to(directory / "e0" / "a.json")
    assert _refused(directory) == "symlink"
    linked = tmp_path / "linked"
    linked.symlink_to(directory, target_is_directory=True)
    (directory / "e0" / "b.json").unlink()
    assert _refused(linked) == "symlink"


def test_too_many_files_are_refused(tmp_path: Path) -> None:
    files = {f"e0/{n:04}.json": b"{}" for n in range(FIXTURE_FILES_MAX)}
    directory = _written(tmp_path / "fixtures", files)
    fixtures_digest(directory)
    (directory / "manifest.json").write_bytes(b"{}")
    assert _refused(directory) == "too_many"


def test_a_file_too_large_is_refused(tmp_path: Path) -> None:
    directory = _written(tmp_path / "fixtures", {"e0/big.json": b"x" * FIXTURE_FILE_BYTES_MAX})
    fixtures_digest(directory)
    (directory / "e0" / "big.json").write_bytes(b"x" * (FIXTURE_FILE_BYTES_MAX + 1))
    assert _refused(directory) == "too_large"


def test_fixtures_that_are_absent_are_refused(tmp_path: Path) -> None:
    assert _refused(tmp_path / "absent") == "missing"
    (tmp_path / "file").write_bytes(b"{}")
    assert _refused(tmp_path / "file") == "missing"


def test_a_manifest_with_an_unknown_key_is_refused(tmp_path: Path) -> None:
    directory = tmp_path / "fixtures"
    shutil.copytree(_PAIR, directory)
    loaded = load_fixtures(directory, sha256=fixtures_digest(directory))
    assert (loaded.name, len(loaded.epochs)) == ("fixtures", 1)

    manifest = json.loads((directory / "manifest.json").read_text())
    manifest["expect"]["pages"] = 3
    (directory / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(FixtureRefused) as refused:
        load_fixtures(directory, sha256=fixtures_digest(directory))
    assert refused.value.rule == "manifest"


def test_fixtures_off_their_digest_are_refused_before_they_are_read(tmp_path: Path) -> None:
    directory = tmp_path / "fixtures"
    shutil.copytree(_PAIR, directory)
    pinned = fixtures_digest(directory)
    (directory / "manifest.json").write_text("not json")
    with pytest.raises(FixtureRefused) as refused:
        load_fixtures(directory, sha256=pinned)
    assert refused.value.rule == "digest"


@pytest.mark.parametrize(
    "exchange",
    [
        {"request": {"method": "GET", "path": "/a"}},
        {"request": {"method": "GET", "path": "/a"}, "response": {"status": "200"}},
        {"request": {"method": "GET", "path": "/a"}, "response": {"status": 200, "body": 1}},
    ],
)
def test_an_exchange_that_is_not_one_is_refused(tmp_path: Path, exchange: object) -> None:
    manifest = {"version": 1, "transport": "http", "epochs": ["e0"], "expect": {}}
    directory = _written(
        tmp_path / "fixtures",
        {
            "manifest.json": json.dumps(manifest).encode(),
            "e0/a.json": json.dumps(exchange).encode(),
        },
    )
    with pytest.raises(FixtureRefused) as refused:
        load_fixtures(directory, sha256=fixtures_digest(directory))
    assert refused.value.rule == "manifest"


async def test_a_recorders_epoch_replays_as_it_was_recorded(tmp_path: Path) -> None:
    """Fails when an epoch in the layout `record_mapped.py --epoch` writes is refused, or
    replays other answers than the ones recorded."""
    example = Path(__file__).parent / "fixtures" / "mapped" / "example"
    directory = tmp_path / "fixtures"
    shutil.copytree(example, directory / "e0", ignore=shutil.ignore_patterns("mapping.json"))
    manifest = {"version": 1, "transport": "mcp", "scope": "scope-0001", "epochs": ["e0"]}
    (directory / "manifest.json").write_text(json.dumps({**manifest, "expect": {}}))
    (epoch,) = load_fixtures(directory, sha256=fixtures_digest(directory)).epochs
    mapping = load((example / "mapping.json").read_bytes())
    reader = mcp_reader(mapping, epoch.caller(), items=[], scope=epoch.scope)
    deadline = asyncio.get_running_loop().time() + 30
    pages = [page async for page in reader.list_since(None, full=True, deadline=deadline)]
    assert [item.id for page in pages for item in page.items] == [
        "doc-0001",
        "doc-0002",
        "doc-0003",
        "doc-0004",
    ]
    assert await reader.removed("doc-0005", deadline=deadline) == "gone"
    assert epoch.misses == 0


_PERSONS = Path(__file__).parent / "fixtures" / "conformance" / "person_listing" / "meets"


def _persons_copy(tmp_path: Path) -> Path:
    copied = tmp_path / "fixtures"
    shutil.copytree(_PERSONS / "fixtures", copied)
    return copied


def _loaded(directory: Path) -> object:
    return load_fixtures(directory, sha256=fixtures_digest(directory))


def _manifest_refused(directory: Path) -> str:
    with pytest.raises(FixtureRefused) as refused:
        _loaded(directory)
    return refused.value.rule


def test_each_persons_epochs_load_and_one_byte_of_them_moves_the_digest(tmp_path: Path) -> None:
    directory = _persons_copy(tmp_path)
    loaded = load_fixtures(directory, sha256=fixtures_digest(directory))
    assert {p: sorted(epochs) for p, epochs in loaded.persons.items()} == {
        "a": ["e0", "e1"],
        "b": ["e0"],
    }
    assert loaded.epochs == () and loaded.manifest.expect.person_listing is not None
    before = fixtures_digest(directory)
    listed = directory / "persons" / "b" / "e0" / "list-1.json"
    listed.write_bytes(listed.read_bytes() + b"\n")
    assert fixtures_digest(directory) != before


def test_a_person_directory_the_ground_truth_does_not_name_is_refused(tmp_path: Path) -> None:
    directory = _persons_copy(tmp_path)
    shutil.copytree(directory / "persons" / "b", directory / "persons" / "c")
    assert _manifest_refused(directory) == "manifest"


@pytest.mark.parametrize("person", ["../x", "a" * 17, "B", "1b"])
def test_a_person_name_that_is_no_directory_name_is_refused(tmp_path: Path, person: str) -> None:
    """Fails when a manifest whose ground truth names a person that is no directory name
    of the persons tree loads."""
    directory = _persons_copy(tmp_path)
    manifest = json.loads((directory / "manifest.json").read_text())
    renamed = json.dumps(manifest["expect"]["person_listing"]).replace('"b"', json.dumps(person))
    manifest["expect"]["person_listing"] = json.loads(renamed)
    (directory / "manifest.json").write_text(json.dumps(manifest))
    shutil.rmtree(directory / "persons" / "b")
    assert _manifest_refused(directory) == "manifest"


@pytest.mark.parametrize(
    ("name", "valid"),
    [
        ("a", True),
        ("b_2", True),
        ("a" * 16, True),
        ("../x", False),
        ("a" * 17, False),
        ("1b", False),
    ],
)
def test_a_person_name_matches_the_pattern_whole(name: str, valid: bool) -> None:
    """Fails when the name pattern matches anywhere in the string rather than all of it:
    each refused name holds a part that is a valid name."""
    adapter = TypeAdapter(PersonName)
    if valid:
        assert adapter.validate_python(name) == name
    else:
        with pytest.raises(ValidationError):
            adapter.validate_python(name)


def test_a_person_directory_without_an_epoch_is_refused(tmp_path: Path) -> None:
    directory = _persons_copy(tmp_path)
    (directory / "persons" / "b" / "notes.json").write_bytes(b"{}")
    assert _manifest_refused(directory) == "manifest"


def test_a_persons_tree_without_a_ground_truth_is_refused(tmp_path: Path) -> None:
    directory = _persons_copy(tmp_path)
    manifest = json.loads((directory / "manifest.json").read_text())
    del manifest["expect"]["person_listing"]
    (directory / "manifest.json").write_text(json.dumps(manifest))
    assert _manifest_refused(directory) == "manifest"


def _equal_invariant(truth: dict[str, Any]) -> None:
    """A third person who opens what `a` opens is the invariant's other person, so only
    the rule that the invariant persons' ground truths differ breaks."""
    truth["opens"]["c"] = list(truth["opens"]["a"])
    truth["invariant"]["persons"] = ["a", "c"]


_BROKEN = {
    "persons": lambda t: t["opens"].pop("b") and None,
    "exposed_by": lambda t: t["exposed"].update(by="a"),
    "exposed_by_item": lambda t: t["exposed"].update(item="doc-0009"),
    "exposed_denied": lambda t: t["exposed"].update(item="doc-0003"),
    "revoked": lambda t: t["revoked"].update(item="doc-0002"),
    "invariant": lambda t: t["invariant"].update(persons=["a", "a"]),
    "invariant_item": lambda t: t["invariant"].update(item="doc-0001"),
    "invariant_equal": _equal_invariant,
    "too_many_ids": lambda t: t["opens"]["a"].extend(f"id-{n}" for n in range(10_001)),
    "shape": lambda t: t["revoked"].update(extra="x"),
}


@pytest.mark.parametrize("rule", sorted(_BROKEN))
def test_a_ground_truth_that_breaks_a_rule_is_refused(tmp_path: Path, rule: str) -> None:
    """Fails when a ground truth no verdict can be judged from loads: the criterion would
    then judge every listing against a truth that contradicts itself."""
    directory = _persons_copy(tmp_path)
    if rule == "persons":
        shutil.rmtree(directory / "persons" / "b")
    manifest = json.loads((directory / "manifest.json").read_text())
    _BROKEN[rule](manifest["expect"]["person_listing"])
    (directory / "manifest.json").write_text(json.dumps(manifest))
    assert _manifest_refused(directory) == "manifest"
