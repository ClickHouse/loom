"""bench/judge_calibration.py --labels-from loom: people's labels on a namespace's assistant
answers, paged from assistant.feedback.list, written as `HumanLabel` lines under each
labeler's pseudonym, never the stored key."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from bench import judge_calibration as jc

ORG = "acme"
RUN_1, RUN_2 = "assistant-" + "1" * 32, "assistant-" + "2" * 32
ADA, BO = "ada@example.com", "bo@example.com"


def _label(labeler: str, label: str, kind: str = "person") -> dict[str, Any]:
    return {
        "label": label,
        "labeler": labeler,
        "labeler_kind": kind,
        "recorded_at": "2026-03-01T12:00:00",
        "fingerprint": "",
        "note": "",
        "note_withheld": False,
        "closed": False,
    }


def _item(run_id: str, *labels: dict[str, Any]) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "answered_at": "2026-03-01T11:59:00",
        "effective": {"label": labels[0]["label"], "labeler_kind": "person"},
        "labels": list(labels),
        "cited_items": [],
        "cited_hidden": 0,
        "namespaces_read_count": 1,
    }


PAGES = {
    "": {
        "items": [
            _item(
                RUN_1,
                _label(ADA, "wrong"),
                _label(BO, "correct"),
                _label("sa:triage-bot", "wrong", "automation"),
                _label("judge:jf1:" + "c" * 32, "wrong", "judge"),
            )
        ],
        "next_cursor": "page-2",
    },
    "page-2": {
        "items": [_item(RUN_2, _label(ADA, "partly_correct"), _label(BO, "retracted"))],
        "next_cursor": "",
    },
}


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """A server answering the two pages; the bodies and headers it was sent."""
    sent: list[dict[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/assistant.feedback.list"
        body = json.loads(request.content)
        sent.append({**body, "authorization": request.headers.get("authorization")})
        return httpx.Response(200, json=PAGES[body["cursor"]])

    real = httpx.Client

    def mocked(*a: Any, **k: Any) -> httpx.Client:
        return real(*a, transport=httpx.MockTransport(answer), **k)

    monkeypatch.setattr(jc.httpx, "Client", mocked)
    return sent


def _main(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    monkeypatch.setattr("sys.argv", ["judge_calibration.py", *argv])
    return jc.main()


def test_the_export_writes_one_line_per_persons_label_over_every_page(
    server: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LOOM_BASE_URL", "http://loom.invalid")
    monkeypatch.setenv("LOOM_API_KEY", "tok-1")
    monkeypatch.setenv("LOOM_ORG", ORG)
    out = tmp_path / "labels.jsonl"
    argv = ["--labels-from", "loom", "--namespace", "support", "--since", "2026-01-01"]
    assert _main(monkeypatch, *argv, "--labels-out", str(out)) == 0

    assert [s["cursor"] for s in server] == ["", "page-2"]
    assert server[0] == {
        "org": ORG,
        "namespace": "support",
        "since": "2026-01-01",
        "labeler_kind": "person",
        "include_notes": False,
        "limit": 200,
        "cursor": "",
        "authorization": "Bearer tok-1",
    }
    ada, bo = jc.labeler_pseudonym(ORG, ADA), jc.labeler_pseudonym(ORG, BO)
    assert [json.loads(line) for line in out.read_text().splitlines()] == [
        {"answer_id": RUN_1, "label": "wrong", "labeler": ada, "labeler_kind": "person"},
        {"answer_id": RUN_1, "label": "correct", "labeler": bo, "labeler_kind": "person"},
        {"answer_id": RUN_2, "label": "partly_correct", "labeler": ada, "labeler_kind": "person"},
    ]
    assert ada != bo and len(ada) == 16
    raw = out.read_bytes()
    for key in (ADA, BO, "sa:triage-bot", "judge:jf1"):
        assert key.encode() not in raw


def test_a_pseudonym_keeps_labelers_apart_within_an_org_only() -> None:
    assert jc.labeler_pseudonym(ORG, ADA) == jc.labeler_pseudonym(ORG, ADA)
    assert jc.labeler_pseudonym(ORG, ADA) != jc.labeler_pseudonym("globex", ADA)


def test_labels_read_back_as_written_and_a_line_missing_a_key_is_named(tmp_path: Path) -> None:
    labels = [
        jc.HumanLabel(RUN_1, "wrong", "0123456789abcdef", "person"),
        jc.HumanLabel(RUN_2, "correct", "fedcba9876543210", "person"),
    ]
    path = tmp_path / "out" / "labels.jsonl"
    jc.write_labels(path, labels)
    assert jc.read_labels(path) == labels
    assert path.read_text().splitlines()[0] == (
        '{"answer_id": "' + RUN_1 + '", "label": "wrong", "labeler": "0123456789abcdef", '
        '"labeler_kind": "person"}'
    )
    path.write_text(path.read_text() + '{"answer_id": "x", "label": "wrong", "labeler": "y"}\n')
    with pytest.raises(ValueError, match=r"labels\.jsonl:3: no 'labeler_kind'"):
        jc.read_labels(path)


@pytest.mark.parametrize(
    ("line", "error"), [("[1, 2]", "not a JSON object"), ('{"answer_id": ', "not JSON")]
)
def test_a_line_that_is_not_a_json_object_is_named(tmp_path: Path, line: str, error: str) -> None:
    path = tmp_path / "labels.jsonl"
    path.write_text("\n" + line + "\n")
    with pytest.raises(ValueError, match=rf"labels\.jsonl:2: {error}"):
        jc.read_labels(path)


def test_the_dataset_mode_needs_a_dataset(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(SystemExit) as stopped:
        _main(monkeypatch, "--labels-from", "dataset")
    assert stopped.value.code == 2


def test_the_export_needs_the_server_the_org_and_the_namespace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("LOOM_BASE_URL", raising=False)
    monkeypatch.setenv("LOOM_ORG", ORG)
    out = tmp_path / "labels.jsonl"
    assert _main(monkeypatch, "--labels-from", "loom", "--labels-out", str(out)) == 2
    assert not out.exists()
