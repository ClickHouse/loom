"""An access mirror whose copy rows carry their documents' access sets, as a sync turn
leaves it, for the cases of a mirror search read over a reader's access-set key ranges
(`server/core/vectors/index/access_sets.py`): people with a verified email and a viewer
grant (`people`, `person`), a mirrored source with its mirror and a current listing
(`registered`), and the copy rows of documents moved into their sets, the sets counted
(`stamp`). The caller holds a connected `get_client()`."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from server.core.datetimes import naive_utc_now
from server.knowledge.domain.access_list import AccessList, to_json
from tests.integration._resources import grant_rows, register_rows


def email(name: str) -> str:
    return f"{name}@example.com"


def access(names: Sequence[str]) -> str:
    """The stored access list that names each of `names` by their email."""
    return to_json(AccessList(emails=tuple(email(n) for n in names)))


async def people(org: str, namespace: str, names: Sequence[str]) -> None:
    """Each of `names` a person of `org` with a verified email (`email`) and a viewer
    grant on `namespace`."""
    from server.core.ch import get_client

    now = naive_utc_now()
    account = {"org": org, "password_hash": "", "description": "", "tags": [], "active": True}
    account |= {"visibility": "private", "created_at": now, "updated_at": now}
    homes = [
        {**account, "namespace": f"home-{n}", "owner_email": n, "contact_email": email(n)}
        for n in names
    ]
    await register_rows(get_client(), homes)
    granted = {"status": "active", "granted_at": now, "granted_by": "ops", "revoked_at": None}
    await grant_rows(
        get_client(),
        [
            {"org": org, "namespace": namespace, "subject": n, "role": "viewer", "version": 1}
            | granted
            for n in names
        ],
    )


def person(mint: Callable[..., str], org: str, namespace: str, name: str) -> str:
    """A signed-in session of the person `name`, a viewer of `namespace`."""
    return mint(
        org=org,
        namespaces=[namespace],
        roles=["viewer"],
        subject=name,
        is_service_account=False,
        first_party=True,
        session_id=uuid.uuid4().hex,
    )


@dataclass(frozen=True)
class Mirror:
    org: str
    namespace: str
    mirror: str
    source: str

    @property
    def tag(self) -> str:
        return "source-id:" + self.source

    def uri(self, public: str) -> str:
        """Where the copy of the document readers name `public` is stored."""
        return f"{public}#{self.source}"


async def registered(org: str, namespace: str, name: str = "drive") -> Mirror:
    """The active mirrored source `name` of `namespace`, its mirror and a listing of now."""
    from server.core.naming import new_mirror_name
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import mirror_latch, mirrors, sources

    m = Mirror(org, namespace, new_mirror_name(), str(uuid.uuid4()))
    now = datetime.now(UTC).replace(microsecond=0)
    await sources.insert_source(
        KnowledgeSource(
            org=org,
            namespace=namespace,
            name=name,
            kind="gdrive",
            source_id=m.source,
            created_at=now,
            items=[{"type": "file", "id": "synthetic-file"}],
            access="mirrored",
            active=True,
        )
    )
    # A mirror is registered only once the latch is set.
    await mirror_latch.ensure()
    await mirrors.add_mirror(org, namespace, m.mirror)
    await mirrors.record_listing(org, m.mirror, m.source, name, now)
    return m


async def stamp(m: Mirror, sets: Mapping[str, tuple[int, Sequence[str]]]) -> None:
    """Each stored address of `sets` moved out of set 0 into its (set id, keys), every
    version of it, the set rows written first, and the mirror's sets counted, as a sync
    turn's audit and count leave them."""
    from server.embedding import get_embedder
    from server.knowledge.store import access_sets as store

    await store.ensure(m.org, m.mirror, {set_id: keys for set_id, keys in sets.values()})
    every = 2**64 - 1
    moves = {uri: store.Move({0}, set_id, every) for uri, (set_id, _keys) in sets.items()}
    await store.restamp(m.org, m.mirror, moves)
    await store.refresh(m.org, m.mirror, model=get_embedder().model_name)
