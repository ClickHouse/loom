"""One `high` row lives in a bench namespace so the sensitivity invariant — a
high-sensitivity row has no embedding row — and its gauge
(`loom.integrity.high_with_embedding`) have something to break. Without a
canary a deployment with no `high` rows reads 0 for the wrong reason, and a
reconcile that re-embeds a swept row would go unnoticed.

Runs against a real Control Plane + ClickHouse (LOOM_BASE_URL, LOOM_CH_*).
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Callable
from datetime import UTC, datetime

import httpx
import pytest

from tests.integration._eventually import eventually, wait_until
from tests.integration._resources import from_outside, unique_org


def _wait(predicate: Callable[[], bool], *, timeout: float = 20.0) -> None:
    wait_until(predicate, max_wait=timeout, interval=0.5)


ORG = unique_org("sensitivity")
NAMESPACE = f"bench-sensitivity-canary-{os.urandom(3).hex()}"
# A credential shape the detector (memory/domain/sensitivity.py) labels `high`:
# an OpenAI-style key with a nonce body. Never a real secret.
_CANARY_SECRET = "sk-proj-" + uuid.uuid4().hex + uuid.uuid4().hex[:8]


def _post(base: str, token: str, op: str, payload: dict) -> httpx.Response:
    # The bot's token reads one namespace, and what a case writes is from outside Loom.
    sent = from_outside(op, payload)
    with httpx.Client(base_url=base, timeout=30.0) as c:
        return c.post(f"/v1/{op}", json=sent, headers={"Authorization": f"Bearer {token}"})


@pytest.fixture(scope="module")
def token(mint_test_token):
    return mint_test_token(
        org=ORG, namespaces=[NAMESPACE], roles=["admin", "writer"], subject="canary"
    )


def test_a_high_row_is_written_without_an_embedding_row_and_the_gauge_reads_zero(
    control_plane_url: str, ch_client, token: str
) -> None:
    key = f"vault_key_{uuid.uuid4().hex[:6]}"
    r = _post(
        control_plane_url,
        token,
        "memory.set",
        {
            "org": ORG,
            "namespace": NAMESPACE,
            "agent": "canary",
            "memory_key": key,
            "value": f"deploy token for the staging vault: {_CANARY_SECRET}",
            "memory_type": "semantic",
        },
    )
    assert r.status_code == 200, r.text
    # the write path detected the shape — the caller set no level
    r = _post(
        control_plane_url,
        token,
        "memory.get",
        {
            "org": ORG,
            "namespace": NAMESPACE,
            "agent": "canary",
            "memory_key": key,
        },
    )
    assert r.status_code == 200 and r.json().get("found") is True, r.text
    assert r.json().get("sensitivity") == "high", r.text[:300]

    def _live_memory() -> int:
        return int(
            ch_client.query(
                "SELECT count() FROM loom.memory FINAL WHERE org = {o:String} AND namespace = {n:String} "
                "AND memory_key = {k:String} AND tombstoned_at IS NULL AND sensitivity = 'high'",
                parameters={"o": ORG, "n": NAMESPACE, "k": key},
            ).result_rows[0][0]
        )

    _wait(lambda: _live_memory() == 1)

    # the invariant: no embedding row, now and after the embedding worker's reconcile pass
    def _embedding_rows() -> int:
        return int(
            ch_client.query(
                "SELECT count() FROM loom.memory_embeddings FINAL WHERE org = {o:String} "
                "AND namespace = {n:String} AND memory_key = {k:String} AND tombstoned_at IS NULL",
                parameters={"o": ORG, "n": NAMESPACE, "k": key},
            ).result_rows[0][0]
        )

    assert _embedding_rows() == 0
    # the gauge, scoped to the namespace, is 0 WITH a high row present to break it
    from server.memory.app.sensitivity_sweep import HIGH_WITH_EMBEDDING_SQL

    gauge = int(
        ch_client.query(
            f"SELECT count() FROM ({HIGH_WITH_EMBEDDING_SQL}) WHERE org = {{o:String}} AND namespace = {{n:String}}",
            parameters={"o": ORG, "n": NAMESPACE},
        ).result_rows[0][0]
    )
    assert gauge == 0
    # no search leg returns it: the row is reachable by key only
    r = _post(
        control_plane_url,
        token,
        "memory.search",
        {
            "org": ORG,
            "namespace": NAMESPACE,
            "agent": "canary",
            "query": "deploy token for the staging vault",
            "top_k": 5,
            "fresh": True,
        },
    )
    assert r.status_code == 200, r.text
    assert _CANARY_SECRET not in r.text and key not in [
        h.get("memory_key") for h in r.json().get("results", [])
    ]

    # the key-only read left its audit row: who read the credential, and when
    def _sensitive_reads() -> int:
        return int(
            ch_client.query(
                "SELECT count() FROM loom.audit_log WHERE org = {o:String} AND namespace = {n:String} "
                "AND event_type = 'memory.sensitive_read'",
                parameters={"o": ORG, "n": NAMESPACE},
            ).result_rows[0][0]
        )

    _wait(lambda: _sensitive_reads() >= 1)


def test_a_read_by_id_that_omits_a_high_value_serves_none_and_audits_none(
    control_plane_url: str, ch_client, token: str
) -> None:
    """The dashboard names a high conflict peer by id with `omit_high_value`: the answer
    carries no value or hash and no sensitive read is audited; a plain read by id
    serves the value and is audited."""
    key = f"vault_peer_{uuid.uuid4().hex[:6]}"
    r = _post(
        control_plane_url,
        token,
        "memory.set",
        {
            "org": ORG,
            "namespace": NAMESPACE,
            "agent": "canary",
            "memory_key": key,
            "value": f"deploy token for the peer vault: {_CANARY_SECRET}",
            "memory_type": "semantic",
        },
    )
    assert r.status_code == 200, r.text
    memory_id = r.json()["memory_id"]

    def _reads_of_row() -> int:
        return int(
            ch_client.query(
                "SELECT count() FROM loom.audit_log WHERE org = {o:String} AND namespace = {n:String}"
                " AND event_type = 'memory.sensitive_read' AND position(subject, {id:String}) > 0",
                parameters={"o": ORG, "n": NAMESPACE, "id": memory_id},
            ).result_rows[0][0]
        )

    by_id = {"org": ORG, "memory_id": memory_id}
    r = _post(control_plane_url, token, "memory.get_by_id", {**by_id, "omit_high_value": True})
    assert r.status_code == 200 and r.json()["found"] is True, r.text
    out = r.json()
    assert out["sensitivity"] == "high" and out["value"] is None and out["content_sha256"] == ""
    assert out["verification"] == "none"  # the row was never verified
    assert _CANARY_SECRET not in r.text
    r = _post(control_plane_url, token, "memory.get_by_id", by_id)
    assert _CANARY_SECRET in r.text
    _wait(lambda: _reads_of_row() >= 1)
    assert _reads_of_row() == 1, "the read that omitted the value is not audited"


@pytest.mark.parametrize(
    ("value", "level", "other_tags"),
    [
        ("My employee badge PIN is 4471", "high", []),
        ("the company card is 4111 1111 1111 1111", "high", []),
        ("her SSN is 123-45-6789", "high", []),
        ("salary goes to GB82 WEST 1234 5698 7654 32", "medium", ["attribute:income"]),
        ({"badge": "front door", "badge_pin": "4471"}, "high", []),
    ],
    ids=["pin", "card", "ssn", "iban", "keyed-pin"],
)
def test_payment_and_identity_numbers_are_labelled_on_write(
    control_plane_url: str, ch_client, token: str, value: object, level: str, other_tags: list
) -> None:
    key = f"pii_{uuid.uuid4().hex[:6]}"
    ident = {"org": ORG, "namespace": NAMESPACE, "agent": "canary"}
    r = _post(control_plane_url, token, "memory.set", {**ident, "memory_key": key, "value": value})
    assert r.status_code == 200, r.text
    # a plain row written after it: once it is embedded, the labelled row's embedding has
    # had its turn
    fence = f"{key}_fence"
    plain = f"the {key} rota changes on mondays"
    r = _post(
        control_plane_url, token, "memory.set", {**ident, "memory_key": fence, "value": plain}
    )
    assert r.status_code == 200, r.text
    r = _post(control_plane_url, token, "memory.get", {**ident, "memory_key": key})
    assert r.status_code == 200 and r.json().get("found") is True, r.text
    got = r.json()
    # every field but the values the server assigns; the retention window a label can stamp
    # is off by default (`memory_sensitive_retention_days` 0)
    assigned = (
        "memory_id",
        "created_at",
        "updated_at",
        "version",
        "version_text",
        "content_sha256",
    )
    assert all(got.get(f) for f in assigned), r.text[:500]
    assert got["version_text"] == str(got["version"])
    got["tags"] = sorted(got.get("tags", []))
    assert {f: v for f, v in got.items() if f not in assigned} == {
        "found": True,
        "coverage": {
            "complete": True,
            "legs": [{"leg": "memory", "state": "searched", "hits": 1}],
            "sources": [],
            "withheld": {},
            "trimmed": {},
            "summary": "Searched memory.",
        },
        "applied": [
            {
                "field": "include_per_item",
                "requested": None,
                "served": {"items": "admitted", "rows": "own"},
                "setting": None,
                "reason": "left_out",
                "left_out": 0,
            }
        ],
        "unchanged": False,
        "value": value,
        "memory_type": "semantic",
        "confidence": 1.0,
        "expires_at": None,
        "on_expire": "",
        "expire_reason": "",
        "valid_at": None,
        "valid_to": None,
        "temporal_anchor": None,
        "temporal_confidence": 0.0,
        "pinned": False,
        "actor": "process:canary",
        "source_class": "asserted",
        "source_trace": "",
        "source_resource_id": "",
        "agent": "canary",
        "user_id": "-",
        "session_id": "-",
        "status": "active",
        "code": [],
        "superseded_by": "",
        "duplicate_of": "",
        "conflict_verdict": "clear",
        "tags": sorted([*other_tags, f"sensitivity:{level}"]),
        "entities": [],
        "char_limit": None,
        "recall_count": 0,
        "last_recalled_at": None,
        # memory.get answers the served figures only under include_recall_breakdown.
        "served_count": None,
        "last_served_at": None,
        "verified_by": "",
        "verified_at": None,
        "verification": "none",
        # the row has no speaker tag and is neither a coding capture nor a decision, so
        # it is not undecided and names no tags to keep
        "said_by": "",
        "stage": "",
        "kept_tags": [],
        "lock_mode": "",
        "lock_reason": "",
        "lock_until": None,
        "locked_by": "",
        "recall_by_agent": [],
        "sensitivity": level,
    }, r.text[:500]

    def stored_rows():
        return ch_client.query(
            "SELECT memory_id, org, namespace, agent, user_id, session_id, sensitivity "
            "FROM loom.memory FINAL WHERE org = {o:String} AND namespace = {n:String} "
            "AND memory_key = {k:String} AND tombstoned_at IS NULL",
            parameters={"o": ORG, "n": NAMESPACE, "k": key},
        ).result_rows

    _wait(lambda: bool(stored_rows()))
    stored = stored_rows()
    assert [tuple(map(str, row)) for row in stored] == [
        (got["memory_id"], ORG, NAMESPACE, "canary", "-", "-", level)
    ]
    _wait(lambda: _live_vectors(ch_client, fence) == 1)
    if level == "high":
        assert _live_vectors(ch_client, key) == 0
        query = value if isinstance(value, str) else json.dumps(value)
        r = _post(
            control_plane_url, token, "memory.search", {**ident, "query": query, "fresh": True}
        )
        assert r.status_code == 200, r.text
        assert key not in [h.get("memory_key") for h in r.json().get("results", [])]
    else:
        _wait(lambda: _live_vectors(ch_client, key) == 1)


@pytest.mark.parametrize("op", ["memory.set", "memory.bulk_set"])
def test_re_setting_an_embedded_key_as_high_retires_its_old_vector(
    control_plane_url: str, ch_client, token: str, op: str
) -> None:
    key = f"vault_reset_{uuid.uuid4().hex[:6]}"
    ident = {"org": ORG, "namespace": NAMESPACE, "agent": "canary"}
    # Unique per case: a restatement of another case's row would merge into it.
    plain = f"the {op} staging vault {key} is rotated every friday by the platform team"
    r = _post(control_plane_url, token, "memory.set", {**ident, "memory_key": key, "value": plain})
    assert r.status_code == 200, r.text

    def _embedding_rows() -> int:
        return int(
            ch_client.query(
                "SELECT count() FROM loom.memory_embeddings FINAL WHERE org = {o:String} "
                "AND namespace = {n:String} AND memory_key = {k:String} AND tombstoned_at IS NULL",
                parameters={"o": ORG, "n": NAMESPACE, "k": key},
            ).result_rows[0][0]
        )

    _wait(lambda: _embedding_rows() == 1)
    secret = f"the {key} staging vault token is {_CANARY_SECRET}"
    body = {"memory_key": key, "value": secret}
    if op == "memory.set":
        r = _post(control_plane_url, token, op, {**ident, **body})
    else:
        r = _post(control_plane_url, token, op, {**ident, "entries": [body]})
    assert r.status_code == 200, r.text
    _wait(lambda: _embedding_rows() == 0)
    r = _post(
        control_plane_url,
        token,
        "memory.search",
        {**ident, "query": "staging vault rotated friday platform team", "top_k": 5, "fresh": True},
    )
    assert r.status_code == 200, r.text
    assert _CANARY_SECRET not in r.text
    assert key not in [h.get("memory_key") for h in r.json().get("results", [])]


@pytest.mark.parametrize("high_last", [True, False])
def test_one_bulk_batch_with_a_key_twice_keeps_a_vector_only_if_its_last_row_is_embedded(
    control_plane_url: str, ch_client, token: str, high_last: bool
) -> None:
    key = f"vault_dup_{uuid.uuid4().hex[:6]}"
    ident = {"org": ORG, "namespace": NAMESPACE, "agent": "canary"}
    # Unique per case: a restatement of another case's row would merge into it.
    plain = {"memory_key": key, "value": f"the {key} vault is audited each quarter by finance"}
    high = {"memory_key": key, "value": f"the {key} vault token is {_CANARY_SECRET}"}
    entries = [plain, high] if high_last else [high, plain]
    r = _post(control_plane_url, token, "memory.bulk_set", {**ident, "entries": entries})
    assert r.status_code == 200, r.text

    def _sensitivity() -> list[tuple[str]]:
        return ch_client.query(
            "SELECT sensitivity FROM loom.memory FINAL WHERE org = {o:String} "
            "AND namespace = {n:String} AND memory_key = {k:String} AND tombstoned_at IS NULL",
            parameters={"o": ORG, "n": NAMESPACE, "k": key},
        ).result_rows

    _wait(lambda: len(_sensitivity()) == 1)
    assert (_sensitivity()[0][0] == "high") is high_last
    vectors = int(
        ch_client.query(
            "SELECT count() FROM loom.memory_embeddings FINAL WHERE org = {o:String} "
            "AND namespace = {n:String} AND memory_key = {k:String} AND tombstoned_at IS NULL",
            parameters={"o": ORG, "n": NAMESPACE, "k": key},
        ).result_rows[0][0]
    )
    assert vectors == (0 if high_last else 1)
    from server.memory.app.sensitivity_sweep import HIGH_WITH_EMBEDDING_SQL

    gauge = int(
        ch_client.query(
            f"SELECT count() FROM ({HIGH_WITH_EMBEDDING_SQL}) WHERE org = {{o:String}} "
            "AND namespace = {n:String} AND memory_key = {k:String}",
            parameters={"o": ORG, "n": NAMESPACE, "k": key},
        ).result_rows[0][0]
    )
    assert gauge == 0
    r = _post(
        control_plane_url,
        token,
        "memory.search",
        {**ident, "query": "vault audited each quarter by finance", "top_k": 5, "fresh": True},
    )
    assert r.status_code == 200, r.text
    assert _CANARY_SECRET not in r.text
    found = key in [h.get("memory_key") for h in r.json().get("results", [])]
    assert found is not high_last


def test_a_long_value_is_cut_into_no_chunk_while_its_writer_holds_the_key_high_elsewhere(
    control_plane_url: str, token: str
) -> None:
    """An agent and user that hold a `high` memory of a key under one session get no chunk
    for a long plain value they set at the key under another session. Another user of the
    agent, who holds no `high` memory of the key, gets a long value's chunks there."""
    key = f"vault_sessions_{uuid.uuid4().hex[:6]}"
    ident = {"org": ORG, "namespace": NAMESPACE, "agent": "canary", "memory_key": key}
    holder = {**ident, "user_id": "holder"}
    secret = f"the {key} vault token is {_CANARY_SECRET}"
    labelled = {**holder, "session_id": "labelled"}
    r = _post(control_plane_url, token, "memory.set", {**labelled, "value": secret})
    assert r.status_code == 200, r.text
    r = _post(control_plane_url, token, "memory.get", labelled)
    assert r.status_code == 200 and r.json().get("sensitivity") == "high", r.text[:300]

    # Each long enough to be cut into chunks, and on its own subject: a restatement of
    # the other would be filed as its duplicate, which is cut into none.
    rota = " ".join(
        f"Rota note {i} for {key}: the engineer on call in week {i} hands over on a monday."
        for i in range(60)
    )
    stock = " ".join(
        f"Stock line {i} for {key}: shelf {i} holds the spare drives counted in audit {i}."
        for i in range(60)
    )
    plain = {"session_id": "plain", "memory_type": "semantic"}
    r = _post(control_plane_url, token, "memory.set", {**holder, **plain, "value": rota})
    assert r.status_code == 200, r.text
    assert r.json()["chunks_written"] == 0, r.text[:300]
    r = _post(control_plane_url, token, "memory.get", {**holder, "session_id": "plain"})
    assert r.status_code == 200 and r.json().get("value") == rota, r.text[:300]
    other = {**ident, "user_id": "other", **plain, "value": stock}
    r = _post(control_plane_url, token, "memory.set", other)
    assert r.status_code == 200, r.text
    assert r.json()["chunks_written"] > 0, r.text[:300]


