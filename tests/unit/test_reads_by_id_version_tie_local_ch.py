"""A read by id over a namespace and its derived shadow answers the namespace's own row
where both hold the id at one version, on clickhouse-local against the production tables:
the key of an id in the history and a declared list's heads. A newer row under either name
answers before an older one. `test_memory_live_versions_sql.py` holds the case of the
newest live versions."""

from __future__ import annotations

import uuid

import pytest

from server.core import label_scope, naming
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.store import declassify, past_time
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG, TARGET, LABEL_SET = "o", "n", 7
SHADOW = naming.shadow_of(TARGET)
# `TIED`: both names hold it at one version. `AHEAD`: the shadow holds the newer version.
TIED, AHEAD = (str(uuid.UUID(int=i)) for i in (1, 2))
# Each id under a key of its own: the table keeps one row a key.
_KEY = {TIED: "tied", AHEAD: "ahead"}
_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_id, memory_type, value,"
    " status, version, label_set_id"
)


def _values(mid: str, namespace: str, version: int) -> str:
    """One version of the id as SQL values: the namespace's own row under agent `a`, its
    shadow's under agent `b` with the label set the reader reads."""
    own = namespace == TARGET
    agent = "a" if own else "b"
    return (
        f"('{ORG}', '{namespace}', '{agent}', '-', '-', '{_KEY[mid]}', '{mid}', 'fact', 'v',"
        f" 'active', {version}, {0 if own else LABEL_SET})"
    )


_SHADOW_ROWS = [_values(TIED, SHADOW, 3), _values(AHEAD, SHADOW, 5)]
_OWN_ROWS = [_values(TIED, TARGET, 3), _values(AHEAD, TARGET, 4)]


@pytest.fixture(scope="module", params=["shadow first", "namespace first"])
def db(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> KeptCH:
    """The rows of each name in an insert of their own, in either order, so the two rows of
    an id sit in two parts; the history holds the same versions."""
    kept = KeptCH(tmp_path_factory.mktemp("version-tie"), ddl("memory"), ddl("memory_versions"))
    names = [_SHADOW_ROWS, _OWN_ROWS]
    for rows in names if request.param == "shadow first" else names[::-1]:
        for table in ("loom.memory", "loom.memory_versions"):
            kept.create(f"INSERT INTO {table} ({_COLUMNS}) VALUES {', '.join(rows)}")
    return kept


@pytest.fixture(autouse=True)
def _reader(monkeypatch: pytest.MonkeyPatch) -> None:
    """The request reads the namespace and the shadow's label set."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=(TARGET,), org=ORG, shadows={SHADOW: (LABEL_SET,)})

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr("server.core.pg.enabled", lambda: False)


async def test_the_key_of_an_id_is_the_namespaces_own(db: KeptCH) -> None:
    """Fails when the history's versions of an id under the two names are ordered by
    version alone: with the shadow's rows stored after the namespace's, the shadow's key
    answers for `TIED`."""
    keys = [
        await past_time.key_of_id(
            ORG,
            TARGET,
            mid,
            scope=WHOLE_NAMESPACE,
            ch=db,  # type: ignore[arg-type]
        )
        for mid in (TIED, AHEAD)
    ]
    assert keys == [("a", "-", "-", "tied"), ("b", "-", "-", "ahead")]


async def test_a_declared_lists_head_is_the_targets_own(
    db: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the rows of an id under the two names are ordered by version alone: with
    the shadow's rows stored after the target's, the shadow's row is listed for `TIED`."""
    monkeypatch.setattr(declassify.ch, "get_client", lambda: db)
    heads = await declassify.write_heads(ORG, TARGET, memory_ids={TIED, AHEAD}, uris=set())
    assert {mid: (head.namespace, head.version) for mid, head in heads.items()} == {
        TIED: (TARGET, 3),
        AHEAD: (SHADOW, 5),
    }
