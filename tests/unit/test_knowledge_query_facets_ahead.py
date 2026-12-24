"""knowledge.query, knowledge.synthesize and a `facets` dataset, whose shape this server
takes and does not serve: the plan is refused before any read with a reason a client
does not retry, a facets dataset that names a source's table is refused by its shape, and
a slot dataset still names its table (its receipt's plan: `test_knowledge_query.py`). A
defect these fail on: a facets dataset read as a slot dataset or answered with a field
error, and a refusal that reads first or asks to be resent."""

from __future__ import annotations

from typing import Any

import pydantic
import pytest

from server.core.errors import ValidationError
from server.knowledge.api.models_knowledge import KnowledgeSynthesizeInput
from server.knowledge.api.models_query import KnowledgeQueryInput
from server.knowledge.app import query as app
from server.knowledge.app import synthesize
from tests.unit.ch_fake import RecordingCH

BASE: dict[str, Any] = {"org": "acme", "namespace": "eng", "select": []}


async def test_a_facets_dataset_is_refused_before_any_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = RecordingCH().install(monkeypatch)
    plan = KnowledgeQueryInput.model_validate(
        {**BASE, "datasets": [{"kind": "facets", "fields": ["component"]}]}
    )
    with pytest.raises(ValidationError) as refused:
        await app.handle_knowledge_query(plan)
    assert refused.value.status_code == 422
    assert refused.value.extra == {"reason": "facets_not_served"}
    assert refused.value.headers() is None
    assert "knowledge.search facet_counts" in refused.value.message
    assert ch.calls == []


async def test_a_synthesis_over_a_facets_dataset_is_refused_before_any_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = RecordingCH().install(monkeypatch)
    ask = KnowledgeSynthesizeInput.model_validate(
        {
            "org": "acme",
            "namespace": "eng",
            "task": "Summarize the components",
            "datasets": [{"kind": "facets", "fields": ["component"]}],
        }
    )
    with pytest.raises(ValidationError) as refused:
        await synthesize.handle_knowledge_synthesize(ask)
    assert refused.value.extra == {"reason": "facets_not_served"}
    assert ch.calls == []


@pytest.mark.parametrize(
    "dataset",
    [
        {"kind": "facets", "fields": ["component"], "source_uri": "repo://orders.csv"},
        {"kind": "facets"},
        {"dataset_id": "orders"},
        {"source_uri": "repo://orders.csv", "dataset_id": "orders", "fields": ["component"]},
    ],
)
def test_a_dataset_names_the_fields_of_its_kind(dataset: dict[str, Any]) -> None:
    with pytest.raises(pydantic.ValidationError):
        KnowledgeQueryInput.model_validate({**BASE, "datasets": [dataset]})