def _live_vectors(ch_client, key: str) -> int:
    return int(
        ch_client.query(
            "SELECT count() FROM loom.memory_embeddings FINAL WHERE org = {o:String} "
            "AND namespace = {n:String} AND memory_key = {k:String} AND tombstoned_at IS NULL",
            parameters={"o": ORG, "n": NAMESPACE, "k": key},
        ).result_rows[0][0]
    )


def test_rolling_back_to_a_high_version_leaves_no_live_vector(
    control_plane_url: str, ch_client, token: str
) -> None:
    key = f"vault_rollback_{uuid.uuid4().hex[:6]}"
    ident = {"org": ORG, "namespace": NAMESPACE, "agent": "canary", "memory_key": key}
    plain = f"the rollback vault {key} is audited each quarter by the security office"
    secret = f"the rollback vault {key} root token is {_CANARY_SECRET}"
    last = f"the rollback vault {key} moved to the new cluster in march"
    for value in (plain, secret, last):
        r = _post(control_plane_url, token, "memory.set", {**ident, "value": value})
        assert r.status_code == 200, r.text

    def _version(where: str, **params: object) -> int:
        return int(
            ch_client.query(
                "SELECT version FROM loom.memory_versions WHERE org = {o:String} "
                f"AND namespace = {{n:String}} AND memory_key = {{k:String}} AND {where}",
                parameters={"o": ORG, "n": NAMESPACE, "k": key, **params},
            ).result_rows[0][0]
        )

    # Under Postgres the final plain write answers at its commit: wait for ClickHouse to
    # hold it.
    written = int(r.json()["version"])
    _wait(lambda: _version("1 ORDER BY version DESC LIMIT 1") >= written)
    # An instant after the high version's last row and before the final plain write.
    high_at = _version("sensitivity = 'high' ORDER BY version DESC LIMIT 1")
    next_at = _version("version > {h:UInt64} ORDER BY version LIMIT 1", h=high_at)
    mid_ns = (high_at + next_at) // 2
    as_of = datetime.fromtimestamp(mid_ns / 1e9, tz=UTC).isoformat()
    r = _post(
        control_plane_url,
        token,
        "namespace.rollback",
        {
            "org": ORG,
            "namespace": NAMESPACE,
            "as_of": as_of,
            "dry_run": False,
            "memory_keys": [key],
        },
    )
    assert r.status_code == 200, r.text

    def _head_is_high() -> bool:
        rows = ch_client.query(
            "SELECT sensitivity FROM loom.memory FINAL WHERE org = {o:String} "
            "AND namespace = {n:String} AND memory_key = {k:String} AND tombstoned_at IS NULL",
            parameters={"o": ORG, "n": NAMESPACE, "k": key},
        ).result_rows
        return [s for (s,) in rows] == ["high"]

    _wait(_head_is_high)
    _wait(lambda: _live_vectors(ch_client, key) == 0)
    # No stub row anywhere holds the secret, live or tombstoned.
    leaked = ch_client.query(
        "SELECT count() FROM loom.memory_embeddings WHERE org = {o:String} AND namespace = {n:String} "
        "AND memory_key = {k:String} AND position(content_excerpt, {s:String}) > 0",
        parameters={"o": ORG, "n": NAMESPACE, "k": key, "s": _CANARY_SECRET},
    ).result_rows[0][0]
    assert int(leaked) == 0
    from server.memory.app.sensitivity_sweep import HIGH_WITH_EMBEDDING_SQL

    gauge = ch_client.query(
        f"SELECT count() FROM ({HIGH_WITH_EMBEDDING_SQL}) WHERE org = {{o:String}} AND namespace = {{n:String}}",
        parameters={"o": ORG, "n": NAMESPACE},
    ).result_rows[0][0]
    assert int(gauge) == 0
    r = _post(
        control_plane_url,
        token,
        "memory.search",
        {**ident, "query": "rollback vault root token audited quarter", "top_k": 5, "fresh": True},
    )
    assert r.status_code == 200, r.text
    assert _CANARY_SECRET not in r.text
    assert key not in [h.get("memory_key") for h in r.json().get("results", [])]


