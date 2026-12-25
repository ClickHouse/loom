"""`ErasureClient.suppressions_remove` with `address`: the confirmation is the address, sent
as given for the server to compare, the entry id there is refused before any request, and a
server a release behind (which refuses the address with `CONFIRM_REQUIRED`) raises the
not-applied error in its own words, with no second request."""

from __future__ import annotations

from typing import Any

import pytest
from loom.erasure import CONFIRM_IS_ENTRY_ID, N1_REMOVE_WORDS, ErasureClient
from loom.errors import LoomError, NotAppliedError, ValidationError

ENTRY = "sx_41a2c9e0b7d1"
LINK = "https://wiki.example.com/p/1"


class _Transport:
    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def post(self, path: str, body: dict[str, Any]) -> Any:
        self.calls.append((path, body))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


class _Agent:
    org = "acme"

    def __init__(self, transport: _Transport) -> None:
        self.transport = transport


def _client(*answers: Any) -> tuple[ErasureClient, _Transport]:
    transport = _Transport(*answers)
    return ErasureClient(_Agent(transport)), transport  # type: ignore[arg-type]


def _refused(code: str) -> LoomError:
    error = ValidationError("refused")
    error.code = code
    return error


def _sent(confirm: str) -> tuple[str, dict[str, Any]]:
    body = {"org": "acme", "namespace": "eng", "entry_id": ENTRY, "confirm": confirm}
    return "/v1/erasure.suppressions_remove", {**body, "address": LINK}


async def test_the_address_is_sent_as_the_confirmation() -> None:
    client, transport = _client({"removed": True, "returns": "", "address": "wiki:page:1"})
    out = await client.suppressions_remove(
        namespace="eng", entry_id=ENTRY, confirm=LINK, address=LINK
    )
    assert out["address"] == "wiki:page:1"
    assert transport.calls == [_sent(LINK)]


async def test_a_typed_confirmation_is_sent_as_typed_for_the_server_to_compare() -> None:
    client, transport = _client(_refused("VALIDATION_FAILED"))
    typo = LINK.replace("/p/1", "/p/2")
    with pytest.raises(ValidationError):
        await client.suppressions_remove(
            namespace="eng", entry_id=ENTRY, confirm=typo, address=LINK
        )
    assert transport.calls == [_sent(typo)]


# The entry id given as the address too: a server a release behind would remove the entry.
@pytest.mark.parametrize("address", [LINK, ENTRY])
async def test_the_entry_id_as_the_confirmation_is_refused_before_any_request(
    address: str,
) -> None:
    client, transport = _client()
    with pytest.raises(ValueError) as refused:
        await client.suppressions_remove(
            namespace="eng", entry_id=ENTRY, confirm=ENTRY, address=address
        )
    assert str(refused.value) == CONFIRM_IS_ENTRY_ID
    assert transport.calls == []


async def test_a_server_a_release_behind_raises_not_applied_with_no_retry() -> None:
    older = _refused("CONFIRM_REQUIRED")
    older.request_id, older.status = "req-7f3a", 422
    older.detail = {"code": "CONFIRM_REQUIRED", "message": "Type the entry id in confirm."}
    client, transport = _client(older)
    with pytest.raises(NotAppliedError) as refused:
        await client.suppressions_remove(
            namespace="eng", entry_id=ENTRY, confirm=LINK, address=LINK
        )
    assert (str(refused.value), refused.value.fields) == (N1_REMOVE_WORDS, ("address",))
    assert refused.value.stored is False
    # The request id still finds the refusal; the older server's words are not carried.
    assert (refused.value.request_id, refused.value.status) == ("req-7f3a", 422)
    assert refused.value.detail == {}
    assert len(transport.calls) == 1


async def test_without_an_address_the_whole_entry_and_its_refusals_are_as_before() -> None:
    client, transport = _client({"removed": True, "returns": ""}, _refused("CONFIRM_REQUIRED"))
    await client.suppressions_remove(namespace="eng", entry_id=ENTRY, confirm=ENTRY)
    assert "address" not in transport.calls[0][1]
    with pytest.raises(ValidationError):
        await client.suppressions_remove(namespace="eng", entry_id=ENTRY, confirm="")
    # A call that forgets the confirmation fails before any request.
    with pytest.raises(TypeError):
        await client.suppressions_remove(namespace="eng", entry_id=ENTRY)  # type: ignore[call-arg]
    assert len(transport.calls) == 2
