"""The operator entries' audience grants are applied once per configuration change.

One replica at a time applies them (a fleet lease); a change is written only at a newer
configuration generation than the stored one, audited once however many replicas or
retries apply it, and journalled under an id that is the same on a retry. An equal
generation with another value applies only what both allow and is reported as drift.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any

import pytest

from server.code.app import repo_audience
from server.code.app.index import audience_config as ac
from server.code.domain.audience import Stored, entry_digest
from server.code.domain.index import repos
from server.code.domain.index.repos import RepoConfig
from server.code.store.index import code_repo_audience as store
from server.core import governance_journal, grant_cache, leases, public_grants
from server.core.errors import AuthInsufficientError
from server.core.governance_fields import UNREAD
from server.core.logging_config import request_id_var
from server.observability import audit
from server.settings import settings


def _entry(ns: str, grants: tuple[str, ...] | None) -> RepoConfig:
    return RepoConfig(
        org="acme",
        namespace=ns,
        repo="acme/app",
        git_dir="",
        git_remote="",
        git_branch="main",
        path_prefixes=(),
        github_token="",
        audience_grants=grants,
    )


class _World:
    """One ClickHouse as the step sees it: the stored rows, the audit log, the journal's
    records and the fleet lease."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.audits: list[dict[str, Any]] = []
        self.journal: list[dict[str, Any]] = []
        self.lease_held = False
        self.fail_writes = 0
        self.outcomes: list[str] = []

    def stored(self, ns: str, grants: tuple[str, ...], *, source: str, generation: int) -> None:
        self.rows[ns] = store.new_row(
            "acme",
            ns,
            grants,
            source=source,  # type: ignore[arg-type]
            generation=generation,
            digest=entry_digest("acme", ns, grants) if source == "config" else "",
        )

    async def read_many(self, org: str, namespaces: list[str]) -> dict[str, dict[str, Any]]:
        return {ns: dict(self.rows[ns]) for ns in namespaces if ns in self.rows}

    async def read_one(self, org: str, namespace: str) -> dict[str, Any] | None:
        row = self.rows.get(namespace)
        return dict(row) if row else None

    async def change_audited(self, org: str, ns: str, event: str, change: str) -> bool:
        return any(a["subject"]["change"] == change for a in self.audits)

    async def emit_strict(self, event: str, **kw: Any) -> str:
        self.audits.append({"event": event, **kw})
        return "audit-id"

    async def governed_write(self, table: str, rows: list[dict[str, Any]], write: Any, **kw: Any):
        if self.fail_writes:
            self.fail_writes -= 1
            raise RuntimeError("the write did not land")
        (row,) = rows
        held = kw["stored"]
        # The records the write journals, as `governed_write` builds them.
        _, widening = governance_journal._changes(
            table,
            [(held[0] if held else None, row)],
            actor="ada@example.com",
            default=UNREAD,
        )
        self.journal.append(
            {
                "table": table,
                "request_id": request_id_var.get(),
                "widening": widening,
                "to": list(row["audience_grants"]),
            }
        )
        self.rows[row["namespace"]] = row

    @contextlib.asynccontextmanager
    async def lease(self, name: str, **kw: Any) -> AsyncIterator[None]:
        if self.lease_held:
            raise leases.LeaseBusy(name)
        self.lease_held = True
        try:
            await asyncio.sleep(0.01)  # a second replica's pass starts meanwhile
            yield
        finally:
            self.lease_held = False


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()

    @contextlib.asynccontextmanager
    async def claim(org: str, namespace: str, **kw: Any) -> AsyncIterator[None]:
        yield

    async def changed(org: str, **kw: Any) -> None:
        return None

    monkeypatch.setattr(store, "read_many", w.read_many)
    monkeypatch.setattr(store, "read_one", w.read_one)
    monkeypatch.setattr(store, "change_audited", w.change_audited)
    monkeypatch.setattr(audit, "emit_strict", w.emit_strict)
    monkeypatch.setattr(governance_journal, "governed_write", w.governed_write)
    monkeypatch.setattr(leases, "cluster_lease", w.lease)
    monkeypatch.setattr(ac, "account_change", claim)
    monkeypatch.setattr(grant_cache, "changed", changed)
    monkeypatch.setattr(ac, "record_code_audience_config", w.outcomes.append)
    ac.reset_for_tests()
    yield w
    ac.reset_for_tests()