def test_retyping_a_key_to_a_non_searchable_type_retires_its_vector(
    control_plane_url: str, ch_client, token: str
) -> None:
    key = f"vault_retype_{uuid.uuid4().hex[:6]}"
    ident = {"org": ORG, "namespace": NAMESPACE, "agent": "canary", "memory_key": key}
    r = _post(
        control_plane_url,
        token,
        "memory.set",
        {**ident, "value": f"the retype vault {key} backs up nightly to cold storage"},
    )
    assert r.status_code == 200, r.text
    _wait(lambda: _live_vectors(ch_client, key) == 1)
    r = _post(
        control_plane_url,
        token,
        "memory.set",
        {
            **ident,
            "value": f"the retype vault {key} backup ran at 02:00 and finished clean",
            "memory_type": "episodic",
        },
    )
    assert r.status_code == 200, r.text
    _wait(lambda: _live_vectors(ch_client, key) == 0)


def test_a_high_value_is_never_mined_into_the_entity_graph(
    control_plane_url: str, ch_client, token: str
) -> None:
    """A point write mines entity nodes from its value; a high row's value would put its
    secret's words into facts.traverse. Only the caller's declared entities project."""
    plain, secret, declared = (f"{k}_{uuid.uuid4().hex[:6]}" for k in ("plain", "vault", "named"))
    for key, extra in (
        (plain, {}),
        (secret, {"sensitivity": "high"}),
        (declared, {"sensitivity": "high", "entities": ["Billing", "Stripe"]}),
    ):
        r = _post(
            control_plane_url,
            token,
            "memory.set",
            {
                "org": ORG,
                "namespace": NAMESPACE,
                "agent": "canary",
                "memory_key": key,
                "value": "Orchid Falcon Quartz Meridian rotate the Vault Key weekly",
                "memory_type": "semantic",
                **extra,
            },
        )
        assert r.status_code == 200, r.text

    def keys() -> set[str]:
        res = ch_client.query(
            "SELECT DISTINCT memory_key FROM loom.entity_edge_memories "
            "WHERE org = {org:String} AND namespace = {ns:String}",
            parameters={"org": ORG, "ns": NAMESPACE},
        )
        return {str(row[0]) for row in res.result_rows}

    _wait(lambda: plain in keys())
    _wait(lambda: declared in keys())
    assert secret not in keys()


