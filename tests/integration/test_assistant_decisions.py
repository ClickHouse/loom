"""What an assistant answer reads of content admitted item by item, through the
scripted-answer harness (`_scripted_answer_asgi`): the answer's tool calls are read under
the answer token at its own gate, so an answer reads such an item for an asker its list
admits, with no option asking for it, and shows an asker it leaves out no hit and no count
of it. Skips without LOOM_CH_HOST."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest

from tests.integration._per_item_entry import withheld_count
from tests.integration._resources import unique_org


@pytest.mark.usefixtures("ch_target_required")
async def test_answer_reads_per_item_without_option(
    mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mirrored copy whose list admits one person: that person's answer, asked on the
    chat route with no client build named and no `include_per_item`, finds the copy and
    cites it verified; another person's answer to the same script is sent no hit of it and
    no count of it."""
    from server.knowledge.domain.access_list import AccessList
    from tests.integration import _mirrored_copy
    from tests.integration import _scripted_answer_asgi as scripted
    from tests.integration._session_protection import HEADER

    org, namespace = unique_org("answer-per-item"), f"team-{uuid.uuid4().hex[:6]}"
    word = f"harbour{uuid.uuid4().hex[:10]}"

    def person(subject: str) -> str:
        return mint_test_token(
            org=org,
            namespaces=[namespace],
            roles=["viewer"],
            subject=subject,
            is_service_account=False,
            session_id=uuid.uuid4().hex,
            ttl_seconds=1800,
        )

    admitted, left_out = person("source-owner"), person("outsider")
    question = f"What do the {word} minutes say?"
    search = scripted.Turn(calls=[("loom_search", {"query": word})])
    # A caller that protects its session, as an answer that reads mirrors needs.
    protected = {HEADER: "v1"}
    async with scripted.served(monkeypatch) as client:
        copy = await _mirrored_copy.install(
            org,
            namespace,
            f"{word} minutes: the board moves the ferry timetable to spring.",
            AccessList(owner="source-owner"),
            public_uri=f"gdrive:{word}",
        )
        # An answer reads the namespace on its asker's live grant there.
        admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin"], subject="ops")
        for subject in ("source-owner", "outsider"):
            granted = await client.post(
                "/v1/grants.create",
                json={"org": org, "namespace": namespace, "subject": subject, "role": "viewer"},
                headers={"Authorization": f"Bearer {admin}"},
            )
            assert granted.status_code == 200, granted.text[:400]
        read = await scripted.run_case(
            client,
            monkeypatch,
            admitted,
            namespace,
            [search, f"The board moves the timetable [doc:{copy.public_uri}]."],
            question=question,
            namespaces=[],
            headers=protected,
        )
        # The search the server plans from the question, then the model's own.
        searches = read.results("loom_search")
        assert len(searches) == 2, searches
        assert all(copy.public_uri in json.dumps(found) for found in searches), searches
        (cited,) = read.checked["citations"]
        assert (cited["kind"], cited["verified"]) == ("doc", True), cited

        unread = await scripted.run_case(
            client,
            monkeypatch,
            left_out,
            namespace,
            [search, "No document of this namespace answers that."],
            question=question,
            namespaces=[],
            headers=protected,
        )
        searches = unread.results("loom_search")
        assert len(searches) == 2, searches
        for found in searches:
            shown = json.dumps(found)
            assert copy.public_uri not in shown and "ferry timetable" not in shown, found
            assert withheld_count(found) == 0, found
        assert unread.checked["citations"] == []
