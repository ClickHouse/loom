"""Who may read one memory, and the writes that name them."""

from __future__ import annotations

import pytest

import server.memory.app.memory_readers  # noqa: F401 — installs the principal resolver
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.memory.api.ops_bulk import memory_bulk_set
from server.memory.api.ops_crud import memory_pin, memory_set
from server.memory.domain.memory_readers import (
    MAX_READERS,
    blocks,
    caller_is_shared,
    caller_principals,
    can_change,
    grant_list,
    kept_caller,
    normalize_readers,
    plan_reader_edit,
    reach_sql,
    revoke_list,
)
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import arg_check


def test_normalize_readers_drops_blanks_and_repeats() -> None:
    assert normalize_readers([" alice ", "bob", "alice", ""]) == ["alice", "bob"]


def test_normalize_readers_refuses_a_sentinel_and_a_long_id() -> None:
    with pytest.raises(ValueError):
        normalize_readers(["-"])
    with pytest.raises(ValueError):
        normalize_readers(["*"])
    with pytest.raises(ValueError):
        normalize_readers(["x" * 129])
    with pytest.raises(ValueError):
        normalize_readers("alice")


def test_blocks_only_a_list_that_omits_the_caller() -> None:
    assert blocks([], frozenset({"bob"})) is False
    assert blocks(["alice", "dr_rao"], frozenset({"dr_rao"})) is False
    assert blocks(["alice"], frozenset({"bob"})) is True
    assert blocks(["alice"], frozenset()) is True
    assert blocks([], frozenset({"linda"}), ["linda"]) is True
    assert blocks([], frozenset({"dr_kim"}), ["linda"]) is False
    # A reader list still admits a named principal the deny list also names.
    assert blocks(["elena", "linda"], frozenset({"linda"}), ["linda"]) is False
    assert blocks(["elena"], frozenset({"bob"}), ["bob"]) is True


def test_grant_seeds_the_row_user_and_revoke_clears() -> None:
    granted = grant_list([], "dr_rao", "alice")
    assert granted == ["alice", "dr_rao"]
    assert grant_list(granted, "dr_rao", "alice") == granted
    assert revoke_list(granted, "dr_rao") == ["alice"]
    assert revoke_list(["alice"], "bob") is None
    assert revoke_list(["alice"], "alice") == []


def test_grant_on_a_shared_row_keeps_the_caller() -> None:
    assert kept_caller(["sa:bot", "zoe", "agent:clinic", "clinic"]) == "zoe"
    assert kept_caller(["sa:bot"]) == "sa:bot"
    assert kept_caller(["user:zoe", "zoe", "agent:clinic", "clinic"]) == "zoe"
    assert kept_caller(["agent:clinic", "clinic"]) == "agent:clinic"
    assert kept_caller(["alice"]) == "alice"
    assert grant_list([], "dr_rao", "-", keep="alice") == ["alice", "dr_rao"]


def test_grant_refuses_a_list_past_the_cap() -> None:
    full = [f"r{i}" for i in range(MAX_READERS)]
    with pytest.raises(ValueError, match="at most"):
        grant_list(full, "extra", full[0])
    assert grant_list(full, full[0], full[0]) == full


def test_can_change_an_open_row_only_as_its_user() -> None:
    assert can_change([], frozenset({"alice"}), "alice") is True
    assert can_change([], frozenset({"bob"}), "alice") is False
    assert can_change([], frozenset({"alice"}), "-") is True
    assert can_change(["alice", "dr_rao"], frozenset({"dr_rao"}), "alice") is True
    assert can_change(["alice"], frozenset({"bob"}), "alice") is False


def test_the_writer_can_change_a_list_that_omits_them() -> None:
    assert can_change(["dr_rao"], frozenset({"alice"}), "alice") is True
    assert can_change(["dr_rao"], frozenset(), "-", shared_caller=True) is True
    assert can_change(["dr_rao"], frozenset(), "-", shared_caller=False) is False
    assert can_change(["dr_rao"], frozenset(), "alice", shared_caller=True) is False
    assert can_change(["dr_rao"], frozenset({"bob"}), "alice") is False