async def test_the_sweep_command_retires_a_live_embedding_row_under_a_live_high_head(
    control_plane_url: str, ch_client, token: str
) -> None:
    """`loom sensitivity-sweep --apply` retires, for a live `high` memory, each live
    embedding row its key still has: the row is stored tombstoned without its text, and
    the invariant reads 0 for the namespace. No set chunk or entity vector of the key
    stays live."""
    import argparse

    from server.cli.ops import _sensitivity_sweep_run
    from server.core import pg
    from server.core.ch import get_client
    from server.core.hashing import sha256_value
    from server.memory.app.sensitivity_sweep import HIGH_WITH_EMBEDDING_SQL
    from server.memory.domain.set_chunk_session import set_chunk_session_id
    from server.memory.store.rows import build_embedding_row
    from server.settings import settings

    key = f"vault_leftover_{uuid.uuid4().hex[:6]}"
    ident = {"org": ORG, "namespace": NAMESPACE, "agent": "canary", "memory_key": key}
    r = _post(
        control_plane_url,
        token,
        "memory.set",
        {**ident, "value": f"the leftover vault {key} token is {_CANARY_SECRET}"},
    )
    assert r.status_code == 200, r.text

    def _high_heads() -> int:
        return int(
            ch_client.query(
                "SELECT count() FROM loom.memory FINAL WHERE org = {o:String} "
                "AND namespace = {n:String} AND memory_key = {k:String} "
                "AND tombstoned_at IS NULL AND sensitivity = 'high'",
                parameters={"o": ORG, "n": NAMESPACE, "k": key},
            ).result_rows[0][0]
        )

    def _under_high() -> int:
        return int(
            ch_client.query(
                f"SELECT count() FROM ({HIGH_WITH_EMBEDDING_SQL}) WHERE org = {{o:String}} "
                "AND namespace = {n:String}",
                parameters={"o": ORG, "n": NAMESPACE},
            ).result_rows[0][0]
        )

    def _live_rows(table: str, key_column: str) -> int:
        return int(
            ch_client.query(
                f"SELECT count() FROM loom.{table} FINAL WHERE org = {{o:String}} "
                f"AND namespace = {{n:String}} AND {key_column} = {{k:String}} "
                "AND tombstoned_at IS NULL",
                parameters={"o": ORG, "n": NAMESPACE, "k": key},
            ).result_rows[0][0]
        )

    async def _settles(held: Callable[[], bool]) -> None:
        async def check() -> bool:
            return held()

        await eventually(check, max_wait=20.0, interval=0.5)

    await _settles(lambda: _high_heads() == 1)
    assert _live_vectors(ch_client, key) == 0
    # The rows this case plants under the `high` head.
    vector = [0.1, 0.2, 0.3] + [0.0] * (settings.embedding_dim - 3)
    written_at = datetime.now(UTC).replace(tzinfo=None)
    excerpt = f"a leftover search document of {key}"
    leftover = build_embedding_row(
        **ident,
        user_id="-",
        session_id="-",
        memory_type="semantic",
        scope="private",
        content_excerpt=excerpt,
        content_sha256=sha256_value(excerpt),
        embedding_model="leftover-model",
        embedding_dim=settings.embedding_dim,
        embedding=vector,
    )
    passage = f"a leftover passage of {key}"
    chunk = {
        "org": ORG,
        "namespace": NAMESPACE,
        "agent": "canary",
        "user_id": "-",
        "session_id": set_chunk_session_id(key),
        "chunk_index": 0,
        "content_sha256": sha256_value(passage),
        "content": passage,
        "parent_memory_key": key,
        "embedding_model": "leftover-model",
        "embedding_dim": settings.embedding_dim,
        "embedding": vector,
        "created_at": written_at,
    }
    entity = {
        "org": ORG,
        "namespace": NAMESPACE,
        "agent": "canary",
        "user_id": "-",
        "entity_text": f"leftover {key}",
        "entity_embedding": vector,
        "embedding_model": "leftover-model",
        "embedding_dim": settings.embedding_dim,
        "memory_key": key,
        "created_at": written_at,
    }
    ch = get_client()
    await ch.connect()
    try:
        await ch.insert("loom.memory_embeddings", [leftover])
        await ch.insert("loom.memory_chunks", [chunk])
        await ch.insert("loom.entity_vectors", [entity])
        await _settles(lambda: _live_vectors(ch_client, key) == 1)
        await _settles(lambda: _live_rows("memory_chunks", "parent_memory_key") == 1)
        await _settles(lambda: _live_rows("entity_vectors", "memory_key") == 1)
        assert _under_high() == 1
        args = argparse.Namespace(
            org=ORG,
            namespace=NAMESPACE,
            since_days=0,
            limit=100,
            show=5,
            dry_run=False,
            only_shape=None,
        )
        assert await _sensitivity_sweep_run(ch, args) == 0
    finally:
        await ch.disconnect()
        await pg.close_pool()

    await _settles(lambda: _live_vectors(ch_client, key) == 0)
    assert _under_high() == 0
    await _settles(lambda: _live_rows("memory_chunks", "parent_memory_key") == 0)
    await _settles(lambda: _live_rows("entity_vectors", "memory_key") == 0)
    stored = ch_client.query(
        "SELECT tombstoned_at IS NOT NULL, content_excerpt, embedding_dim, version "
        "FROM loom.memory_embeddings FINAL WHERE org = {o:String} AND namespace = {n:String} "
        "AND memory_key = {k:String} AND embedding_model = 'leftover-model'",
        parameters={"o": ORG, "n": NAMESPACE, "k": key},
    ).result_rows
    assert [(bool(t), text, int(dim)) for t, text, dim, _ in stored] == [(True, "", 0)]
    assert int(stored[0][3]) > int(leftover["version"])
    assert _high_heads() == 1  # the memory itself is as it was


