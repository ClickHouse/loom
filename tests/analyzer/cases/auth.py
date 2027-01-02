"""The auth plane's own reads and writes (server/auth/): the grants a token's
claim is capped at, the subject revocations a mint reads, the sign-in state's
compare-and-set in Keeper and the copy's drop of its keys, the signing keyring's
copy and its delete, the JIT registry reads, the standing of a delegated token's creator
and of a connected account's owner, the token list, SCIM's user, subject and
revocation reads, the ClickHouse statements of the Postgres authority's paths for the
tokens and bots, the bots listing's read of each bot's use on the ledger, and the label
state of the namespaces a request names (their settings and incarnations), the bot a
public client's URL is registered to, the refresh grant a refresh and a logout read, and
the pages of `loom cell scim`'s provisioning census. The OAuth exchange and grant change
claims are leases (`server.core.leases`), whose statements are recorded with the leases."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from server.core.versions import next_version
from server.identity.app import me_service_accounts
from tests.analyzer.cases._common import NS, ORG
from tests.analyzer.corpus import Case, RecordingCH


async def _auth(ch: RecordingCH, c: dict[str, Any]) -> None:
    import contextlib

    from server.auth import (
        aliases,
        claims,
        delegation,
        jit,
        keyring,
        revocation,
        service_accounts,
    )
    from server.core import grant_cache
    from server.knowledge.store import connected_accounts

    await grant_cache._read(ORG, "alice@x.io")
    await revocation._read_revocations(["alice"])
    await revocation.list_active()
    # The admin listing: the orgs its rows name, then the rows of the orgs it may read.
    await revocation.named_orgs()
    await revocation.list_active(orgs=[ORG])
    await jit.registry_row(ORG, NS)
    await jit.accounts_naming(ORG, "alice@x.io")
    await jit._ever_granted(ORG, {"namespace": NS, "owner": "alice"})
    await service_accounts.inheriting_tokens_of(ORG, "alice@x.io")
    # What a subject revocation reads beside the whole read: where more pairs name its
    # subject than that read takes, the pairs whose email is verified, and on every call
    # the handles stored in any case.
    await aliases.spellings(ORG, "alice@x.io", verified_only=True)
    await aliases.account_handles(ORG, "alice")
    # Whether a person's address names a Loom principal: of the whole org, and as an
    # administrator of some namespaces can tell (their grants and ledger, then the accounts).
    await aliases.held_by_loom_principal(ORG, "alice@x.io")
    await aliases.held_by_loom_principal(ORG, "alice@x.io", namespaces=[NS])
    # An account's standing: its registry rows by owner, and its grants by the spellings
    # that hold them. A delegated token's creator, then a connected account's owner.
    spellings, holders = ["alice", "alice@x.io"], ["alice@x.io"]
    await delegation._clickhouse_account(ORG, spellings, holders)
    await connected_accounts._clickhouse_standing(ORG, spellings, holders, ch)
    # The token list: the tokens a person made, and those of the namespaces they administer.
    await me_service_accounts._listed_clickhouse(ORG, spellings, holders)
    # Sign-in state: a new key (its insert, then the undo of one whose read-back
    # never showed it), and a swap from a known value.
    with contextlib.suppress(claims.Busy):
        await claims.swap(ch, "code:abc", None, "v1", 0)
    await claims.swap(ch, "code:abc", "v1", "v2", 0)
    # The copy into Postgres at the upgrade's boot: a copied page's drop from Keeper.
    await claims._forget(ch, [{"claim_key": "code:abc"}])
    # The signing keyring's copy: a page by kid, and the delete of the copied rows.
    await keyring._copy_page(ch, "k1", 5000)
    await keyring._delete_rows(ch, ["default", "k1"])


async def _scim(ch: RecordingCH, c: dict[str, Any]) -> None:
    from server.auth import revocation, scim, service_accounts

    await scim.find("alice@x.io")
    await scim.page(1, 10)
    await scim.page(1, 10, email="alice@x.io")  # the emails filters
    await scim.page(1, 10, email="alice@x.io", work=True)
    await scim.deactivated("alice@x.io", org="")  # every SSO sign-in reads it, SCIM on or off
    await scim._row(scim.user_id("alice@x.io"))
    await scim._subjects("alice@x.io")
    await scim._orgs_beyond("alice", {ORG})
    await scim._orgs_beyond("alice", set())  # a subject the email no longer reaches: NOT IN []
    await scim._held_by_another_inactive("id", "alice")
    await scim.deleted_subjects(["alice"], org="")  # a restore's read of who was deleted
    await revocation.refresh()
    await revocation.revoked_outright("alice")
    await revocation.stored("alice")
    await revocation._next_version("alice")
    await service_accounts.revoke_created_by(["alice"], revoked_by="scim")
    # A new token's version, past every row its name held, and the ancestry its
    # former holder hands down first.
    await next_version(ch, "loom.service_accounts", {"org": ORG, "name": "bot"})
    await service_accounts.hand_down_lineage(ORG, "bot")


async def _postgres_mode(ch: RecordingCH, c: dict[str, Any]) -> None:
    """Under the Postgres authority: the copy's pages of the tokens, bots, revocations,
    OAuth state and SCIM users at the upgrade's boot, and the ClickHouse leg of each read
    split beside a Postgres one."""
    from server.auth import machines, oauth_store, revocation, scim, self_signup, service_accounts
    from server.insights.store import adoption_telemetry as adoption
    from server.observability import otel_probes

    await machines._copy_page(ch, "b1", 5000)
    await service_accounts._copy_page(ch, [ORG, "t1"], 5000)
    await revocation._copy_page(ch, "00", 5000)
    await oauth_store._copy_page(ch, ["client", "loom-a"], 5000)
    await scim._copy_page(ch, "", 5000)
    # The registered pairs, those of a chunk of SCIM-revoked owners and those of a chunk of
    # (org, owner) pairs an org's SCIM token revoked, the revocations read from Postgres.
    await ch.query_all(adoption._REGISTERED_PAIRS + adoption._PAIRS_SETTINGS)
    await ch.query_all(
        adoption._REGISTERED_PAIRS_OF + adoption._PAIRS_SETTINGS, params={"owners": ["a@x.io"]}
    )
    await ch.query_all(
        adoption._REGISTERED_PAIRS_IN + adoption._PAIRS_SETTINGS,
        params={"pairs": [(ORG, "a@x.io")]},
    )
    await ch.query_all(otel_probes._AGENT_MARKS_SQL, params={"window": 600})
    # The name-in-use read's task legs, the rest read in Postgres. No org admins' leg: it
    # joins only under ClickHouse-only.
    held = self_signup._HELD_TASKS + self_signup._CH_TASK_EVENT_POSTED
    await ch.query_one(held, params={"org": ORG, "name": "alice@x.io"})


async def _bots_use(ch: RecordingCH, _c: dict[str, Any]) -> None:
    from server.auth.context import collections_where
    from server.core.principals import COLLECTION_PREFIX
    from server.identity.store import bot_use

    scope, scope_params = collections_where([COLLECTION_PREFIX + "research"])
    await bot_use.use_in_view(
        ORG, ["b1", "b2"], hidden=[NS], scope=scope, scope_params=scope_params, ch=ch
    )


async def _token_use(ch: RecordingCH, _c: dict[str, Any]) -> None:
    """The token list's last uses, over a member's namespaces."""
    from server.identity.store import token_use

    await token_use.last_uses(
        ORG,
        ["sa:ci-1", "sa:ci-2"],
        scope_where=" AND namespace IN {ns_list:Array(String)}",
        scope_params={"ns_list": [NS]},
        ch=ch,
    )


async def _label_facts(ch: RecordingCH, _c: dict[str, Any]) -> None:
    """The label state of the namespaces asked: the org's label settings, unless an
    earlier drive left them in the grant cache, and each name's incarnation by key."""
    from server.auth import namespace_labels

    await namespace_labels.facts(ORG, [NS, "n2"])


