"""Writer principal + source class are decided by the server."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from server.auth.context import set_current_auth
from server.core.errors import ValidationError
from server.memory.app.provenance import writer_actor
from server.memory.domain import provenance as prov


def test_writer_actor_kind_comes_from_the_token() -> None:
    set_current_auth(SimpleNamespace(org="o", subject="alice", is_service_account=False))
    assert writer_actor() == "human:alice"
    set_current_auth(SimpleNamespace(org="o", subject="ci-bot", is_service_account=True))
    assert writer_actor() == "process:ci-bot"
    set_current_auth(None)
    assert writer_actor() == ""
    assert writer_actor(fallback="process:consolidation") == "process:consolidation"


def test_trace_conventions_imply_a_class() -> None:
    assert prov.class_from_trace("pipeline:set_from_messages|prompt=x") == "extracted"
    assert prov.class_from_trace("conversation:abc") == "extracted"
    assert prov.class_from_trace("observe.record") == "observed"
    assert prov.class_from_trace("consolidate.dense") == "derived"
    assert prov.class_from_trace("okf:root/path.md") == "imported"
    assert prov.class_from_trace("clickgap://finding/detected") == ""
    assert prov.class_from_trace("") == ""


def test_server_default_applies_when_trace_says_nothing() -> None:
    assert prov.source_class_for(default="asserted", source_trace="app://x") == "asserted"
    assert (
        prov.source_class_for(default="asserted", source_trace="pipeline:set_from_messages")
        == "extracted"
    )


def test_caller_may_only_downgrade() -> None:
    assert prov.source_class_for(default="asserted", requested="external") == "external"
    assert prov.source_class_for(default="asserted", requested="imported") == "imported"
    # A declared downgrade beats the trace convention too.
    assert (
        prov.source_class_for(
            default="asserted", requested="external", source_trace="pipeline:set_from_messages"
        )
        == "external"
    )
    with pytest.raises(ValidationError):
        prov.source_class_for(default="extracted", requested="asserted")
    # `derived` is a downgrade too (an OKF bundle re-importing
    # loom's own inferences keeps them marked as inferences).
    assert prov.source_class_for(default="asserted", requested="derived") == "derived"
    with pytest.raises(ValidationError):
        prov.source_class_for(default="asserted", requested="observed")
    with pytest.raises(ValidationError):
        prov.source_class_for(default="asserted", requested="verified")


def test_every_class_is_known_and_downgrades_are_a_subset() -> None:
    assert prov.CALLER_DECLARABLE < prov.SOURCE_CLASSES
    assert {
        "asserted",
        "extracted",
        "observed",
        "derived",
        "imported",
        "external",
    } == prov.SOURCE_CLASSES


_CANDIDATE = "0b7e4a52-6a39-4d0c-9c1e-3f1f5a8d2e11"


@pytest.mark.parametrize(
    ("trace", "kind", "refs"),
    [
        ("", "manual", ()),
        ("conversation:t-1", "conversation", ("t-1",)),
        (f"learning:{_CANDIDATE}", "learning", (_CANDIDATE,)),
        ("run:r-9", "run", ("r-9",)),
        # Both sessions, in the trace's order.
        ("contrast:s-bad<s-good", "contrast", ("s-bad", "s-good")),
        # The address ends at the first `#`.
        ("curated_doc://team/runbook.md#Deploys#Rollback", "document", ("team/runbook.md",)),
        ("extract:batch-4", "extracted", ()),
        ("pipeline:set_from_messages|prompt=v2", "extracted", ()),
        ("observe.record", "observed", ()),
        ("observe.extract:hint", "observed", ()),
        ("consolidate.dense", "consolidated", ()),
        ("memory.consolidate", "consolidated", ()),
        ("profile.fold:preferences", "consolidated", ()),
        ("myapp://finding/detected", "app", ()),
        ("  conversation:t-1  ", "conversation", ("t-1",)),
    ],
)
def test_each_trace_convention_maps_to_its_kind_and_refs(
    trace: str, kind: str, refs: tuple[str, ...]
) -> None:
    """Fails when a trace convention reads another kind, loses a reference, or serves
    the references in another order than the trace names them."""
    assert prov.classify_trace(trace) == prov.TraceSource(kind, refs)


@pytest.mark.parametrize("trace", ["decision", "okf:root/path.md", "copy_rule:r1@3", "amend:x"])
def test_an_unknown_trace_is_other_with_state_none(trace: str) -> None:
    """Fails when a trace of no convention is given a kind Loom could look up, or a
    state that says it could not be read."""
    source = prov.classify_trace(trace)
    assert source == prov.TraceSource("other", ())
    assert prov.settled_state(source) == "none"


def test_no_trace_is_not_recorded() -> None:
    """Fails when a row with no trace reads as one whose source cannot be read."""
    for trace in ("", "   "):
        source = prov.classify_trace(trace)
        assert source.kind == "manual"
        assert prov.settled_state(source) == "not_recorded"
    # A trace with a reference is settled by a read, not by its text.
    assert prov.settled_state(prov.classify_trace("run:r-9")) is None


@pytest.mark.parametrize(
    ("trace", "kind"),
    [
        ("conversation:", "conversation"),
        ("conversation:   ", "conversation"),
        ("learning:", "learning"),
        # A candidate id is a UUID.
        ("learning:not-a-uuid", "learning"),
        ("run:", "run"),
        ("contrast:s-bad", "contrast"),
        ("contrast:s-bad<", "contrast"),
        ("contrast:<s-good", "contrast"),
        # The session `-` is the row of no session.
        ("contrast:-<s-good", "contrast"),
        # The address a curated import stores when its caller named none.
        (f"curated_doc://{prov.CURATED_DOC_UNNAMED}#Deploys", "document"),
        ("curated_doc://#Deploys", "document"),
        ("conversation:" + "t" * 513, "conversation"),
        ("contrast:s-bad<" + "s" * 513, "contrast"),
    ],
)
def test_a_trace_that_names_nothing_has_no_reference(trace: str, kind: str) -> None:
    """Fails when an empty id, a contrast with one session, the placeholder address or
    a reference over 512 characters is served as a reference, or reads `unavailable`
    in place of `none`."""
    source = prov.classify_trace(trace)
    assert source == prov.TraceSource(kind, ())
    assert prov.settled_state(source) == "none"
    assert prov.classify_trace("conversation:" + "t" * 512).refs == ("t" * 512,)