# A typed record holds the fields of the memory row it is written for. Each case below
# registers a schema of its own, so a read of one schema serves that case's records alone.
_DESK_FIELDS = [
    {"name": "vendor", "type": "string", "required": True},
    {"name": "extension", "type": "string"},
]
# Every word of it stands in each desk record that states an extension, so the search
# records leg ranks them.
_DESK_QUERY = "vendor desk phone extension"
_HARBOUR = "the harbour vendor desk beside the ferry quay"
_ORCHARD = "orchard fruit vendor desk on the north road"


def _ok(r: httpx.Response) -> dict:
    assert r.status_code == 200, r.text[:300]
    return dict(r.json())


def _desk_schema(base: str, token: str) -> dict[str, str]:
    """Register a desk schema under a name of its own; returns the fields every record
    call on it carries."""
    at = {"org": ORG, "namespace": NAMESPACE}
    name = f"vault_desk_{uuid.uuid4().hex[:6]}"
    body = {**at, "name": name, "fields": _DESK_FIELDS, "created_by": "canary"}
    _ok(_post(base, token, "memory_schema.register", body))
    return {**at, "schema_name": name}


def _desk_write(
    base: str,
    token: str,
    at: dict[str, str],
    key: str,
    fields: dict[str, str],
    *,
    agent: str = "canary",
    if_record_version: str | None = None,
) -> httpx.Response:
    """memory.record.write of `fields` at `key` by `agent`."""
    body: dict = {**at, "agent": agent, "memory_key": key}
    body["fields"] = {name: {"value": value} for name, value in fields.items()}
    if if_record_version is not None:
        body["if_record_version"] = if_record_version
    return _post(base, token, "memory.record.write", body)