def _configure(
    monkeypatch: pytest.MonkeyPatch,
    generation: int,
    *entries: RepoConfig,
    configured: dict[str, tuple[str, ...] | None] | None = None,
) -> None:
    """This process's entries at `generation`, each configured as it serves, or as
    `configured` says by namespace (a registry restriction serves another value)."""
    by_key = {(e.org, e.namespace): e.audience_grants for e in entries}
    by_key.update({("acme", ns): v for ns, v in (configured or {}).items()})
    monkeypatch.setattr(settings, "config_generation", generation)
    monkeypatch.setattr(repos, "config_entries", lambda: list(entries))
    monkeypatch.setattr(repos, "configured_audience_grants", lambda: dict(by_key))


def _replica() -> None:
    """Another process: its own `_done`, the same store."""
    ac._done = False


def test_two_replicas_at_once_write_audit_and_journal_the_change_once(
    monkeypatch: pytest.MonkeyPatch, world: _World
) -> None:
    world.stored("app", ("group:eng",), source="config", generation=1)
    _configure(monkeypatch, 2, _entry("app", ("public",)))

    async def both() -> None:
        await asyncio.gather(ac.apply_once(), ac.apply_once())

    asyncio.run(both())
    assert world.outcomes.count("leasebusy") == 1 and len(world.journal) == 1
    # the replica that found the lease held tries again at its next registry read
    _replica()
    asyncio.run(ac.apply_once())
    assert world.outcomes[-1] == "nothing"
    assert len(world.journal) == 1 and world.journal[0]["widening"]
    assert len(world.audits) == 1
    (record,) = world.audits
    assert record["event"] == "code.repo.audience_grants"
    assert record["actor"] == "config:code_repos"
    assert record["subject"]["from"] == ["group:eng"] and record["subject"]["to"] == ["public"]
    assert record["subject"]["generation"] == 2 and record["subject"]["source"] == "config"
    stored = store.stored(world.rows["app"])
    assert stored.grants == ("public",) and stored.source == "config"
    assert stored.generation == 2
    assert stored.digest == entry_digest("acme", "app", ("public",))
    # the journal's change id is the configuration change's, the same on any retry
    change = record["subject"]["change"]
    assert world.journal[0]["request_id"] == f"code_repo_audience:acme:app:{change}"
    # journalled under the configuration and its generation, which a restore reports as
    # made again by the configuration
    (recorded,) = world.journal[0]["widening"]
    assert (recorded.actor, recorded.config_generation) == ("config:code_repos", "2")
    assert ac._done and world.outcomes.count("applied") == 1


def test_an_entry_naming_public_is_stored_while_the_org_s_public_grants_are_off(
    monkeypatch: pytest.MonkeyPatch, world: _World
) -> None:
    """Fails when the step refuses or drops an operator entry's `public` while the org's
    public grants are off: the entry is stored as configured, and only the read side
    withholds it until the switch is on (`repo_audience.granted_namespaces`)."""

    async def off(org: str) -> bool:
        return False

    monkeypatch.setattr(public_grants, "_enabled", off)
    configured = ("group:eng", "public")
    _configure(monkeypatch, 1, _entry("app", configured))
    asyncio.run(ac.apply_once())
    row = world.rows["app"]
    assert (row["org"], row["namespace"]) == ("acme", "app")
    assert store.stored(row) == Stored(
        grants=configured,
        source="config",
        generation=1,
        digest=entry_digest("acme", "app", configured),
    )
    assert [r["subject"]["to"] for r in world.audits] == [list(configured)]
    # the switch reads off: `require_on`, which both ops that grant `public` call, refuses
    with pytest.raises(AuthInsufficientError) as refused:
        asyncio.run(public_grants.require_on("acme"))
    assert (refused.value.status_code, refused.value.to_detail()["reason"]) == (
        403,
        "public_grants_off",
    )


def test_a_crash_between_the_audit_and_the_write_audits_once(
    monkeypatch: pytest.MonkeyPatch, world: _World
) -> None:
    _configure(monkeypatch, 3, _entry("app", ("group:eng",)))
    world.fail_writes = 1
    asyncio.run(ac.apply_once())
    assert len(world.audits) == 1 and world.journal == [] and not ac._done
    assert "error" in world.outcomes
    asyncio.run(ac.apply_once())
    assert len(world.audits) == 1 and len(world.journal) == 1 and ac._done
    assert store.stored(world.rows["app"]).grants == ("group:eng",)


