"""An operator's bounded import into a separately owned tracker record."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from typing import Any

from server.clients import github_feed as provider
from server.core.lease_writes import fenced
from server.core.repo_base import _CHClient
from server.core.secrets_at_rest import resealed, seal, unseal
from server.memory.app.provenance import writer_actor
from server.tracker.app import linear_feed
from server.tracker.domain import github_feed as domain
from server.tracker.domain import linear_feed as linear_domain
from server.tracker.store import github_feed as store

VISIBILITY_TTL_S = 900  # not a setting: fixed freshness ceiling for stored access observations
TURN_TIMEOUT_S = 120  # not a setting: execution ceiling for one operator CLI turn
# Version 2 adds feed_providers; a version-1 record holds only GitHub repositories.
# Version 3 allows a repository with no sealed token, which an application key syncs.
SCHEMA_VERSION = 3
_GITHUB_ACTOR = "process:tracker-github-feed"


@dataclass(frozen=True)
class _Observation:
    repository_id: int
    private: bool
    observed: datetime
    context: str  # what the provider's scans need from the check, such as a team id


@dataclass(frozen=True)
class _Provider:
    name: str
    purpose: str
    actor: str
    streams: tuple[str, ...]
    # A provider whose rows are always private may not be listed in a standard namespace.
    restricted_only: bool
    validate: Callable[[str], str]
    # (repository id, private, context) from one visibility check.
    observe: Callable[[str, str], Awaitable[tuple[int, bool, str]]]
    fetch: Callable[[dict[str, Any], str, Any, str, str], Awaitable[domain.Scan]]
    # A token for one repository from an application key; None where the provider has none.
    mint: Callable[[provider.Application, str], Awaitable[str]] | None = None


@dataclass
class _Access:
    """One run's token, in memory only."""

    token: str = field(repr=False)
    # Mints the run's one further token; None for a sealed token and once it is spent.
    renew: Callable[[], Awaitable[str]] | None = None


def _restricts(current: dict[str, Any], proof: _Observation | None) -> bool:
    return proof is not None and (
        current["repository_id"] != proof.repository_id
        or proof.private
        and not current["is_private"]
    )


async def _invalidate(
    ch: _CHClient, current: dict[str, Any], uncertain: Callable[[bool], None], purpose: str
) -> None:
    uncertain(True)
    await _put(ch, current | {"available": 0, "visible_until": domain.EPOCH}, purpose)
    uncertain(False)


async def _observe(ch: _CHClient, spec: _Provider, repo: str, token: str) -> _Observation:
    observed = await store.clock(ch)
    ident, private, context = await spec.observe(repo, token)
    return _Observation(ident, private, observed, context)


def identity(org: str, actor: str = _GITHUB_ACTOR) -> dict[str, str]:
    if not org or org == "-":
        raise domain.FeedInputError("feed requires an explicit organization")
    return dict(
        org=org,
        namespace="-",
        agent="-",
        user_id="-",
        session_id="-",
        actor=writer_actor(actor),
        source_class="imported",
    )


def _key(database_uuid: str) -> str:
    return f"tracker-feed.writer/{database_uuid}"


async def require_owner(ch: _CHClient, org: str, owner_uuid: str) -> int:
    """The record's schema version, once the record is this deployment's."""
    row = await store.owner(ch)
    if (
        not row
        or row["org"] != org
        or str(row["owner_uuid"]) != owner_uuid
        # Every version `initialize` upgrades; a record ahead of this build is refused.
        or row["schema_version"] not in range(1, SCHEMA_VERSION + 1)
    ):
        raise domain.FeedInputError("record belongs to another deployment or schema")
    return int(row["schema_version"])


def _owner_row(org: str, owner_uuid: str) -> dict[str, Any]:
    return identity(org) | dict(owner_uuid=uuid.UUID(owner_uuid), schema_version=SCHEMA_VERSION)


async def initialize(ch: _CHClient, org: str, owner_uuid: str) -> None:
    target = await store.database_uuid(ch)
    if target == owner_uuid:
        raise domain.FeedInputError("record database must differ from the deployment database")
    async with fenced(_key(target)) as uncertain:
        found = {row["name"] for row in await store.objects(ch)}
        if found:
            if "feed_owner" not in found or found - set(store.TABLES + store.VIEWS):
                raise domain.FeedInputError("feed initialization requires an empty database")
        # The CREATE's comment claims ownership atomically across deployments;
        # an interrupted first insert remains resumable by that owner alone.
        tag = store.owner_tag(org, owner_uuid)
        uncertain(True)
        await store.claim_owner(ch, org, owner_uuid)
        if await store.owner_marker(ch) != tag:
            raise domain.FeedInputError("record belongs to another deployment or organization")
        if await store.owner(ch) is None:
            await ch.insert("feed_owner", [_owner_row(org, owner_uuid)])
        version = await require_owner(ch, org, owner_uuid)
        uncertain(False)
        for statement in store.statements()[1:]:
            uncertain(True)
            await ch.execute(statement)
            uncertain(False)
        if version != SCHEMA_VERSION:
            # An older record gains every table before the marker that requires them; an
            # older CLI refuses the record from then on.
            uncertain(True)
            await ch.insert("feed_owner", [_owner_row(org, owner_uuid)])
            uncertain(False)
            # The row's version is the record server's clock; after a rollback the older
            # row would still win, and Linear would refuse with no visible cause.
            if await require_owner(ch, org, owner_uuid) != SCHEMA_VERSION:
                raise domain.FeedInputError("record upgrade did not take; check its server clock")


