"""Who labels an answer: the folded person a credential stands for, else the token's own
principal as automation, from the credential alone. A sign-in, a personal token, a
delegation token, a token acting for someone, an end-user token and the auth-off single
user each label as their person. A directory that ties the token to two accounts refuses
with 403, one that cannot be read with 503, and the answer path records no asker for
either."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from server.assistant.app import feedback, runtime
from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.core.errors import AuthInsufficientError, BackendUnavailableError
from server.knowledge.app.people import PersonUnresolved
from server.operations.base import Role
from server.settings import settings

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
def signed_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """A server that requires a token, where a personal token reads as its creator."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _: True)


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


@pytest.mark.usefixtures("signed_in")
@pytest.mark.parametrize(
    ("auth", "person", "actor"),
    [
        (
            _auth(
                "sa:ada-laptop",
                is_service_account=True,
                creator="Ada@Example.com",
                reads_as_creator=True,
            ),
            "ada@example.com",
            "process:sa:ada-laptop",
        ),
        (
            _auth(
                "Ada@Example.com",
                creator="Ada@Example.com",
                reads_as_creator=True,
                ceiling_bound=True,
                act="sa:help-desk",
                delegation_id="consent-1",
            ),
            "ada@example.com",
            # Its bot writes as a process for the person it reads as.
            "process:Ada@Example.com",
        ),
        (
            _auth(
                "user:u7",
                impersonated_by="https://chat.example.com",
                read_scope="own_user",
                read_user_id="u7",
            ),
            "u7",
            "human:user:u7",
        ),
    ],
    ids=["personal-token", "delegation-token", "end-user-token"],
)
async def test_a_token_that_stands_for_a_person_labels_as_that_person(
    folds: list[str], auth: AuthInfo, person: str, actor: str
) -> None:
    with _as(auth):
        labeler = await feedback.labeler_of(auth, ORG)
    assert labeler == feedback.Labeler(key=person, kind="person", user_id=person, actor=actor)


async def test_with_auth_off_the_single_user_labels_as_a_person_with_its_own_actor(
    folds: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The actor comes from the caller `runtime.caller` stands in for, not the request's
    token, which an auth-off call has none of."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _: False)
    auth = runtime.caller(None, ORG)
    labeler = await feedback.labeler_of(auth, ORG)
    assert labeler == feedback.Labeler(
        key=auth.subject, kind="person", user_id=auth.subject, actor=f"human:{auth.subject}"
    )


async def test_a_bot_with_no_person_behind_it_labels_as_automation(folds: list[str]) -> None:
    auth = _auth("sa:triage", is_service_account=True)
    with _as(auth):
        labeler = await feedback.labeler_of(auth, ORG)
    assert labeler == feedback.Labeler(
        key="process:sa:triage", kind="automation", user_id="-", actor="process:sa:triage"
    )


@pytest.mark.parametrize(
    ("tied", "refusal", "status"),
    [(True, AuthInsufficientError, 403), (False, BackendUnavailableError, 503)],
)
async def test_an_unresolved_person_refuses_the_label_and_records_no_asker(
    monkeypatch: pytest.MonkeyPatch, tied: bool, refusal: type[Exception], status: int
) -> None:
    """Neither refusal carries a reason: `subject_refused` names a refused trusted-caller
    subject, not a directory that ties two accounts."""

    async def unresolved(org: str, subject: str) -> str:
        raise PersonUnresolved("the directory", tied=tied)

    monkeypatch.setattr(feedback, "folded_person", unresolved)
    auth = _auth("ada@example.com")
    with _as(auth):
        with pytest.raises(refusal) as raised:
            await feedback.labeler_of(auth, ORG)
        assert await feedback.asker_of(auth, ORG) is None
    assert getattr(raised.value, "status_code", None) == status
    assert "reason" not in getattr(raised.value, "extra", {})
