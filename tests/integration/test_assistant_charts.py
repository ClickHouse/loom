"""The assistant's `charts` option against a live server: `assistant.ask` reads it and the
chat route reads `loom.charts`, so neither names it in `ignored_args`, and an answer that
declared no chart carries empty `charts` and `charts_dropped` on both surfaces.

The answer runs only where `LOOM_TEST_ASSISTANT_OFFLINE=1` states that the server's
assistant answers with its offline provider (`LOOM_ASSISTANT_PROVIDER=fake`), as
`test_assistant_history.py` runs; that provider declares no chart.
"""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest

from tests.integration._resources import past_rate_limit
from tests.integration.test_assistant_options import _Asker, _offline_only

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("charts", [False, True])
async def test_an_answer_reads_the_charts_option_on_both_surfaces(
    control_plane_url: str, mint_test_token: Callable[..., str], charts: bool
) -> None:
    _offline_only()
    question = "What changed this week?"
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=180.0) as client:
        asker = _Asker(client, mint_test_token)
        await asker.granted()
        body = {"org": asker.org, "namespace": asker.ns, "question": question, "charts": charts}
        op = await past_rate_limit(
            lambda: client.post(
                "/v1/assistant.ask",
                json=body,
                headers={"Authorization": f"Bearer {asker.viewer}"},
            )
        )
        chat = await asker.chat(
            [{"role": "user", "content": question}],
            streamed=False,
            request_id=f"charts-{charts}".lower(),
            loom={"charts": charts},
        )
    for answered in (op, chat):
        assert answered.status_code == 200, answered.text
        got = answered.json()
        assert (got["charts"], got["charts_dropped"]) == ([], [])
        assert not {"charts", "loom.charts"} & set(got.get("ignored_args") or [])
