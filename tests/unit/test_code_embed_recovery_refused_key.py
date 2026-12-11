"""A provider's refusal of the deployment's credentials stops the recovery pass instead
of charging each stub an attempt: at the attempt cap every stub would be marked failed,
and recovery would never fill them once the key is fixed."""

from __future__ import annotations

import httpx
import pytest

from server.code.workers import embed_recovery as w


def _status(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://provider.test/v1/embeddings")
    return httpx.HTTPStatusError(
        str(code), request=request, response=httpx.Response(code, request=request)
    )


class _Refusing:
    def __init__(self, code: int) -> None:
        self.code = code
        self.calls = 0

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        raise _status(self.code)


@pytest.mark.asyncio
async def test_a_refused_key_propagates_with_no_row_failure() -> None:
    emb = _Refusing(401)
    with pytest.raises(httpx.HTTPStatusError):
        await w._vectors_for(emb, ["def f(): pass", "class A: ..."])
    assert emb.calls == 1  # the batch, no text after it


@pytest.mark.asyncio
async def test_another_provider_error_is_still_each_texts_failure() -> None:
    emb = _Refusing(500)
    vectors, failures = await w._vectors_for(emb, ["def f(): pass", "class A: ..."])
    assert vectors == {} and set(failures) == {0, 1}
    assert emb.calls == 3
