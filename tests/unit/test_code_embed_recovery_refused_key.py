"""A provider's refusal of the credentials leaves the refused org's stubs as they are,
with no attempt spent, while the other orgs' groups of the pass embed: charging each
stub an attempt would mark them all failed by the attempt cap, and recovery never fills
a failed row once the key is fixed."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.code.workers import embed_recovery as w
from server.llm import customer
from server.settings import settings
from tests.unit.test_code_embed_credentials import _status
from tests.unit.test_code_embed_recovery_reuse import _Repo


class _RefusesOrg:
    """Embeds every org's texts but `refused`'s, whose calls get `code`."""

    def __init__(self, refused: str, code: int) -> None:
        self.refused, self.code = refused, code
        self.calls: dict[str, int] = {}

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        org = customer.current()
        self.calls[org] = self.calls.get(org, 0) + 1
        if org == self.refused:
            raise _status(self.code)
        return [[0.5, 0.5] for _ in texts]


def _stub(org: str, i: int) -> dict[str, Any]:
    return {"org": org, "namespace": "code-ns", "context_text": f"def f{i}()", "embed_attempts": 0}


def _pass(embedder: Any) -> tuple[_Repo, w.CodeEmbedRecoveryResult]:
    repo, result = _Repo(), w.CodeEmbedRecoveryResult()
    rows = [_stub("acme", i) for i in range(4)] + [_stub("other", i) for i in range(2)]
    asyncio.run(
        w._embed_rows(
            repo,
            "code_chunks",
            rows,
            embedder,
            text_of=lambda r: str(r["context_text"]),
            max_attempts=5,
            result=result,
            refused=[],
        )
    )
    return repo, result


@pytest.mark.parametrize("code", [401, 403])
def test_a_refused_org_keeps_its_stubs_and_the_others_embed(monkeypatch, code) -> None:
    monkeypatch.setattr(settings, "code_embed_recovery_batch", 2)  # two groups for acme
    emb = _RefusesOrg("acme", code)
    repo, result = _pass(emb)
    assert {r["org"] for r in repo.written} == {"other"}  # no acme row, no attempt spent
    assert all(r.get("embedding") == [0.5, 0.5] for r in repo.written)
    assert emb.calls["acme"] == 1  # its second group is not sent this pass
    assert result.credentials_refused == 4 and result.failed == 0 and result.poisoned == 0


def test_the_refusal_names_no_key_text() -> None:
    with pytest.raises(w.CredentialsRefused) as got:
        asyncio.run(w._vectors_for(_RefusesOrg("", 401), ["def f(): pass"]))
    assert str(got.value) == "HTTP 401 invalid_api_key"


def test_another_provider_error_is_still_each_texts_failure() -> None:
    emb = _RefusesOrg("", 500)
    vectors, failures = asyncio.run(w._vectors_for(emb, ["def f(): pass", "class A: ..."]))
    assert vectors == {} and set(failures) == {0, 1}
    assert emb.calls[""] == 3  # the batch, then each text