def _metadata(repo: str, data: dict[str, Any]) -> tuple[int, bool]:
    name = data.get("full_name")
    ident = data.get("id")
    private = data.get("private")
    if not isinstance(name, str) or name.lower() != repo.lower() or not isinstance(private, bool):
        raise domain.FeedInputError("repository identity or visibility is unverifiable")
    return domain.positive_id(ident), private


async def _github_observe(repo: str, token: str) -> tuple[int, bool, str]:
    ident, private = _metadata(repo, await provider.metadata(repo, token))
    return ident, private, ""


async def _put(ch: _CHClient, row: dict[str, Any], purpose: str) -> None:
    rotated = resealed(purpose, row["token_enc"])
    if rotated is not None:
        row = row | {"token_enc": rotated}
    await store.put_repository(ch, row | {"revision": uuid.uuid4()})


async def _stored_provider(
    ch: _CHClient, org: str, repo: str, version: int, configured: bool
) -> str | None:
    # A repository configured without a marker predates feed_providers: GitHub.
    marker = await store.provider(ch, org, repo) if version >= 2 else None
    return marker or ("github" if configured else None)


async def _refuse_other_provider(
    ch: _CHClient, org: str, repo: str, version: int, configured: bool, spec: _Provider
) -> None:
    if await _stored_provider(ch, org, repo, version, configured) not in (None, spec.name):
        raise domain.FeedInputError("repository is configured for another provider")


async def configure(
    ch: _CHClient,
    *,
    org: str,
    owner_uuid: str,
    repo: str,
    token: str,
    allowed_repos: set[str],
    provider_name: str,
    open_repos: set[str],
    max_pages: int = 5,
    application: provider.Application | None = None,
) -> None:
    spec = _PROVIDERS.get(provider_name)
    if spec is None:
        raise domain.FeedInputError("unknown feed provider")
    mint = _minter(spec, application)
    repo = spec.validate(repo)
    registered = {name for name in allowed_repos if name.lower() == repo.lower()}
    if not registered:
        raise domain.FeedInputError("repository is outside the registered source allowlist")
    if len(registered) > 1:
        raise domain.FeedInputError("source allowlist must use one spelling per repository")
    repo = registered.pop()
    if spec.restricted_only and repo.lower() in {name.lower() for name in open_repos}:
        raise domain.FeedInputError("this provider's repositories need restricted namespaces")
    if not (token or mint) or not 2 <= max_pages <= 100:
        raise domain.FeedInputError(
            "a read-only token or an application key, and 2..100 max-pages, are required"
        )
    version = await require_owner(ch, org, owner_uuid)
    if version < 2 and spec.name != "github":
        raise domain.FeedInputError("record predates provider markers; rerun init")
    if mint and version < 3:
        # A build that reads only version 2 takes a row with no sealed token for a
        # revoked one and hides it.
        raise domain.FeedInputError("record predates application keys; rerun init")
    target = await store.database_uuid(ch)
    snapshot = await store.repository(ch, org, repo)
    await _refuse_other_provider(ch, org, repo, version, snapshot is not None, spec)
    if mint:
        # Nothing was read yet: a refused mint hides nothing.
        token = await mint(repo)
    try:
        proof = await _observe(ch, spec, repo, token)
    except (provider.FeedProviderError, domain.FeedInputError):
        if snapshot:
            await _hide(ch, snapshot, target, owner_uuid, spec.purpose)
        raise
    async with fenced(_key(target)) as uncertain:
        version = await require_owner(ch, org, owner_uuid)
        existing = await store.repository(ch, org, repo)
        # Another provider's repository, configured meanwhile, is refused untouched.
        await _refuse_other_provider(ch, org, repo, version, existing is not None, spec)
        if existing and existing["repository_id"] != proof.repository_id:
            await _invalidate(ch, existing, uncertain, spec.purpose)
            raise domain.FeedInputError("repository identity changed; use a separate record")
        if (existing is None) != (snapshot is None) or (
            existing and snapshot and str(existing["revision"]) != str(snapshot["revision"])
        ):
            if existing and _restricts(existing, proof):
                await _invalidate(ch, existing, uncertain, spec.purpose)
            raise domain.FeedInputError("feed changed while configuring; retry the turn")
        row = identity(org, spec.actor) | dict(
            repository=repo,
            repository_id=proof.repository_id,
            owner_uuid=uuid.UUID(owner_uuid),
            token_enc="" if mint else seal(spec.purpose, token),
            is_private=int(proof.private),
            available=1,
            visible_until=proof.observed + timedelta(seconds=VISIBILITY_TTL_S),
            cursors=existing["cursors"]
            if existing and (proof.private or not existing["is_private"])
            else "{}",
            max_pages=max_pages,
        )
        uncertain(True)
        if version >= 2:
            # The marker lands before the configuration that sync reads it for.
            await store.put_provider(
                ch, identity(org, spec.actor) | dict(repository=repo, provider=spec.name)
            )
        await _put(ch, row, spec.purpose)
        uncertain(False)


