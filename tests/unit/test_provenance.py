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


@pytest.mark.asyncio
@pytest.mark.parametrize("descendant", [False, True])
async def test_capture_origin_is_signed_and_first_write_ignores_body_value(
    monkeypatch: pytest.MonkeyPatch, descendant: bool
) -> None:
    from datetime import UTC, datetime

    from server.auth.jwt import TokenError, mint_token, verify_token
    from server.memory.app import provenance
    from server.memory.store.rows import build_first_version_row

    expected_origin = "" if descendant else "claude-code"
    token = mint_token(
        "sa:claude",
        "o",
        ["n"],
        ["writer"],
        capture_origin=expected_origin or None,
        requires_capture_support=descendant,
        parents=["capture-parent"] if descendant else None,
        secret="s3" * 16,
    )
    auth = verify_token(token, secret="s3" * 16)
    assert auth.capture_origin == expected_origin
    with pytest.raises(TokenError):
        mint_token("sa:claude", "o", ["n"], ["writer"], capture_origin="fake", secret="s3" * 16)
    with pytest.raises(TokenError, match="service-account"):
        mint_token(
            "alice",
            "o",
            ["n"],
            ["writer"],
            is_service_account=False,
            capture_origin="claude-code",
            secret="s3" * 16,
        )

    set_current_auth(auth)

    async def fleet_support() -> None:
        assert not descendant

    monkeypatch.setattr(provenance, "require_capture_resolver_support", fleet_support)
    origin = await provenance.capture_origin_for_write()
    assert origin == expected_origin
    at = datetime(2026, 1, 1, tzinfo=UTC)
    row = build_first_version_row(
        {
            "org": "o",
            "namespace": "n",
            "agent": "agent",
            "user_id": "-",
            "session_id": "-",
            "memory_key": "fact",
            "memory_type": "semantic",
            "value": "{}",
            "version": 1,
            "content_sha256": "a" * 64,
            "actor": "process:claude",
            "source_class": "observed",
            "capture_origin": "codex",
        },
        now=at,
        capture_origin=origin,
    )
    assert row["capture_origin"] == expected_origin
    set_current_auth(None)


def test_capture_credential_marker_is_rejected_as_a_role_by_the_preceding_verifier() -> None:
    import jwt

    from server.auth.authz import Role
    from server.auth.jwt import mint_token, verify_token

    secret = "s3" * 16
    token = mint_token("sa:codex", "o", ["n"], ["writer"], capture_origin="codex", secret=secret)
    claims = jwt.decode(token, options={"verify_signature": False})

    # The preceding build indexes every claim against Role by name and refuses
    # the whole token when an entry is unknown.
    with pytest.raises(KeyError):
        [Role[name.upper()] for name in claims["roles"]]
    auth = verify_token(token, secret=secret)
    assert auth.roles == (Role.WRITER,)
    assert auth.capture_origin == "codex"


def test_mint_token_refuses_a_descendant_with_capture_origin() -> None:
    from server.auth.jwt import TokenError, mint_token

    with pytest.raises(TokenError, match="descendants cannot claim capture origin"):
        mint_token(
            "sa:codex",
            "o",
            ["n"],
            ["writer"],
            parents=["capture-parent"],
            capture_origin="codex",
            requires_capture_support=True,
            secret="s3" * 16,
        )


@pytest.mark.parametrize(
    "change", ["no-marker", "two-markers", "no-origin", "user-token", "both", "no-parents"]
)
def test_capture_credential_refuses_inconsistent_signed_claims(change: str) -> None:
    import jwt

    from server.auth.jwt import TokenError, mint_token, verify_token

    secret = "s3" * 16
    token = mint_token("sa:codex", "o", ["n"], ["writer"], capture_origin="codex", secret=secret)
    claims = jwt.decode(token, options={"verify_signature": False})
    if change == "no-marker":
        claims["roles"] = ["writer"]
    elif change == "two-markers":
        claims["roles"].append(claims["roles"][-1])
    elif change == "no-origin":
        del claims["capture_origin"]
    elif change == "user-token":
        claims["sa"] = False
    elif change == "both":
        claims["parents"] = ["capture-parent"]
        claims["requires_capture_support"] = True
    else:
        del claims["capture_origin"]
        claims["requires_capture_support"] = True

    inconsistent = jwt.encode(claims, secret, algorithm="HS256")
    with pytest.raises(TokenError, match="invalid capture credential"):
        verify_token(inconsistent, secret=secret)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("instance_ids", "blocked"),
    [(["legacy"], True), (["ccp1-current"], False), (["ccp1-current", "legacy"], True)],
)
async def test_capture_origin_waits_until_every_live_replica_reports_support(
    monkeypatch: pytest.MonkeyPatch, instance_ids: list[str], blocked: bool
) -> None:
    from server.core import instances
    from server.core.errors import BackendUnavailableError
    from server.memory.app.provenance import capture_origin_for_write
    from server.settings import settings

    set_current_auth(SimpleNamespace(subject="test", org="o", capture_origin="claude-code"))
    monkeypatch.setattr(settings, "deployment", "rolling-test")

    async def live_rows(_ch):
        return [{"instance_id": instance_id, "schema_version": 128} for instance_id in instance_ids]

    monkeypatch.setattr(instances, "read_live", live_rows)
    try:
        if blocked:
            with pytest.raises(BackendUnavailableError) as exc:
                await capture_origin_for_write()
            assert exc.value.status_code == 503
            assert exc.value.extra["retry_after_s"] == 5
        else:
            assert await capture_origin_for_write() == "claude-code"
    finally:
        set_current_auth(None)


