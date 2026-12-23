"""The governance journal of a Loom server a test starts, for the recovery cases that read
it: on a bucket of a local S3-compatible store (`LOOM_TEST_S3_ENDPOINT`) with object lock,
or in Postgres under the Postgres authority. The drainer appends nothing before an audit
key signs, and the workers make the first one within their first hour: `first_key` makes
it with `loom secrets rotate --audit-key` and waits for the genesis. `bucket_copy` makes a
restore drill's own document bucket, holding a copy of the journal alone. Every journal
helper takes the server's environment. Also the op calls those cases make (`post`, `ok`)
and the restrictive outbox rows the journal is to hold (`restrictive_since`)."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import uuid
from collections.abc import Callable, Collection, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

import httpx
import pytest

from tests.integration._eventually import wait_until
from tests.integration._redact import redact

ROOT = Path(__file__).resolve().parents[2]
_GENESIS_S = 120.0
_CLI_S = 600
_OP_S = 120.0
# The local store's credentials and region.
_S3 = {
    "AWS_ACCESS_KEY_ID": "test",
    "AWS_SECRET_ACCESS_KEY": "test",
    "AWS_DEFAULT_REGION": "us-east-1",
}


def bucket_env(prefix: str) -> dict[str, str]:
    """A new bucket with object lock, and the settings that make it the document bucket and
    the journal store, its objects under `prefix`. Skips without LOOM_TEST_S3_ENDPOINT."""
    endpoint = os.environ.get("LOOM_TEST_S3_ENDPOINT") or pytest.skip("needs LOOM_TEST_S3_ENDPOINT")
    bucket = f"loom-it-{uuid.uuid4().hex[:12]}"
    _client(endpoint).create_bucket(Bucket=bucket, ObjectLockEnabledForBucket=True)
    return {
        **_S3,
        "LOOM_DOCUMENT_OBJECT_STORE": "s3",
        "LOOM_DOCUMENT_S3_BUCKET": bucket,
        "LOOM_DOCUMENT_S3_ENDPOINT_URL": endpoint,
        "LOOM_DOCUMENT_S3_REGION": _S3["AWS_DEFAULT_REGION"],
        "LOOM_DOCUMENT_S3_PREFIX": prefix,
        "LOOM_GOVERNANCE_JOURNAL_STORE": "bucket",
    }


def bucket_copy(env: Mapping[str, str]) -> dict[str, str]:
    """A new bucket holding a copy of every journal object of `env`'s bucket under the same
    key, and nothing else, and the setting that makes it the document bucket: a restore
    drill's own, from which it reads the journal (docs/operations/backup-and-recovery.md)."""
    client = _client(env["LOOM_DOCUMENT_S3_ENDPOINT_URL"])
    source, bucket = env["LOOM_DOCUMENT_S3_BUCKET"], f"loom-it-{uuid.uuid4().hex[:12]}"
    client.create_bucket(Bucket=bucket)
    prefix = f"{env['LOOM_DOCUMENT_S3_PREFIX']}/governance-journal/"
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=source, Prefix=prefix):
        for o in page.get("Contents", []):
            client.copy_object(
                Bucket=bucket, Key=o["Key"], CopySource={"Bucket": source, "Key": o["Key"]}
            )
    return {"LOOM_DOCUMENT_S3_BUCKET": bucket}


