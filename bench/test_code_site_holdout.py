"""Only independently pinned, complete call-site captures can establish coverage."""

import hashlib
import json
from copy import deepcopy

import pytest

from bench.code_site_holdout import verify
from bench.test_code_site_quality import CALL, KEY, _capture


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _bytes(rows):
    return b"".join(json.dumps(row).encode() + b"\n" for row in rows)


def _fixture():
    pins, labels, clean, incremental = [], [], [], []
    for language, extension in (("cpp", "cc"), ("python", "py")):
        for repo in ("one", "two"):
            for name in ("positive", "negative"):
                key = dict(KEY, repo=repo, path=f"{name}.{extension}", blob=f"{name}-{extension}")
                pin = dict(
                    key=key,
                    language=language,
                    source="repository",
                    oracle="review",
                    evidence_sha256="a" * 64,
                    inputs_sha256="b" * 64,
                    base_revision="previous",
                )
                pins.append(pin)
                expected = [CALL] if name == "positive" else []
                labels.append(dict(key=key, language=language, expected=expected))
                row = dict(
                    _capture(*expected, key=key),
                    producer="parser",
                    version="1",
                    inputs_sha256=pin["inputs_sha256"],
                )
                clean.append(dict(row, mode="clean", receipt_sha256="c" * 64, base_revision=None))
                incremental.append(
                    dict(row, mode="incremental", receipt_sha256="d" * 64, base_revision="previous")
                )
    minimum = dict(positive_files=2, negative_files=2, repositories=2)
    plan = dict(
        languages={"cpp": minimum, "python": minimum},
        files=pins,
        labels_sha256=_sha(_bytes(labels)),
        producer="parser",
        version="1",
    )
    return tuple(map(deepcopy, (plan, labels, clean, incremental)))


def _verify(tmp_path, plan, labels, clean, incremental, **overrides):
    def save(name, raw):
        path = tmp_path / name
        path.write_bytes(raw)
        return path

    raw = json.dumps(plan).encode()
    pins = dict(
        plan_sha256=_sha(raw),
        clean_sha256=_sha(_bytes(clean)),
        incremental_sha256=_sha(_bytes(incremental)),
    )
    return verify(
        save("plan", raw),
        save("labels", _bytes(labels)),
        save("clean", _bytes(clean)),
        save("incremental", _bytes(incremental)),
        **(pins | overrides),
    )


def test_complete_pairs_keep_descriptive_site_scores(tmp_path):
    plan, labels, clean, incremental = _fixture()
    report = _verify(tmp_path, plan, labels, clean, incremental[::-1])
    assert report["verified"]
    assert report["scores"]["micro"]["clean"]["exact_correct"] == 8
    assert report["coverage"]["python"]["repositories"] == 2
    assert report["coverage"]["cpp"]["negative_files"] == 2
    assert report["coverage"]["cpp"]["positive_files"] == 2


@pytest.mark.parametrize("field", ["plan_sha256", "clean_sha256", "incremental_sha256"])
def test_external_pins_are_required(tmp_path, field):
    with pytest.raises(ValueError, match="digest"):
        _verify(tmp_path, *_fixture(), **{field: "f" * 64})


def test_removing_the_same_control_from_every_file_does_not_pass(tmp_path):
    plan, labels, clean, incremental = _fixture()
    for rows in labels, clean, incremental:
        rows.pop()
    with pytest.raises(ValueError, match="digest"):
        _verify(tmp_path, plan, labels, clean, incremental)
    plan["labels_sha256"] = _sha(_bytes(labels))
    with pytest.raises(ValueError, match="selection"):
        _verify(tmp_path, plan, labels, clean, incremental)


@pytest.mark.parametrize(
    "change",
    [
        dict(mode="clean"),
        dict(version="other"),
        dict(inputs_sha256="e" * 64),
        dict(receipt_sha256="c" * 64),
        dict(base_revision="revision"),
    ],
)
def test_replayed_or_mismatched_builds_are_rejected(tmp_path, change):
    plan, labels, clean, incremental = _fixture()
    incremental[0].update(change)
    with pytest.raises(ValueError, match="provenance"):
        _verify(tmp_path, plan, labels, clean, incremental)