def test_instance_id_advertises_capture_provenance_capability() -> None:
    from server.core.instances import CAPTURED_CONFLICT_PROVENANCE_MARKER, instance_id

    assert instance_id().startswith(CAPTURED_CONFLICT_PROVENANCE_MARKER)


def test_memory_version_builder_carries_capture_origin() -> None:
    from datetime import datetime

    from server.memory.store.rows import MemoryRow, build_memory_version_row

    row = MemoryRow(
        memory_id="id",
        org="o",
        namespace="n",
        agent="agent",
        user_id="-",
        session_id="-",
        memory_key="fact",
        memory_type="semantic",
        value="value",
        confidence=1.0,
        version=1,
        pinned=False,
        created_at=datetime(2026, 1, 1),
        expires_at=None,
        capture_origin="codex",
    )
    assert build_memory_version_row(row, version=2)["capture_origin"] == "codex"


def test_content_changes_take_the_verified_writer_origin_and_copies_keep_the_old_one() -> None:
    from datetime import datetime

    from server.auth.jwt import mint_token, verify_token
    from server.memory.app.provenance import revision_capture_origin
    from server.memory.store.rows import MemoryRow, build_revision_row

    token = mint_token(
        "sa:claude", "o", ["n"], ["writer"], capture_origin="claude-code", secret="s3" * 16
    )
    set_current_auth(verify_token(token, secret="s3" * 16))
    try:
        row = MemoryRow(
            memory_id="m1",
            org="o",
            namespace="n",
            agent="agent",
            user_id="-",
            session_id="-",
            memory_key="fact",
            memory_type="semantic",
            value="old",
            confidence=1.0,
            version=1,
            pinned=False,
            created_at=datetime(2026, 1, 1),
            expires_at=None,
            content_sha256="a" * 64,
            capture_origin="codex",
        )
        assert revision_capture_origin("a" * 64, "a" * 64) is None
        origin = revision_capture_origin("a" * 64, "b" * 64)
        assert origin == "claude-code"
        same = {"value": '"old"', "content_sha256": row.content_sha256}
        assert build_revision_row(row, same)["capture_origin"] == "codex"
        replacement = {
            "value": '"replacement"',
            "content_sha256": "b" * 64,
            "capture_origin": "codex",
        }
        assert (
            build_revision_row(row, replacement, capture_origin=origin)["capture_origin"]
            == "claude-code"
        )
    finally:
        set_current_auth(None)


@pytest.mark.parametrize(
    ("winner_origin", "retired_origin", "winner_user", "threshold", "expected"),
    [
        ("claude-code", "codex", "u1", 0.70, True),
        ("", "codex", "u1", 0.70, False),
        ("claude-code", "", "u1", 0.70, False),
        ("claude-code", "codex", "u1", 0.90, False),
        ("claude-code", "codex", "u2", 0.70, False),
    ],
)
def test_captured_settlement_requires_owner_policy_trusted_same_subject_update(
    winner_origin: str,
    retired_origin: str,
    winner_user: str,
    threshold: float,
    expected: bool,
) -> None:
    from server.memory.domain.conflict_resolution import captured_update_eligible

    assert (
        captured_update_eligible(
            policy="resolver_update",
            verdict="update",
            confidence=0.80,
            threshold=threshold,
            same_entity=True,
            same_attribute=True,
            winner_origin=winner_origin,
            retired_origin=retired_origin,
            winner_agent="agent",
            retired_agent="agent",
            winner_user_id=winner_user,
            retired_user_id="u1",
            cross_session=False,
        )
        is expected
    )
    assert not captured_update_eligible(
        policy="resolver_update",
        verdict="contradiction",
        confidence=0.99,
        threshold=0.50,
        same_entity=True,
        same_attribute=True,
        winner_origin="claude-code",
        retired_origin="codex",
        winner_agent="agent",
        retired_agent="agent",
        winner_user_id="u1",
        retired_user_id="u1",
        cross_session=False,
    )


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