def cli(
    env: Mapping[str, str], *args: str, timeout: float = _CLI_S
) -> subprocess.CompletedProcess[str]:
    """`loom <args>` configured by `env` over this process's environment, given `timeout`
    seconds."""
    return subprocess.run(
        [sys.executable, "-m", "server.cli", *args],
        cwd=ROOT,
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def output(run: subprocess.CompletedProcess[str]) -> str:
    return redact(run.stdout[-3000:] + run.stderr[-3000:])


def first_key(env: Mapping[str, str]) -> None:
    """The deployment's first audit key, and the genesis it signs."""
    made = cli(env, "secrets", "rotate", "--audit-key")
    assert made.returncode == 0, output(made)
    wait_until(lambda: _started(env), max_wait=_GENESIS_S, interval=2, description="the genesis")


def holds(env: Mapping[str, str], ids: Collection[str]) -> set[str]:
    """The record ids of `ids` the journal holds."""
    if "LOOM_PG_DSN" in env:
        rows = pg_rows(
            env,
            "SELECT record_id::text FROM loom.governance_journal WHERE record_id = ANY($1::uuid[])",
            list(ids),
        )
        return {str(r) for (r,) in rows}
    return _keys(env, "id/") & set(ids)


def wait_held(env: Mapping[str, str], ids: Collection[str]) -> None:
    wait_until(
        lambda: holds(env, ids) == set(ids),
        max_wait=_GENESIS_S,
        interval=2,
        description="the journal to hold the records",
    )


def pg_rows(env: Mapping[str, str], sql: str, *args: Any) -> list[tuple[Any, ...]]:
    async def go() -> list[tuple[Any, ...]]:
        import asyncpg

        conn = await asyncpg.connect(env["LOOM_PG_DSN"])
        try:
            return [tuple(r) for r in await conn.fetch(sql, *args)]
        finally:
            await conn.close()

    return asyncio.run(go())


class Outboxed(NamedTuple):
    record_id: str
    committed_at: datetime
    kind: str


def restrictive_since(
    env: Mapping[str, str], since: datetime, *, client: Callable[[], Any], database: str
) -> list[Outboxed]:
    """The restrictive outbox rows committed since `since`, oldest first, read where the
    server wrote them: Postgres under its authority (`LOOM_PG_DSN` in `env`), else
    `database` on ClickHouse, through a `client()` of the server's replica."""
    if "LOOM_PG_DSN" in env:
        rows = pg_rows(
            env,
            "SELECT record_id::text, committed_at, kind FROM loom.governance_outbox"
            " WHERE effect = 'restrictive' AND committed_at >= $1 ORDER BY committed_at",
            since,
        )
    else:
        ch = client()
        try:
            rows = ch.query(
                "SELECT toString(record_id), committed_at, kind"
                f" FROM {database}.governance_outbox"
                " WHERE effect = 'restrictive' AND committed_at >= {since:DateTime64(6)}"
                " ORDER BY committed_at",
                parameters={"since": since.replace(tzinfo=None)},
            ).result_rows
        finally:
            ch.close()
    return [
        Outboxed(str(r), at if at.tzinfo else at.replace(tzinfo=UTC), str(kind))
        for r, at, kind in rows
    ]


def post(url: str, bearer: str, op: str, body: dict[str, Any]) -> httpx.Response:
    """`POST /v1/<op>` with `body`, as the holder of `bearer`."""
    with httpx.Client(base_url=url, timeout=_OP_S) as c:
        return c.post(f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {bearer}"})


def ok(r: httpx.Response) -> dict[str, Any]:
    assert r.status_code == 200, r.text[:300]
    return dict(r.json())


def _started(env: Mapping[str, str]) -> bool:
    if "LOOM_PG_DSN" in env:
        return bool(pg_rows(env, "SELECT 1 FROM loom.governance_journal WHERE seq = 1"))
    return bool(_keys(env, "seq/"))


def _keys(env: Mapping[str, str], under: str) -> set[str]:
    """The names of the journal's objects under `under`."""
    prefix = f"{env['LOOM_DOCUMENT_S3_PREFIX']}/governance-journal/{under}"
    client = _client(env["LOOM_DOCUMENT_S3_ENDPOINT_URL"])
    listed = client.list_objects_v2(Bucket=env["LOOM_DOCUMENT_S3_BUCKET"], Prefix=prefix)
    return {o["Key"].removeprefix(prefix) for o in listed.get("Contents", [])}


def _client(endpoint: str) -> Any:
    import boto3

    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name=_S3["AWS_DEFAULT_REGION"],
        aws_access_key_id=_S3["AWS_ACCESS_KEY_ID"],
        aws_secret_access_key=_S3["AWS_SECRET_ACCESS_KEY"],
    )
