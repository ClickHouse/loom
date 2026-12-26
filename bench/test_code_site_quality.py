"""Local graph quality checks use complete, independently identified files."""

import json

import pytest

from bench.code_site_quality import compare

KEY = dict(
    scope="org/view", repo="project", revision="revision", path="x.cc", blob="hash", build="opt"
)
CALL = dict(
    from_qualified_name="run",
    to_qualified_name="use",
    to_signature="(int)",
    line=4,
    site_ranges=[[80, 90], [95, 100]],
)
REF = dict(key=KEY, language="cpp", expected=[CALL])


def _capture(*edges, key=KEY, held=(), deleted=False):
    return dict(
        key=key,
        status="deleted" if deleted else "present",
        file=dict(path=key["path"], edges=edges, held_edges=held, deleted=deleted),
    )


def _run(tmp_path, labels, clean, incremental):
    def save(name, records):
        path = tmp_path / name
        path.write_text("".join(json.dumps(row) + "\n" for row in records))
        return path

    return compare(save("gold", labels), save("clean", clean), save("incremental", incremental))


def test_expands_grouped_invocations_and_preserves_duplicates(tmp_path):
    a, b = [dict(CALL, site_ranges=[span]) for span in CALL["site_ranges"]]
    both = _capture(CALL)
    split = _run(tmp_path, [REF], [both], [_capture(b, a)])
    assert split["differences"] == []
    assert split["micro"]["incremental"]["exact_correct"] == 2
    dup = _run(tmp_path, [REF], [both], [_capture(a, a)])["micro"]
    assert dup["changed"] == 1
    assert dup["incremental"]["exact_precision"] == dup["incremental"]["exact_recall"] == 0.5
    assert dup["clean"]["exact_precision_wilson95"][0] < 0.99


@pytest.mark.parametrize(
    "change",
    [
        dict(from_qualified_name="other"),
        dict(from_signature="(x)"),
        dict(to_signature="(bool)"),
        dict(to_qualified_name="run", from_qualified_name="use"),
        dict(line=5),
        dict(site_ranges=[[81, 90]]),
    ],
)
def test_exact_identity(tmp_path, change):
    out = _run(tmp_path, [REF], [_capture(CALL)], [_capture(CALL | change)])
    assert out["micro"]["incremental"]["exact_correct"] == 0
    assert out["differences"] == [dict(key=KEY, parity=False)]


def test_unlocated_held_and_negative(tmp_path):
    negative = dict(REF, expected=[])
    result = _run(
        tmp_path, [negative], [_capture(held=[CALL])], [_capture(dict(CALL, site_ranges=[]))]
    )["micro"]
    assert result["clean"]["held"] == 2
    assert result["clean"]["exact_precision"] is None
    assert result["incremental"]["exact_unlocated"] == 1
    assert result["incremental"]["exact_negative_violations"] == 1
    assert result["incremental"]["exact_recall"] is None
    assert result["changed"] == 1


def test_candidates_never_count_as_exact_and_float32_matches_store(tmp_path):
    possible = dict(CALL, confidence=0.8)
    stored = dict(possible, confidence=0.800000011920929)
    labels = [dict(REF, expected=[possible])]
    good = _run(tmp_path, labels, [_capture(possible)], [_capture(stored)])["micro"]
    assert good["changed"] == good["clean"]["exact_emitted"] == 0
    assert good["incremental"]["candidate_correct"] == 2
    wrong = _run(tmp_path, labels, [_capture(possible)], [_capture(CALL)])["micro"]
    assert wrong["changed"] == 1
    assert wrong["incremental"]["exact_precision"] == 0
    assert wrong["incremental"]["candidate_recall"] == 0


def test_missing_coverage_costs_recall_and_cannot_establish_parity(tmp_path):
    key = dict(KEY, repo="lib", path="src.py")
    other = dict(REF, key=key, language="python", expected=[dict(CALL, site_ranges=[[1, 5]])])
    captures = [_capture(CALL), dict(key=key, status="unsupported", file=None)]
    score = _run(tmp_path, [REF, other], captures, list(reversed(captures)))
    assert score["micro"]["clean"]["exact_recall"] == 2 / 3
    assert score["micro"]["unknown"] == 1
    assert score["differences"] == [dict(key=key, parity=None)]
    for group in ("languages", "repositories"):
        assert score[group]["macro"]["clean"]["exact_recall"] == dict(mean=0.5, groups=2)
        assert score[group]["macro"]["clean"]["exact_precision"]["groups"] == 1


def test_deletion_is_not_an_empty_file(tmp_path):
    out = _run(
        tmp_path, [dict(REF, deleted=True, expected=[])], [_capture(deleted=True)], [_capture()]
    )["micro"]
    assert out["changed"] == out["incremental"]["state_errors"] == 1
    assert out["clean"]["state_errors"] == 0


@pytest.mark.parametrize(
    "invalid",
    [
        [],
        [_capture(), _capture()],
        [_capture(), _capture(key=dict(KEY, blob="other"))],
        [_capture(key=dict(KEY, build="debug"))],
        [_capture(key=dict(KEY, scope="other"))],
        [_capture(key=dict(KEY, blob="stale"))],
        [_capture(key=dict(KEY, revision="other"))],
        [_capture(dict(CALL, confidence=0.999999999))],
        [_capture(dict(CALL, confidenc=0.8))],
        [_capture(dict(CALL, line="4"))],
        [_capture(dict(CALL, site_ranges=[[2, 1]]))],
        [_capture(CALL, deleted=True)],
        [dict(key=KEY, status="present", file=None)],
    ],
)
def test_invalid_comparisons_fail(tmp_path, invalid):
    with pytest.raises(ValueError):
        _run(tmp_path, [REF], [_capture(CALL)], invalid)


@pytest.mark.parametrize("labels", [[CALL, CALL], [dict(CALL, site_ranges=[])]])
def test_ambiguous_or_missing_locations_in_truth(tmp_path, labels):
    with pytest.raises(ValueError):
        _run(tmp_path, [dict(REF, expected=labels)], [_capture()], [_capture()])


def test_repository_groups_qualify_names_by_scope(tmp_path):
    key = dict(KEY, scope="other")
    other = dict(REF, key=key, expected=[dict(CALL, site_ranges=[[1, 5]])])
    captures = [_capture(CALL), _capture(key=key)]
    result = _run(tmp_path, [REF, other], captures, captures)["repositories"]
    assert result["macro"]["clean"]["exact_recall"] == dict(mean=0.5, groups=2)
    assert {item["scope"] for item in result["groups"]} == {"org/view", "other"}


def test_candidate_on_positive_file_counts_against_precision_only(tmp_path):
    data = [_capture(CALL, dict(CALL, confidence=0.8, to_qualified_name="spurious"))]
    result = _run(tmp_path, [REF], data, data)["micro"]["clean"]
    assert result["candidate_precision"] == result["candidate_negative_violations"] == 0