def test_an_older_generation_writes_nothing(monkeypatch: pytest.MonkeyPatch, world: _World) -> None:
    world.stored("app", ("group:eng",), source="config", generation=5)
    _configure(monkeypatch, 4, _entry("app", ("public",)))
    asyncio.run(ac.apply_once())
    assert world.journal == [] and world.audits == [] and ac._done
    assert world.outcomes == ["nothing"] and ac.drift() == []


def test_a_change_at_the_same_generation_applies_only_its_narrowing_and_drifts(
    monkeypatch: pytest.MonkeyPatch, world: _World
) -> None:
    world.stored("app", ("group:eng", "public"), source="config", generation=5)
    _configure(monkeypatch, 5, _entry("app", ("group:eng", "group:ops")))
    asyncio.run(ac.apply_once())
    assert store.stored(world.rows["app"]).grants == ("group:eng",)
    assert [bool(j["widening"]) for j in world.journal] == [False]
    assert ac.drift() == ["acme/app"] and "drift" in world.outcomes
    check = ac.readiness_check()
    ok, why = check.ok, check.reason
    assert not ok
    assert why == (
        "configuration changed without a new generation: 1 repositories; raise "
        "configGeneration (LOOM_CONFIG_GENERATION) and roll out"
    )


def test_a_newer_generation_with_the_stored_value_takes_the_row_so_an_older_one_cannot(
    monkeypatch: pytest.MonkeyPatch, world: _World
) -> None:
    """Fails when a release that sets the value already stored leaves the row at its old
    generation: a pod of a release between the two would then take it back."""
    world.stored("app", ("group:eng",), source="config", generation=3)
    _configure(monkeypatch, 5, _entry("app", ("group:eng",)))
    asyncio.run(ac.apply_once())
    stored = store.stored(world.rows["app"])
    assert (stored.grants, stored.generation) == (("group:eng",), 5)
    # the same list again: no audit row, and the journal sees no grant added
    assert world.audits == [] and [bool(j["widening"]) for j in world.journal] == [False]
    # a pod of release 4, which set another value, comes up late
    _replica()
    _configure(monkeypatch, 4, _entry("app", ("group:ops",)))
    asyncio.run(ac.apply_once())
    assert store.stored(world.rows["app"]).grants == ("group:eng",)
    assert world.audits == [] and len(world.journal) == 1


def test_a_registry_restriction_of_an_entry_naming_public_is_no_drift(
    monkeypatch: pytest.MonkeyPatch, world: _World
) -> None:
    """Fails when an entry whose list a maintainer's restriction left without `public`
    reads as a configuration changed without a new generation at the next start."""
    configured = ("group:eng", "public")
    world.stored("app", ("group:eng",), source="config", generation=5)
    world.rows["app"]["config_digest"] = entry_digest("acme", "app", configured)
    _configure(monkeypatch, 5, _entry("app", ("group:eng",)), configured={"app": configured})
    monkeypatch.setattr(repos, "_config_errors", {})
    asyncio.run(ac.apply_once())
    assert ac.drift() == [] and world.journal == [] and world.audits == []
    assert ac.readiness_check().ok


def test_a_restricted_pass_at_a_newer_generation_keeps_the_groups_once_reopened(
    monkeypatch: pytest.MonkeyPatch, world: _World
) -> None:
    """Fails when a maintainer's restriction empties the entry's list: the pass at the
    newer generation stores no grants under the configured list's digest, and the entry
    reopened at that generation reads as applied, so its group goes unserved with no
    drift until the next generation."""
    configured = ("group:eng", "public")
    entry = _entry("app", configured)
    restricted = repos.under_access(entry, replace(entry, classification="restricted"))
    assert restricted.audience_grants == ("group:eng",)
    world.stored("app", configured, source="config", generation=5)
    _configure(monkeypatch, 6, restricted, configured={"app": configured})
    asyncio.run(ac.apply_once())
    assert store.stored(world.rows["app"]).grants == ("group:eng",)
    # reopened at the same generation: nothing to write, no drift, the group still served
    _replica()
    _configure(monkeypatch, 6, entry)
    asyncio.run(ac.apply_once())
    stored = store.stored(world.rows["app"])
    assert (stored.grants, stored.generation) == (("group:eng",), 6)
    assert ac.drift() == [] and len(world.journal) == 1
    assert asyncio.run(repo_audience._served("acme", "app", stored.grants, entry)) == ("group:eng",)