async def _kept_count(ch: RecordingCH, _c: dict[str, Any]) -> None:
    """The kept count's reads: the org's live label sets that hold a person's kept entry,
    and the live rows of some shadows under some of them, less those a removal entry the
    request does not hold leaves out, to a cap."""
    from server.auth import namespace_labels
    from server.core.label_scope import LabelScope
    from server.memory.store import reads

    await namespace_labels.kept_sets(ORG, "ana")
    label = LabelScope(targets=(NS, "n2"), unheld={NS: ("team#0:everyone",)})
    sets = {f"{NS}~derived": {3, 4}, "n2~derived": {5}}
    await reads.set_row_counts(ORG, sets, label=label, cap=10_000)


async def _public_clients(ch: RecordingCH, _c: dict[str, Any]) -> None:
    """The public client reads: the bot of an org registered under a client ID URL, and
    whether any org registers the URL, which the authorization endpoint reads first."""
    from server.auth import machines

    url = "https://app.example.com/oauth/client.json"
    await machines.by_client_id_url(ORG, url)
    await machines.client_id_url_registered(url)


async def _refresh_grant(ch: RecordingCH, _c: dict[str, Any]) -> None:
    """The grant of a refresh token, a sign-in session's or a public client's."""
    from server.auth.oauth_store import ClickHouseStore

    await ClickHouseStore().refresh_grant("rid")