def test_reach_sql_keeps_an_open_row_and_a_shared_one() -> None:
    params: dict[str, object] = {}
    sql = reach_sql("user_id = {uid:String}", params, ["dr_rao"])
    assert "empty(readers)" in sql and "hasAny(readers" in sql
    assert "NOT hasAny(denied" in sql
    assert params["reader_ids"] == ["dr_rao"]
    opened = reach_sql(None, params, ["alice"])
    assert opened.startswith("((empty(readers) AND NOT hasAny(denied")
    prefixed = reach_sql(None, {}, ["alice"], column="e.readers")
    assert "empty(e.readers)" in prefixed and "NOT hasAny(e.denied" in prefixed


def test_a_tag_grant_skips_an_open_row_and_a_key_grant_narrows_it() -> None:
    skipped = plan_reader_edit(
        [], [], "linda", "-", grant=True, by_tag=True, narrow=False, keep="elena"
    )
    assert skipped is not None and skipped.effect == "skip"
    assert skipped.readers == [] and skipped.denied == []
    narrowed = plan_reader_edit(
        [], [], "linda", "-", grant=True, by_tag=True, narrow=True, keep="elena"
    )
    assert narrowed is not None and narrowed.effect == "write"
    assert narrowed.readers == ["elena", "linda"]
    by_key = plan_reader_edit([], [], "linda", "elena", grant=True, by_tag=False, narrow=False)
    assert by_key is not None and by_key.readers == ["elena", "linda"] and by_key.denied == []


def test_a_grant_clears_a_deny_and_a_revoke_on_an_open_row_writes_one() -> None:
    cleared = plan_reader_edit(
        [], ["linda"], "linda", "-", grant=True, by_tag=True, narrow=False, keep="elena"
    )
    assert cleared is not None and cleared.effect == "write"
    assert cleared.readers == [] and cleared.denied == []
    denied = plan_reader_edit([], [], "linda", "-", grant=False, by_tag=True, narrow=False)
    assert denied is not None and denied.effect == "deny"
    assert denied.readers == [] and denied.denied == ["linda"]
    assert (
        plan_reader_edit([], ["linda"], "linda", "-", grant=False, by_tag=True, narrow=False)
        is None
    )
    full = [f"d{i}" for i in range(MAX_READERS)]
    with pytest.raises(ValueError, match="denied"):
        plan_reader_edit([], full, "extra", "-", grant=False, by_tag=True, narrow=False)


def test_a_listed_row_changes_only_its_reader_list() -> None:
    revoked = plan_reader_edit(
        ["elena", "linda"], [], "linda", "elena", grant=False, by_tag=False, narrow=False
    )
    assert revoked is not None and revoked.effect == "write"
    assert revoked.readers == ["elena"] and revoked.denied == []
    assert (
        plan_reader_edit(["elena"], [], "bob", "elena", grant=False, by_tag=False, narrow=False)
        is None
    )
    granted = plan_reader_edit(
        ["elena"], ["linda"], "linda", "elena", grant=True, by_tag=True, narrow=False
    )
    assert granted is not None and granted.readers == ["elena", "linda"] and granted.denied == []
    assert (
        plan_reader_edit(
            ["elena", "linda"], [], "linda", "elena", grant=True, by_tag=False, narrow=False
        )
        is None
    )


def _auth(**extra: object) -> AuthInfo:
    return AuthInfo(
        subject="user:bob",
        org="o",
        namespaces=("n",),
        roles=("writer",),
        is_service_account=False,
        **extra,  # type: ignore[arg-type]
    )


def test_lite_trusts_the_declared_user(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "storage", "chdb")
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    set_current_auth(_auth())
    assert caller_principals("alice") == frozenset({"alice"})
    set_current_auth(None)


def test_a_required_token_ignores_the_body_user(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "storage", "clickhouse")
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    set_current_auth(
        AuthInfo(
            subject="user:alice",
            org="o",
            namespaces=("n",),
            roles=("writer",),
            is_service_account=False,
            read_user_id="alice",
            agent_principal="agent:clinic",
        )
    )
    assert caller_principals("bob") == frozenset({"user:alice", "alice", "agent:clinic", "clinic"})
    set_current_auth(None)


