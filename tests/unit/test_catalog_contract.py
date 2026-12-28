"""`knowledge.catalog`'s wire contract, pinned with the other stable ops in
`snapshots/stable_op_contracts.json` (`test_stable_op_contracts.py`): it holds every card
part a caller may ask for and every state a card takes."""

from __future__ import annotations

from typing import get_args

from server.core.read_envelope import SourceState
from server.knowledge.api.models_catalog import CATALOG_FIELDS
from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.stable_contracts import op_contract


def test_the_contract_holds_every_card_part_and_card_state() -> None:
    contract = op_contract(OPERATIONS_BY_NAME["knowledge.catalog"])
    assert (contract["maturity"], contract["contract"]) == ("stable", 1)
    entered, answered = contract["input"], contract["output"]
    assert sorted(entered["fields[]"]["enum"]) == sorted(CATALOG_FIELDS)
    assert len(CATALOG_FIELDS) == 14
    states = sorted((*get_args(SourceState), "failed"))
    assert sorted(answered["sources[].state"]["enum"]) == states
    assert sorted(answered["repository_sets[].state"]["enum"]) == states
    for path in ("cursor", "reply_chars", "namespace", "org"):
        assert path in entered, path
    for path in (
        "next.arguments",
        "pushed_sets[].tag",
        "repository_sets[].type",
        "summary[]",
        "sources[].pending_notice[].age_s",
        "sources[].continued",
        "set_changed",
        "cut.next.op",
    ):
        assert path in answered, path
    assert entered["namespace"]["required"] is True
    assert (entered["cursor"]["type"], entered["cursor"]["required"]) == (["null", "string"], False)
