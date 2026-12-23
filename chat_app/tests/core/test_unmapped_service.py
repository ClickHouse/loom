"""Under `identity.unmapped: service` a person Loom cannot name is asked for as the app
itself, naming the person; the app starts so only when Loom says that is safe."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
from fake_loom import ABSENT, FakeLoom
from loom_chat_app import app
from loom_chat_app.adapters.testing import MemoryPlatform, member
from loom_chat_app.config import ChatAppConfig, ConfigError
from loom_chat_app.lifecycle import Runner
from loom_chat_app.loom_client import LoomClient
from loom_chat_app.store.base import Store

from core.turns import both_passes, put, turn

SERVICE = {"unmapped": "service", "email_domains": ["example.com"]}


@pytest.mark.parametrize("backend", ["embedded"], indirect=True)
@pytest.mark.parametrize("changes", [{"email": "ada@acme.test"}, {"email_verified": False}])
async def test_an_unmapped_person_is_named_and_never_acted_for(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    changes: dict[str, Any],
) -> None:
    platform.people["member-1"] = member("member-1", **changes)
    tid = await put(store, platform)
    await both_passes(store, make_runner(identity=SERVICE))
    done = await turn(store, tid)
    assert (done.state, done.outcome) == ("posted", "ok")
    assert fake_loom.headers == [
        {
            "X-Request-Id": done.request_id,
            "X-Loom-On-Behalf-Of": "",
            "X-Loom-Unmapped-Person": "member-1",
        }
    ]
    # No grant is confirmed for a person Loom cannot name.
    assert fake_loom.who_asked == []


@pytest.fixture
async def service(
    make_config: Callable[..., ChatAppConfig],
) -> AsyncIterator[tuple[ChatAppConfig, LoomClient]]:
    cfg = make_config(identity=SERVICE)
    client = LoomClient(cfg.loom)
    yield cfg, client
    await client.close()


async def test_the_live_check_passes_when_every_namespace_is_open_and_reads_are_not_recorded(
    service: tuple[ChatAppConfig, LoomClient], fake_loom: FakeLoom
) -> None:
    await app.live_checks(*service)
    [asked] = fake_loom.who_asked
    assert (asked["ceiling_access"], asked["X-Loom-On-Behalf-Of"]) == ("true", "")


@pytest.mark.parametrize(
    ("capabilities", "ceiling", "path", "reason"),
    [
        ({"audit_reads_required": "bots"}, None, "identity.unmapped", "audit_reads_required"),
        ({"audit_reads_required": "all"}, None, "identity.unmapped", "audit_reads_required"),
        ({}, None, "identity.unmapped", "audit_reads_required"),
        (
            None,
            [{"namespace": "handbook", "open": False, "granted": True}],
            "loom.namespace",
            "restricted_namespace",
        ),
        (None, [], "loom.namespace", "restricted_namespace"),
    ],
    ids=["receipts_bots", "receipts_all", "receipts_unreported", "restricted", "unreported"],
)
async def test_the_live_check_refuses_what_would_answer_past_a_grant(
    service: tuple[ChatAppConfig, LoomClient],
    fake_loom: FakeLoom,
    capabilities: dict[str, Any] | None,
    ceiling: list[dict[str, Any]] | None,
    path: str,
    reason: str,
) -> None:
    if capabilities is not None:
        fake_loom.capabilities = capabilities
    if ceiling is not None:
        fake_loom.ceiling = ceiling
    with pytest.raises(ConfigError) as caught:
        await app.live_checks(*service)
    error = caught.value
    assert (error.code, error.path, error.reason) == ("unmapped_service_refused", path, reason)


async def test_the_live_check_names_the_further_namespace_that_is_not_open(
    service: tuple[ChatAppConfig, LoomClient], fake_loom: FakeLoom
) -> None:
    cfg, client = service
    loom = cfg.loom.model_copy(update={"namespaces": ["handbook", "runbooks"]})
    fake_loom.ceiling = [
        {"namespace": "handbook", "open": True, "granted": True},
        {"namespace": "runbooks", "open": False, "granted": True},
    ]
    with pytest.raises(ConfigError) as caught:
        await app.live_checks(cfg.model_copy(update={"loom": loom}), client)
    assert (caught.value.path, caught.value.reason) == ("loom.namespaces", "restricted_namespace")


async def test_the_live_check_refuses_a_whoami_that_reports_no_namespace_as_not_trusted(
    service: tuple[ChatAppConfig, LoomClient], fake_loom: FakeLoom
) -> None:
    # Loom reports `ceiling_access` only to a trusted caller; an older Loom never does.
    fake_loom.who = {"ceiling_access": ABSENT}
    with pytest.raises(ConfigError) as caught:
        await app.live_checks(*service)
    error = caught.value
    assert (error.code, error.path, error.reason) == (
        "unmapped_service_refused",
        "identity.unmapped",
        "not_trusted_caller",
    )


async def test_the_live_check_refuses_when_loom_does_not_answer(
    service: tuple[ChatAppConfig, LoomClient], fake_loom: FakeLoom
) -> None:
    fake_loom.who_error = (503, {"code": "BACKEND_UNAVAILABLE"})
    with pytest.raises(ConfigError) as caught:
        await app.live_checks(*service)
    assert (caught.value.code, caught.value.reason) == ("unmapped_service_refused", "unchecked")


async def test_under_refuse_the_live_check_asks_loom_nothing(
    make_config: Callable[..., ChatAppConfig], fake_loom: FakeLoom
) -> None:
    cfg = make_config()
    client = LoomClient(cfg.loom)
    try:
        await app.live_checks(cfg, client)
    finally:
        await client.close()
    assert fake_loom.who_asked == []