def test_auth_off_trusts_the_declared_user(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "storage", "clickhouse")
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    set_current_auth(_auth())
    assert caller_principals("dr_rao") == frozenset({"dr_rao"})
    assert caller_principals("-") == frozenset()
    assert caller_is_shared("-") is True
    assert caller_is_shared("alice") is False
    set_current_auth(None)


def test_a_required_token_pinned_to_a_person_is_not_the_shared_writer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "storage", "clickhouse")
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    set_current_auth(_auth(read_user_id="alice"))
    assert caller_is_shared("-") is False
    set_current_auth(None)


def test_an_unpinned_service_token_is_the_shared_writer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "storage", "clickhouse")
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    set_current_auth(
        AuthInfo(
            subject="sa:bot",
            org="o",
            namespaces=("n",),
            roles=("writer",),
            is_service_account=True,
            read_user_id="",
        )
    )
    assert caller_is_shared("alice") is True
    set_current_auth(
        AuthInfo(
            subject="sa:bot",
            org="o",
            namespaces=("n",),
            roles=("writer",),
            is_service_account=True,
            read_user_id="-",
        )
    )
    assert caller_is_shared("alice") is True
    set_current_auth(None)


def test_a_named_user_search_also_returns_open_shared_rows() -> None:
    from server.memory.domain.search_sql import _build_where
    from server.memory.domain.search_types import SearchQuery

    def query(**kw: object) -> SearchQuery:
        base: dict[str, object] = {
            "org": "o",
            "namespace": "n",
            "scope": "private",
            "agent": "*",
            "embedding_model": "m",
            "query_vec": [0.0],
            "top_k": 5,
        }
        base.update(kw)
        return SearchQuery(**base)

    named, _params = _build_where(query(user_id="dr_rao"))
    sql = " ".join(named)
    assert "e.user_id = '-'" in sql
    assert "empty(e.readers)" in sql
    assert "NOT hasAny(e.denied" in sql
    assert "hasAny(e.readers" in sql
    shared, _params = _build_where(query(user_id="-"))
    assert "e.user_id = '-'" not in " ".join(shared)
    open_read, _params = _build_where(query())
    open_sql = " ".join(open_read)
    assert open_sql.count("empty(e.readers)") == 1
    assert "e.user_id = {user_id:String}" not in open_sql


def _set_body(**extra: object) -> dict[str, object]:
    return {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "memory_key": "dx2",
        "value": "a clinic appointment",
        **extra,
    }


def test_memory_set_refuses_an_unknown_field() -> None:
    refused = arg_check.named_argument_error(memory_set, _set_body(readres=["alice"]))
    assert refused is not None
    detail = refused.error_detail()
    assert detail["code"] == "UNKNOWN_ARGUMENT"
    assert "nothing was stored" in detail["message"]


def test_await_verdict_is_still_ignored() -> None:
    assert arg_check.named_argument_error(memory_set, _set_body(await_verdict=True)) is None


def test_memory_pin_still_reports_an_unknown_field() -> None:
    # A distant name is reported, not refused. A near miss of a real field is
    # still a 422, as every other write refuses one.
    assert arg_check.named_argument_error(memory_pin, _set_body(not_a_field=True)) is None


def test_bulk_set_refuses_an_unknown_entry_field() -> None:
    body = {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "entries": [{"memory_key": "dx2", "value": "a", "readres": ["alice"]}],
    }
    refused = arg_check.named_argument_error(memory_bulk_set, body)
    assert refused is not None
    assert refused.error_detail()["code"] == "UNKNOWN_ARGUMENT"


def test_grant_and_revoke_are_audited_writer_ops() -> None:
    for name in ("memory.grant", "memory.revoke"):
        op = OPERATIONS_BY_NAME[name]
        assert op.audit is True
        assert op.required_role.name == "WRITER"
        assert op.audit_subject is not None