async def _hide(
    ch: _CHClient,
    row: dict[str, Any],
    target: str,
    owner_uuid: str,
    purpose: str,
    *,
    proof: _Observation | None = None,
) -> None:
    async with fenced(_key(target)) as uncertain:
        await require_owner(ch, row["org"], owner_uuid)
        current = await store.repository(ch, row["org"], row["repository"])
        if not current:
            return
        if str(current["revision"]) == str(row["revision"]) or _restricts(current, proof):
            await _invalidate(ch, current, uncertain, purpose)


async def _github_fetch(
    row: dict[str, Any], stream: str, state: Any, token: str, context: str
) -> domain.Scan:
    since = domain.timestamp(state) if state is not None else None
    repo = row["repository"]
    batch = await provider.pages(repo, token, stream, since, max_pages=row["max_pages"])
    records: dict[str, list[dict[str, Any]]] = {}
    for item in batch.items:
        if stream == "items":
            is_pr = "pull_request" in item
            data = (
                await provider.pull_request(repo, token, domain.positive_id(item.get("number")))
                if is_pr
                else item
            )
            record = domain.item_row(repo, data, is_pr=is_pr)
            table = "feed_prs" if is_pr else "feed_issues"
        else:
            record = domain.comment_row(repo, item, review=stream == "review_comments")
            table = "feed_comments"
        records.setdefault(table, []).append(record)
    cursor = domain.next_cursor(batch.items, complete=batch.complete, previous=since)
    return domain.Scan(
        len(batch.items), records, [], cursor.isoformat() if cursor is not None else None
    )


_PROVIDERS = {
    "github": _Provider(
        name="github",
        purpose=domain.SECRET_PURPOSE,
        actor=_GITHUB_ACTOR,
        streams=tuple(provider.STREAMS),
        restricted_only=False,
        validate=domain.repository,
        observe=_github_observe,
        fetch=_github_fetch,
        mint=provider.installation_token,
    ),
    "linear": _Provider(
        name="linear",
        purpose=linear_domain.SECRET_PURPOSE,
        actor="process:tracker-linear-feed",
        streams=linear_feed.STREAMS,
        restricted_only=True,
        validate=linear_domain.repository,
        observe=linear_feed.observe,
        fetch=linear_feed.fetch,
    ),
}


async def _publish(
    ch: _CHClient,
    spec: _Provider,
    row: dict[str, Any],
    owner_uuid: str,
    target: str,
    stream: str,
    scan: domain.Scan,
    proof: _Observation,
) -> bool:
    """Publish one stream's records and then its cursor; a None cursor keeps the stored one."""
    cursor = scan.cursor
    async with fenced(_key(target)) as uncertain:
        await require_owner(ch, row["org"], owner_uuid)
        current = await store.repository(ch, row["org"], row["repository"])
        if not current:
            return False
        if str(current["revision"]) != str(row["revision"]):
            if _restricts(current, proof):
                await _invalidate(ch, current, uncertain, spec.purpose)
            return False
        # A retracted item's stored comments are rewritten without text in bounded parts:
        # with more left, the cursor stays and the next turn repeats the scan, which skips
        # the comments already rewritten.
        stored, more = await store.item_comments(ch, row["org"], row["repository"], scan.retracted)
        if more:
            cursor = None
        # Reset before the first public write so an interrupted replay resumes.
        if current["is_private"] and not proof.private:
            current["cursors"] = "{}"
        current |= dict(
            is_private=int(proof.private),
            available=1,
            visible_until=proof.observed + timedelta(seconds=VISIBILITY_TTL_S),
        )
        uncertain(True)
        await _put(ch, current, spec.purpose)
        tables = dict(scan.records)
        if stored:
            blank = [comment | {"body": "", "author": ""} for comment in stored]
            tables["feed_comments"] = [*tables.get("feed_comments", []), *blank]
        for table, items in tables.items():
            # Readers can learn this table's part before repository metadata.
            stamped = [item | {"is_private": int(proof.private)} for item in items]
            await store.put_items(
                ch, table, stamped, identity(row["org"], spec.actor), row["repository"]
            )
        cursors = json.loads(current["cursors"])
        if cursor is not None:
            cursors[stream] = cursor
        await _put(ch, current | {"cursors": json.dumps(cursors, sort_keys=True)}, spec.purpose)
        uncertain(False)
        return True