def _set_row(base: str, token: str, key: str, value: str) -> None:
    """memory.set of the canary's row at `key`. An episodic row is served by no search
    leg, so no memory hit of a key stands in for its record's."""
    ident = {"org": ORG, "namespace": NAMESPACE, "agent": "canary", "memory_key": key}
    _ok(_post(base, token, "memory.set", {**ident, "value": value, "memory_type": "episodic"}))


def test_the_typed_record_of_a_memory_with_a_high_version_is_left_out_of_the_record_reads(
    control_plane_url: str, token: str
) -> None:
    """Two keys, each with its writer's memory row and two typed records of that writer,
    the second superseding the first with another extension. Every read serves both keys.
    Then one key's row gets a `high` version, and memory.record.query (with no time field
    and at a record time before that version), memory.record.history,
    memory.record.conflicts and the search records leg serve the other key alone. Fails
    when a read serves a record, a version or a conflict of the key whose row is `high`,
    or stops serving the other key's."""
    base = control_plane_url
    at = _desk_schema(base, token)
    high, plain = (f"counter_{k}_{uuid.uuid4().hex[:6]}" for k in ("high", "plain"))
    both = {high, plain}
    stated = {
        high: (_HARBOUR, "phone extension 2291", "phone extension 4417"),
        plain: (_ORCHARD, "phone extension 3308 before noon", "phone extension 9026 after noon"),
    }
    ids: dict[str, list[str]] = {}
    for key, (vendor, first, second) in stated.items():
        _set_row(base, token, key, f"the {key} rota is kept by the front office")
        written = [
            _ok(_desk_write(base, token, at, key, {"vendor": vendor, "extension": extension}))
            for extension in (first, second)
        ]
        ids[key] = [str(out["record_id"]) for out in written]

    def queried(**when: str) -> set[str]:
        out = _ok(_post(base, token, "memory.record.query", {**at, **when}))
        return {str(row["memory_key"]) for row in out["rows"]}

    def versions(key: str) -> list[set[str]]:
        """The record ids memory.record.history serves for each of the two records of
        `key`."""
        asked = {"org": ORG, "namespace": NAMESPACE}
        answers = [
            _ok(_post(base, token, "memory.record.history", {**asked, "record_id": record_id}))
            for record_id in ids[key]
        ]
        return [{str(row["record_id"]) for row in out["rows"]} for out in answers]

    def own_versions(key: str) -> list[set[str]]:
        return [{record_id} for record_id in ids[key]]

    def quoted() -> set[str]:
        out = _ok(_post(base, token, "memory.record.conflicts", at))
        return {str(row["memory_key"]) for row in out["rows"]}

    def hits() -> set[str]:
        ident = {"org": ORG, "namespace": NAMESPACE, "agent": "canary"}
        search = {**ident, "query": _DESK_QUERY, "search_mode": "temporal", "top_k": 10}
        out = _ok(_post(base, token, "memory.search", {**search, "fresh": True}))
        return {str(h["memory_key"]) for h in out["results"] if h.get("source") == "record"}

    # A record reaches a read's table a moment after its write under some stores.
    _wait(lambda: queried() == both)
    _wait(lambda: quoted() == both)
    _wait(lambda: hits() == both)
    _wait(lambda: all(versions(key) == own_versions(key) for key in both))
    before = datetime.now(UTC).isoformat()

    _set_row(base, token, high, f"the {high} cabinet token is {_CANARY_SECRET}")
    _wait(lambda: queried() == {plain})
    _wait(lambda: queried(known_as_of=before) == {plain})
    _wait(lambda: quoted() == {plain})
    _wait(lambda: hits() == {plain})
    _wait(lambda: versions(high) == [set(), set()])
    assert versions(plain) == own_versions(plain)