async def _scim_census(ch: RecordingCH, _c: dict[str, Any]) -> None:
    """A page of each source the census reads before a cell requires SCIM, after a cursor:
    the accounts, the refresh grants' sessions of either type and the service tokens."""
    import time

    from server.cli import cell_scim

    cursor = {"bytes": 4096, "started": 1, "after0": "", "after1": "r1"}
    for kind in cell_scim._SOURCES:
        await cell_scim._page(ch, kind, cursor, time.monotonic() + 60)


def _scim_rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    # The one-row answers a count and `next_version` read, and one live token
    # the person made, so its name's re-read under the claim runs too.
    if "AS live FROM loom.service_accounts" in sql and "alice" in params.get("subs", []):
        made = datetime(2026, 1, 1)
        token = {"org": ORG, "name": "bot", "sa_subject": "sa:bot-1", "created_by": "alice"}
        return [{**token, "created_at": made, "lineage": ["alice"], "live": 1}]
    if "SELECT sa_subject, created_by, lineage FROM" in sql:
        return [{"sa_subject": "sa:bot-1", "created_by": "alice", "lineage": ["alice"]}]
    if "SELECT name FROM loom.service_accounts" in sql:
        return [{"name": "child"}]
    if "count() AS n" in sql:
        return [{"n": 0}]
    if "max(version)" in sql:
        return [{"v": 1}]
    return []


def cases() -> list[Case]:
    return [
        Case("auth_reads_and_claims", "server.auth", _auth, {}),
        Case("scim_reads", "server.auth", _scim, {"scim_token": ["s" * 32]}, rows=_scim_rows),
        Case("postgres_mode_token_reads", "server.auth", _postgres_mode, {}),
        Case("bots_listing_use", "server.identity.store.bot_use", _bots_use, {}),
        Case("token_list_last_use", "server.identity.store.token_use", _token_use, {}),
        Case("namespace_label_facts", "server.auth.namespace_labels", _label_facts, {}),
        Case("kept_count_reads", "server.auth.namespace_labels", _kept_count, {}),
        Case("public_client_reads", "server.auth.machines", _public_clients, {}),
        Case("oauth_refresh_grant", "server.auth.oauth_store", _refresh_grant, {}),
        Case("scim_census_pages", "server.cli.cell_scim", _scim_census, {}),
    ]
