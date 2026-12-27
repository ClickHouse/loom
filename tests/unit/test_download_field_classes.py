"""`GET /v1/knowledge.download` for a reader whose access does not include a field class
(`download_routes._download`): the text download reads each value the document holds
under the class as `masked`, and the original file, whose bytes cannot be masked, is
refused (403 `field_class_not_granted`) when the document holds such a value.

A defect these fail on: a text download, or its file name, that spells a classed value;
the original bytes of a document with a classed value served to that reader; and an
original refused to a reader who holds the class, or of a document with no such value.
The route runs on the real app with the store and the blob store faked, as in
test_knowledge_download_text.py.
"""

from __future__ import annotations

import hashlib
from typing import Any

import pytest
from fastapi.testclient import TestClient

from server.auth import fail_closed, field_access
from server.core.field_classes import EVERY, MASKED, Declaration, Held, OrgClasses
from server.knowledge.app import field_masking
from server.knowledge.store import field_classes as store
from tests.unit.test_knowledge_download_text import _row, _serve

NAMESPACE = "team-alerts"
ADDRESS = "agents/alert-digest-2026-09-19.json"
URL = f"/v1/knowledge.download?org=acme&namespace={NAMESPACE}&source_uri={ADDRESS}"
ORIGINAL = b"%PDF-1.7 the original bytes for ACME-7"
SHA = hashlib.sha256(ORIGINAL).hexdigest()


class _Classes:
    def __init__(self) -> None:
        self.held = Held(False)
        # The classes are read while a role they rest on cannot be: the read notes it.
        self.unverified = False
        self.values = [store.ItemValue(NAMESPACE, ADDRESS, "customer", "ACME-7", "keyword")]


@pytest.fixture
def classes(monkeypatch: pytest.MonkeyPatch) -> _Classes:
    c = _Classes()
    declared = [Declaration(NAMESPACE, "customer", "customer_id", "facet:alerts/customer")]

    async def org_classes(org: str) -> OrgClasses:
        return OrgClasses.build(declared)

    async def held(org: str, namespace: str) -> Held:
        if c.unverified:
            fail_closed.note_unreadable()
        return c.held

    async def item_values(org: str, items: Any, pairs: Any, **_: Any) -> list[store.ItemValue]:
        return [v for v in c.values if (v.namespace, v.source_uri) in set(items)]

    monkeypatch.setattr(field_masking, "org_classes", org_classes)
    monkeypatch.setattr(field_access, "held", held)
    monkeypatch.setattr(store, "item_values", item_values)
    return c


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from server import settings as settings_mod
    from server.main import app

    monkeypatch.setattr(settings_mod.settings, "auth_required", False)
    return TestClient(app, base_url="http://localhost")


def test_a_text_download_masks_the_classed_values_and_its_file_name(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, classes: _Classes
) -> None:
    _serve(monkeypatch, _row(title="ACME-7 digest", content="Disk 91% for ACME-7 on node-3."))

    r = client.get(URL)

    assert r.status_code == 200, r.text
    assert r.text == f"Disk 91% for {MASKED} on node-3."
    assert r.headers["X-Loom-Download-Source"] == "text"
    assert "ACME-7" not in r.headers["Content-Disposition"]


def test_the_original_of_a_document_with_a_classed_value_is_refused(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, classes: _Classes
) -> None:
    _serve(monkeypatch, _row(blob_path=SHA, blob_size=len(ORIGINAL)), {SHA: ORIGINAL})

    r = client.get(URL)

    assert r.status_code == 403, r.text
    detail = r.json()["detail"] if "detail" in r.json() else r.json()
    assert detail["code"] == "AUTH_INSUFFICIENT"
    assert detail["reason"] == "field_class_not_granted"
    assert ORIGINAL not in r.content


def test_the_original_answers_unavailable_where_a_role_could_not_be_read(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, classes: _Classes
) -> None:
    """The original of a document with a classed value answers 503
    `field_classes_unavailable` with its retry hint, and none of its bytes, where the
    classes were read while a role they rest on could not be; the text download of the
    same address is served masked."""
    classes.unverified = True
    _serve(monkeypatch, _row(blob_path=SHA, blob_size=len(ORIGINAL)), {SHA: ORIGINAL})

    r = client.get(URL)

    assert r.status_code == 503, r.text
    detail = r.json()["detail"] if "detail" in r.json() else r.json()
    assert detail["code"] == "BACKEND_UNAVAILABLE"
    assert detail["reason"] == "field_classes_unavailable"
    assert detail["retry_after_s"] == 5 and r.headers["Retry-After"] == "5"
    assert ORIGINAL not in r.content

    _serve(monkeypatch, _row(title="ACME-7 digest", content="Disk 91% for ACME-7 on node-3."))
    text = client.get(URL)
    assert text.status_code == 200, text.text
    assert text.text == f"Disk 91% for {MASKED} on node-3."


@pytest.mark.parametrize("case", ["holds the class", "no classed value"])
def test_the_original_is_served_to_a_holder_or_without_a_classed_value(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, classes: _Classes, case: str
) -> None:
    if case == "holds the class":
        classes.held = EVERY
    else:
        classes.values = []
    _serve(monkeypatch, _row(blob_path=SHA, blob_size=len(ORIGINAL)), {SHA: ORIGINAL})

    r = client.get(URL)

    assert r.status_code == 200, r.text
    assert r.content == ORIGINAL