@pytest.mark.parametrize("status", ["skipped", "unsupported"])
def test_unknown_control_states_block_the_language(tmp_path, status):
    plan, labels, clean, incremental = _fixture()
    for rows in clean, incremental:
        rows[-1].update(status=status, file=None)
    report = _verify(tmp_path, plan, labels, clean, incremental)
    assert not report["verified"] and report["coverage"]["cpp"]["verified"]
    assert report["coverage"]["python"]["negative_files"] == 1
    assert report["scores"]["micro"]["unknown"] == 1


@pytest.mark.parametrize(
    "case",
    [
        "deleted",
        "candidate",
        "duplicate_repo",
        "negative",
        "stale",
        "missing",
        "candidate_negative",
    ],
)
def test_other_languages_cannot_substitute_for_a_missing_control(tmp_path, case):
    plan, labels, clean, incremental = _fixture()
    if case == "deleted":
        labels[-1]["deleted"] = True
        for rows in clean, incremental:
            rows[-1].update(_capture(key=labels[-1]["key"], deleted=True))
    if case == "candidate":
        candidate = dict(CALL, confidence=0.5)
        labels[-2]["expected"] = [candidate]
        for rows in clean, incremental:
            rows[-2]["file"]["edges"] = [candidate]
    if case == "duplicate_repo":
        for rows in plan["files"], labels, clean, incremental:
            for row in rows[-2:]:
                row["key"].update(repo="one", scope="other")
    if case == "negative":
        for rows in clean, incremental:
            rows[-1]["file"]["edges"] = [CALL]
    if case == "candidate_negative":
        for rows in clean, incremental:
            rows[-1]["file"]["edges"] = [dict(CALL, confidence=0.5)]
    if case == "stale":
        incremental[-2]["file"]["held_edges"] = [CALL]
    if case == "missing":
        for rows in clean, incremental:
            rows[-2]["file"]["edges"] = []
    plan["labels_sha256"] = _sha(_bytes(labels))
    report = _verify(tmp_path, plan, labels, clean, incremental)
    assert not report["verified"] and report["coverage"]["cpp"]["verified"]
    assert not report["coverage"]["python"]["verified"]


def test_synthetic_files_cannot_supply_independent_repositories(tmp_path):
    plan, labels, clean, incremental = _fixture()
    plan["files"][-1]["source"] = "synthetic"
    report = _verify(tmp_path, plan, labels, clean, incremental)
    assert report["coverage"]["python"]["gaps"] == ["repositories"]


def test_missing_language_and_duplicate_builds_do_not_inflate_coverage(tmp_path):
    plan, labels, clean, incremental = _fixture()
    plan["languages"]["javascript"] = plan["languages"]["python"]
    plan["languages"]["cpp"] = dict(positive_files=3, negative_files=2, repositories=2)
    for rows in plan["files"], labels, clean, incremental:
        duplicate = deepcopy(rows[0])
        duplicate["key"]["build"] = "debug"
        rows.append(duplicate)
    plan["labels_sha256"] = _sha(_bytes(labels))
    report = _verify(tmp_path, plan, labels, clean, incremental)
    assert not report["verified"]
    assert report["coverage"]["javascript"]["repositories"] == 0
    assert report["coverage"]["cpp"]["gaps"] == ["positive_files"]
    assert report["coverage"]["python"]["verified"]


@pytest.mark.parametrize("change", [dict(language="python"), dict(evidence_sha256="c" * 64)])
def test_review_scope_and_origin_must_be_independent(tmp_path, change):
    plan, labels, clean, incremental = _fixture()
    plan["files"][0].update(change)
    with pytest.raises(ValueError, match="language|provenance"):
        _verify(tmp_path, plan, labels, clean, incremental)


def test_distinct_language_labels_and_frozen_minima(tmp_path):
    plan, labels, clean, incremental = _fixture()
    plan["languages"]["Python"] = plan["languages"]["python"]
    with pytest.raises(ValueError, match="language names"):
        _verify(tmp_path, plan, labels, clean, incremental)
    del plan["languages"]["Python"]
    plan["languages"]["python"]["repositories"] = 1
    with pytest.raises(ValueError, match="repositories"):
        _verify(tmp_path, plan, labels, clean, incremental)