def test_a_write_by_another_writer_over_the_record_of_a_high_memory_answers_as_a_first_write(
    control_plane_url: str, token: str
) -> None:
    """A key whose writer's memory row is `high` in one version and holds that writer's
    typed record, and a key that holds no record. Another writer's memory.record.write
    answers the same at both: the same refusal of an `if_record_version` that names a
    version, and with `"absent"` the same reply, which names no superseded record, folds
    nothing and counts no conflict. The record it stores at the first key holds no value
    of the record it superseded. Fails when the write's refusal or reply differs between
    the two keys, or when the stored record keeps a field of the other writer's record."""
    base = control_plane_url
    at = _desk_schema(base, token)
    held, fresh = (f"counter_{k}_{uuid.uuid4().hex[:6]}" for k in ("held", "fresh"))
    extension = f"phone extension {uuid.uuid4().hex[:8]}"
    _set_row(base, token, held, f"the {held} rota is kept by the front office")
    _ok(_desk_write(base, token, at, held, {"vendor": _HARBOUR, "extension": extension}))
    _set_row(base, token, held, f"the {held} cabinet token is {_CANARY_SECRET}")

    def by_peer(key: str, version: str) -> httpx.Response:
        """The other writer's write at `key`, which states a vendor and no extension."""
        return _desk_write(
            base,
            token,
            at,
            key,
            {"vendor": _ORCHARD},
            agent="canary-peer",
            if_record_version=version,
        )

    def refused(key: str) -> dict:
        r = by_peer(key, "1")
        assert r.status_code == 409, r.text[:300]
        return dict(r.json()["detail"])

    # The row's `high` version reaches the write's read a moment after its write under
    # some stores.
    _wait(lambda: refused(held) == refused(fresh))
    refusal = refused(fresh)
    assert (refusal["code"], refusal["current_version"]) == ("PRECONDITION_FAILED", "")
    first, over = _ok(by_peer(fresh, "absent")), _ok(by_peer(held, "absent"))
    unlike = ("record_id", "memory_key")
    assert {k: v for k, v in over.items() if k not in unlike} == {
        k: v for k, v in first.items() if k not in unlike
    }
    assert (over["superseded_record_id"], over["fold"], over["conflicts"]) == ("", {}, 0)

    def stored() -> dict | None:
        rows = _ok(_post(base, token, "memory.record.query", at))["rows"]
        return next((row for row in rows if row["record_id"] == over["record_id"]), None)

    row = wait_until(stored, max_wait=20.0, interval=0.5)
    assert row["memory_key"] == held
    assert extension not in json.dumps(row)
