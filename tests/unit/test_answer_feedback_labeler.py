"""Who labels an answer: the folded person a credential stands for, else the token's own
principal as automation, from the credential alone. A directory that ties the token to
two accounts refuses with 403, one that cannot be read with 503, and the answer path
records no asker for either."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from server.assistant.app import feedback
from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.core.errors import AuthInsufficientError, BackendUnavailableError
from server.knowledge.app.people import PersonUnresolved
from server.operations.base import Role

ORG = "acme"


def _auth(subject: str, **kw: Any) -> AuthInfo:
    base: dict[str, Any] = {
        "subject": subject,
        "org": ORG,
        "namespaces": ("support",),
        "roles": (Role.VIEWER,),
        "is_service_account": False,
        "token_id": "t-1",
        "issued_at": int(time.time()),
    }
    return AuthInfo(**{**base, **kw})


@contextmanager
def _as(auth: AuthInfo) -> Iterator[None]:
    token = current_auth_var.set(auth)
    try:
        yield
    finally:
        current_auth_var.reset(token)


@pytest.fixture
def folds(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Fold every spelling to lower case, recording each one asked."""
    asked: list[str] = []

    async def folded(org: str, subject: str) -> str:
        asked.append(subject)
        return "" if subject.startswith("sa:") else subject.lower()

    monkeypatch.setattr(feedback, "folded_person", folded)
    return asked


async def test_a_persons_token_labels_as_the_folded_person(folds: list[str]) -> None:
    auth = _auth("Ada@Example.com")
    with _as(auth):
        labeler = await feedback.labeler_of(auth, ORG)
    assert labeler == feedback.Labeler(
        key="ada@example.com",
        kind="person",
        user_id="ada@example.com",
        actor="human:Ada@Example.com",
    )
    assert folds == ["Ada@Example.com"]


async def test_a_token_acting_for_a_person_labels_as_that_person(folds: list[str]) -> None:
    auth = _auth("bo@example.com", impersonated_by="ops@example.com", is_service_account=True)
    with _as(auth):
        labeler = await feedback.labeler_of(auth, ORG)
    assert (labeler.key, labeler.kind, labeler.user_id) == (
        "bo@example.com",
        "person",
        "bo@example.com",
    )


async def test_a_bot_with_no_person_behind_it_labels_as_automation(folds: list[str]) -> None:
    auth = _auth("sa:triage", is_service_account=True)
    with _as(auth):
        labeler = await feedback.labeler_of(auth, ORG)
    assert labeler == feedback.Labeler(
        key="process:sa:triage", kind="automation", user_id="-", actor="process:sa:triage"
    )


@pytest.mark.parametrize(
    ("tied", "refusal", "status", "reason"),
    [
        (True, AuthInsufficientError, 403, "subject_refused"),
        (False, BackendUnavailableError, 503, None),
    ],
)
async def test_an_unresolved_person_refuses_the_label_and_records_no_asker(
    monkeypatch: pytest.MonkeyPatch,
    tied: bool,
    refusal: type[Exception],
    status: int,
    reason: str | None,
) -> None:
    async def unresolved(org: str, subject: str) -> str:
        raise PersonUnresolved("the directory", tied=tied)

    monkeypatch.setattr(feedback, "folded_person", unresolved)
    auth = _auth("ada@example.com")
    with _as(auth):
        with pytest.raises(refusal) as raised:
            await feedback.labeler_of(auth, ORG)
        assert await feedback.asker_of(auth, ORG) is None
    assert getattr(raised.value, "status_code", None) == status
    assert getattr(raised.value, "extra", {}).get("reason") == reason