def test_a_lease_held_elsewhere_writes_nothing_and_leaves_the_step_to_run_again(
    monkeypatch: pytest.MonkeyPatch, world: _World
) -> None:
    _configure(monkeypatch, 2, _entry("app", ("group:eng",)))
    world.lease_held = True
    asyncio.run(ac.apply_once())
    assert world.rows == {} and world.audits == [] and not ac._done
    assert world.outcomes == ["leasebusy"]


def test_a_released_key_hands_the_value_to_the_maintainers_with_none(
    monkeypatch: pytest.MonkeyPatch, world: _World
) -> None:
    world.stored("app", ("group:eng",), source="config", generation=2)
    _configure(monkeypatch, 3, _entry("app", None))
    asyncio.run(ac.apply_once())
    stored = store.stored(world.rows["app"])
    assert stored.grants == () and stored.source == "op" and stored.generation == 3


def test_a_maintainers_value_is_kept_until_the_configuration_sets_the_key(
    monkeypatch: pytest.MonkeyPatch, world: _World
) -> None:
    world.stored("app", ("group:eng",), source="op", generation=0)
    _configure(monkeypatch, 3, _entry("app", None))
    asyncio.run(ac.apply_once())
    assert world.journal == [] and store.stored(world.rows["app"]).source == "op"


# The readiness line for one entry whose `audience_grants` cannot be used.
_UNUSABLE = (
    "code repo audience grants: 1 entries have audience_grants that cannot be used; an "
    "entry that is served is served with none (see the log)"
)


def _publish(monkeypatch: pytest.MonkeyPatch, errors: dict[str, str]) -> None:
    """Publish `errors` as the loader does, in a process that recorded and logged none:
    the test's end puts back what the module held."""
    monkeypatch.setattr(repos, "_config_errors", {})
    monkeypatch.setattr(repos, "_config_errors_logged", set())
    monkeypatch.setattr(repos, "_config_evaluated", False)
    repos._publish_config_errors(errors)


def test_public_on_a_restricted_entry_serves_none_and_says_so(
    monkeypatch: pytest.MonkeyPatch, world: _World
) -> None:
    monkeypatch.setattr(settings, "code_self_service_enabled", False)
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        json.dumps(
            [
                {
                    "org": "acme",
                    "namespace": "code-vault",
                    "repo": "acme/vault",
                    "classification": "restricted",
                    "audience_grants": ["group:eng", "public"],
                }
            ]
        ),
    )
    errors: dict[str, str] = {}
    (cfg,) = [
        c for c in repos._configured_from_env(settings, errors) if c.namespace == "code-vault"
    ]
    assert cfg.audience_grants == ()
    _publish(monkeypatch, errors)
    assert "public" in repos._config_errors["audience_public_restricted:code-vault"]
    check = ac.readiness_check()
    ok, why = check.ok, check.reason
    assert not ok
    assert why == _UNUSABLE


def test_an_entry_the_loader_skips_is_counted_for_its_unusable_audience_grants(
    monkeypatch: pytest.MonkeyPatch, world: _World
) -> None:
    """Fails when the readiness line says every entry it counts is served: the loader
    records an entry's unusable `audience_grants` before a later check skips the entry."""
    monkeypatch.setattr(settings, "code_self_service_enabled", False)
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        json.dumps(
            [
                {"org": "acme", "namespace": "code-up", "repo": "acme/widgets"},
                # A fork derives its upstream's clone directory, so the loader skips it.
                {
                    "org": "acme",
                    "namespace": "code-fork",
                    "repo": "other/widgets",
                    "audience_grants": "group:eng",
                },
            ]
        ),
    )
    errors: dict[str, str] = {}
    served = repos._configured_from_env(settings, errors)
    assert [c.namespace for c in served] == ["code-up"]
    assert set(errors) == {"audience_grants:code-fork", "git_dir:code-fork"}
    # True of an entry that is not served: the line says only what becomes of the value.
    assert errors["audience_grants:code-fork"] == (
        "code repo code-fork: audience_grants audience_grants_spelling: its audience_grants "
        "are not used"
    )
    _publish(monkeypatch, errors)
    check = ac.readiness_check()
    assert not check.ok
    assert check.reason == _UNUSABLE
