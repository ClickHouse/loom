"""Which controls a source takes, by where its copies live: retention on a source this
build serves and on one assigned to a worker subject whose copies live in the namespace,
exclusions and document rules on a served source and on a mirrored one the sync worker
writes. A mirrored assigned source takes neither."""

from __future__ import annotations

from dataclasses import replace

import pytest

from server.knowledge.domain import sources as domain
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from tests.unit.test_assigned_source import _row as _assigned

SERVED = KnowledgeSource(
    org="acme",
    namespace="eng",
    name="drive",
    kind="gdrive",
    source_id="11111111-2222-4333-8444-555555555555",
)


@pytest.mark.parametrize(
    ("src", "retention", "rules"),
    [
        pytest.param(SERVED, True, True, id="served"),
        pytest.param(replace(SERVED, access=MIRRORED_ACCESS), False, True, id="mirror-synced"),
        pytest.param(_assigned(), True, False, id="assigned"),
        pytest.param(replace(_assigned(), access=MIRRORED_ACCESS), False, False, id="mirrored"),
    ],
)
def test_retention_and_rules_each_follow_where_the_copies_live(
    src: KnowledgeSource, retention: bool, rules: bool
) -> None:
    """Fails when retention reaches a source whose copies live in a mirror, whose pass
    would read the namespace, or misses an assigned source whose copies live in the
    namespace; or when the rules predicate moves with it."""
    assert domain.retention_governed(src) is retention
    assert domain.governed(src) is rules