def _minter(
    spec: _Provider, application: provider.Application | None
) -> Callable[[str], Awaitable[str]] | None:
    """What mints the application's token for a repository; None without an application."""
    if application is None:
        return None
    if spec.mint is None:
        raise domain.FeedInputError("an application key reads GitHub repositories only")
    return partial(spec.mint, application)


async def _scan(
    ch: _CHClient,
    spec: _Provider,
    row: dict[str, Any],
    stream: str,
    access: _Access,
    target: str,
    owner_uuid: str,
) -> tuple[_Observation, domain.Scan]:
    """Observe the repository, then scan one stream from its stored cursor."""
    proof = None
    try:
        while True:
            state = json.loads(row["cursors"]).get(stream)
            try:
                # The stored spelling is the allowlist's, the one configure checked.
                proof = await _observe(ch, spec, row["repository"], access.token)
                if proof.repository_id != row["repository_id"]:
                    raise domain.FeedInputError("repository identity changed")
                if row["is_private"] and not proof.private:
                    state = None
                scan = await spec.fetch(row, stream, state, access.token, proof.context)
                return proof, scan
            except provider.FeedTokenRefused:
                if access.renew is None:
                    raise
                # The refused token's observation publishes nothing: with the run's one
                # further token the stream is observed and scanned again from its cursor.
                # If the mint or that observation fails, the refused token's observation
                # still counts for hiding, as for any rejected scan.
                renew, access.renew = access.renew, None
                access.token = await renew()
    except (Exception, asyncio.CancelledError):  # rejected scans invalidate visibility
        await _hide(ch, row, target, owner_uuid, spec.purpose, proof=proof)
        raise


async def sync(
    ch: _CHClient,
    *,
    org: str,
    owner_uuid: str,
    repo: str,
    allowed_repos: set[str],
    application: provider.Application | None = None,
    say: Callable[[str], None] | None = None,
) -> dict[str, int]:
    if repo.lower() not in {name.lower() for name in allowed_repos}:
        raise domain.FeedInputError("repository is outside the registered source allowlist")
    await require_owner(ch, org, owner_uuid)
    # The row, then the version again: configure writes the marker before the row and a
    # version only rises, so a first configure landing now is not read as GitHub.
    first = await store.repository(ch, org, repo)
    if not first:
        raise domain.FeedInputError("repository feed is not configured")
    version = await require_owner(ch, org, owner_uuid)
    spec = _PROVIDERS.get(await _stored_provider(ch, org, repo, version, True) or "")
    if spec is None:
        raise domain.FeedInputError("repository names an unknown feed provider")
    mint = _minter(spec, application)
    repo = spec.validate(repo)
    target = await store.database_uuid(ch)
    counts: dict[str, int] = {}
    async with asyncio.timeout(TURN_TIMEOUT_S):
        access = _Access("")
        if mint:
            if first["token_enc"] and say:
                say("application key in use: the repository's sealed token is not read")
            # Nothing was read yet: a refused mint hides nothing.
            renew = partial(mint, first["repository"])
            access = _Access(await renew(), renew)
        for stream in spec.streams:
            row = await store.repository(ch, org, repo)
            if not row:
                raise domain.FeedInputError("repository feed is not configured")
            if not mint:
                if not row["token_enc"]:
                    # Configured for an application key: nothing was revoked or hidden.
                    raise domain.FeedInputError(
                        "repository has no sealed token; sync it with the application key"
                    )
                access = _Access(unseal(spec.purpose, row["token_enc"]))
                if not access.token:
                    await _hide(ch, row, target, owner_uuid, spec.purpose)
                    raise domain.FeedInputError("feed credential cannot be opened")
            proof, scan = await _scan(ch, spec, row, stream, access, target, owner_uuid)
            published = await _publish(
                ch,
                spec,
                row,
                owner_uuid,
                target,
                stream,
                scan,
                proof,
            )
            if not published:
                raise domain.FeedInputError("feed changed while fetching; retry the turn")
            counts[stream] = scan.rows_read
    return counts
