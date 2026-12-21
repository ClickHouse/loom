# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""A live source's password, sent as the dashboard's Live tab sends it in the body of an
add and then a rotate, against a real ClickHouse user on the test's own server through
the real HTTP router in this process, reaches no log record, no span and no text column
of any Loom table: the stored credential is sealed."""

from __future__ import annotations

import logging
import uuid
from typing import Any

import pytest

from tests.fixtures.live.canary import assert_canary_absent
from tests.integration._live_targets import (  # noqa: F401 — fixture reuse
    LiveTargets,
    head,
    live_targets,
    post,
    served,
    store,
    token,
)
from tests.integration._resources import unique_org

pytestmark = pytest.mark.lite_differs(
    "creates ClickHouse users; chDB runs every statement as its one user"
)


async def test_a_credential_reaches_no_log_line(
    served: Any,
    store: Any,
    live_targets: LiveTargets,
    mint_test_token: Any,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from server.core.ch import own_write_reads

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("loom.handlers")
    monkeypatch.setattr(trace, "get_tracer", lambda *_a, **_kw: tracer)
    caplog.set_level(logging.DEBUG)

    user = live_targets.user("live_canary")
    login = user["login"]
    first, second = f"pw-{uuid.uuid4().hex}", f"pw-{uuid.uuid4().hex}"
    live_targets.ch.command(f"ALTER USER {login} IDENTIFIED BY '{first}'")
    org = unique_org("live-canary")
    admin = token(mint_test_token, org, "analytics", "admin")
    where = {"org": org, "namespace": "analytics", "name": "events"}
    added = await post(served, admin, "live.source.add", {**where, **user, "credential": first})
    assert added.status_code == 200, added.text[:800]
    live_targets.ch.command(f"ALTER USER {login} IDENTIFIED BY '{second}'")
    rotated = await post(served, admin, "live.source.rotate", {**where, "credential": second})
    assert rotated.status_code == 200, rotated.text[:800]

    stored = await head(org, "analytics", "events")
    assert stored is not None and stored["credential_enc"]
    for canary in (first, second):
        assert canary not in added.text + rotated.text
        assert canary not in str(stored["credential_enc"])
        with own_write_reads():
            assert_canary_absent(
                live_targets.ch,
                canary,
                logs=caplog.records,
                spans=exporter.get_finished_spans(),
                allow=(),
            )
