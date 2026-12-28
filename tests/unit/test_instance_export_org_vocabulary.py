"""`loom instance export` counts the org layer's vocabulary terms (namespace `_org`) among
the org's own settings left behind (namespace ''), never as a namespace named `_org`, which
the target has no way to hold: whole orgs, and with `--namespace`, where an org's own
settings reach each exported namespace. Runs the count on clickhouse-local, and skips
without the `clickhouse` binary."""

from __future__ import annotations

from typing import Any

import pytest

from server.cli import instance_export as exp
from server.identity.domain.ontology_layers import ORG_LAYER
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")


def _term(namespace: str, name: str, status: str = "accepted") -> str:
    return (
        "INSERT INTO loom.namespace_ontology (org, namespace, kind, name, status) "
        f"VALUES ('acme', '{namespace}', 'entity_type', '{name}', '{status}')"
    )


@pytest.fixture
def local(monkeypatch: pytest.MonkeyPatch) -> LocalCH:
    """The vocabulary's rows of acme alone among what the export leaves behind: the org
    layer's two terms, and one term of billing's and one of payments'."""

    async def no_skills(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return []

    kept = tuple(leg for leg in exp._LEFT_BEHIND if leg[0] == "namespace_ontology")
    monkeypatch.setattr(exp, "_LEFT_BEHIND", kept)
    monkeypatch.setattr(exp, "_skills", no_skills)
    return LocalCH(
        ddl("namespace_ontology"),
        ddl("code_repos"),
        ddl("knowledge_sources"),
        _term(ORG_LAYER, "invoice"),
        _term(ORG_LAYER, "vendor", "tombstoned"),
        _term("billing", "ledger"),
        _term("payments", "refund"),
    )


def _counted(left: dict[str, Any]) -> list[tuple[str, str, int]]:
    return [(r["org"], r["namespace"], int(r["n"])) for r in left["rows"]]


async def test_the_org_layers_terms_are_left_behind_as_the_orgs_own_settings(
    local: LocalCH,
) -> None:
    whole = await exp._left_behind(local, ["acme"], None)
    assert _counted(whole) == [("acme", "", 2), ("acme", "billing", 1), ("acme", "payments", 1)]
    # An export of billing names the org's settings, which reach it, and none of payments'.
    one = await exp._left_behind(local, ["acme"], {"acme": ["billing"]})
    assert _counted(one) == [("acme", "", 2), ("acme", "billing", 1)]
