"""A table that names files in a bucket (a manifest), read by the document worker as a
service against this run's ClickHouse and a running server. The worker's loop claims the
source with a service account's token at `POST /v1/{op}`, asks the server whether each
row's file is needed, reads only those from a scripted bucket through the reader's own
signed GET, uploads them under its claim and puts them, and the server extracts each
copy's text. A second turn over unchanged rows asks the bucket nothing. A row restated
with bytes the bucket does not hold is counted `object_mismatch`, and a row whose object
the bucket no longer holds `object_missing`, each keeping the copy it has; a row outside
the profile's buckets is counted `object_outside` with no request to the bucket; and a
per-document row whose list is older than the source's lag is read from no bucket and
sent nothing.

The cases skip when the server's extractor declares no PDF (`no_extractor`), and the
per-document case where the server does not require sign-in or takes no new mirrored
source, as the table contract's does: that case runs in CI's auth-on step with mirrored
sources on. The tests import the worker package, which is installed beside the server:
`uv pip install --python .venv/bin/python --no-deps -e ./source_worker`."""

from __future__ import annotations

import hashlib
import ipaddress
import json
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx
import pytest
from loom_source_worker.readers.table import TableSource
from loom_source_worker.readers.table_contract import ACCESS_COLUMNS
from loom_source_worker.service_backend import Profile, ServiceBackend, parse_profile

from tests.fixtures.office_files import pdf
from tests.integration._resources import auth_on_sync, seed_namespaces, unique_org
from tests.integration.fixtures.access import READER, Principal, session
from tests.integration.test_service_worker_turn import (
    DOCS,
    NAME,
    REPOSITORY,
    _Records,
    _until_idle,
)
from tests.integration.test_source_worker_turn_ch import HOST, _post
from tests.integration.test_table_contract import LAG_S, _assign, _entry, _service

BUCKET = "acme-media"
# The store's name, and the public address it resolves to: the scripted bucket answers
# every request, so none leaves this process.
ENDPOINT = "https://objects.example.com"
_PIN = ipaddress.IPv6Address("2600::30")
OTHER = Principal("ben")
# The text of each deck, by row: words no other test writes, which a search finds.
_DECKS = {
    1: "The quillfen ledger closes at the dusk bell.",
    2: "The marrowgate sluice opens before the spring tide.",
    3: "The thornwick beacon is lit at the change of watch.",
}


def _deck(number: int, text: str | None = None) -> bytes:
    return pdf([text or _DECKS[number]], [])


class _Bucket(httpx.AsyncBaseTransport):
    """The scripted store: its objects by key in BUCKET, and the key of each GET."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.read: list[str] = []

    async def resolve(self, host: str) -> ipaddress.IPv6Address:
        return _PIN

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.raw_path.decode("ascii")).removeprefix("/")
        bucket, _, key = path.partition("/")
        assert (request.method, bucket) == ("GET", BUCKET)
        assert request.headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=")
        self.read.append(key)
        data = self.objects.get(key)
        if data is None:
            return httpx.Response(404, content=b"<Error><Code>NoSuchKey</Code></Error>")
        return httpx.Response(200, content=data)


class _Manifest(_Records):
    """The records table with the columns of a manifest: each row names a deck in BUCKET
    under `decks/`, or the key it is given, by its size and SHA-256."""

    def __init__(self, client: Any, directory: Path) -> None:
        super().__init__(client, directory)
        client.command(
            f"ALTER TABLE {self.table} ADD COLUMN object_uri String, "
            "ADD COLUMN media_type String, ADD COLUMN size_bytes UInt64, "
            "ADD COLUMN object_sha256 String"
        )
        self.key_file = directory / "bucket.json"
        self.key_file.write_text(
            json.dumps({"access_key_id": "AKIDEXAMPLEACME", "secret_access_key": "acme-secret"})
        )
        self.key_file.chmod(0o400)

    def row(self, number: int, data: bytes, *, minute: int, key: str = "", **columns: Any) -> None:
        """Write a version of row `number` naming `data` at `key`, `decks/<number>.pdf`
        by default."""
        self.write(
            number,
            "",
            minute=minute,
            object_uri=f"s3://{BUCKET}/{key or f'decks/{number}.pdf'}",
            media_type="application/pdf",
            size_bytes=len(data),
            object_sha256=hashlib.sha256(data).hexdigest(),
            **columns,
        )

    def object_profile(self, **keys: Any) -> Profile:
        """A profile of objects over the table: the records profile without a body, a
        revision or tags, so a row is revised by its object's SHA-256."""
        held = self.profile()
        columns = {
            name: column
            for name, column in held["columns"].items()
            if name not in ("body", "revision", "tags")
        }
        columns.update(
            object_uri="object_uri",
            media_type="media_type",
            size_bytes="size_bytes",
            content_sha256="object_sha256",
        )
        objects = {
            "endpoint": ENDPOINT,
            "region": "region-1",
            "buckets": [{"bucket": BUCKET, "prefixes": ["decks/"]}],
            "credential_file": str(self.key_file),
        }
        document = {
            **held,
            "deletion_mode": "column",
            "body_format": "object",
            "objects": objects,
            "columns": columns,
            **keys,
        }
        return parse_profile(json.dumps(document).encode())


def _backend(profile: Profile, bucket: _Bucket) -> ServiceBackend:
    """The service's backend, whose table reader reads its objects from `bucket`."""
    reader = partial(TableSource, object_transport=bucket, object_resolve=bucket.resolve)
    return ServiceBackend([profile], {"table": reader})


async def test_a_manifests_files_are_read_once_checked_and_kept_by_their_rows(
    control_plane_url: str,
    mint_test_token: Any,
    worker_source_org: Any,
    ch_client: Any,
    tmp_path: Path,
) -> None:
    """Fails when a row's file is not read, uploaded and extracted into a searchable copy
    with the row's title and link, when a row outside the profile's buckets reaches the
    bucket or is not counted `object_outside`, when a turn over unchanged rows asks the
    bucket anything, when a file the bucket holds other than its row states, or no
    longer holds, is not counted or costs the copy its text, or when a row marked deleted
    keeps its copy."""
    base = control_plane_url
    org = worker_source_org(unique_org("manifest-turn"))
    manifest = _Manifest(ch_client, tmp_path)
    bucket = _Bucket()
    try:
        for number in (1, 2):
            bucket.objects[f"decks/{number}.pdf"] = _deck(number)
            manifest.row(number, _deck(number), minute=number)
        manifest.row(3, _deck(3), minute=3, key="elsewhere/3.pdf")
        profile = manifest.object_profile()
        backend = _backend(profile, bucket)
        administrator = mint_test_token(org=org, namespaces=[DOCS], roles=["admin"], subject=HOST)
        _assign(base, administrator, org, profile)
        loom = _service(base, mint_test_token, org, tmp_path)
        reader = mint_test_token(org=org, namespaces=[DOCS], roles=["viewer"], subject="vera")
        writer = mint_test_token(org=org, namespaces=[DOCS], roles=["writer"], subject="wes")

        def hits(number: int) -> dict[str, dict[str, Any]]:
            """What a reader of the namespace finds for deck `number`'s words, by row."""
            query = " ".join(_DECKS[number].split()[1:3])
            search = {"org": org, "namespace": DOCS, "query": query, "top_k": 5}
            found = _post(base, reader, "knowledge.search", search)
            assert found.status_code == 200, found.text[:300]
            return {
                hit["synced_from"]["document_id"]: hit
                for hit in found.json()["results"]
                if hit.get("synced_from")
            }

        async def turn() -> dict[str, Any]:
            at = {"org": org, "namespace": DOCS, "name": NAME}
            asked = _post(base, writer, "knowledge.source.sync_now", at)
            assert asked.status_code == 200, asked.text[:300]
            await _until_idle(loom, backend)
            return dict(_entry(base, reader, org)["sync"])

        first, second = f"{REPOSITORY}#1", f"{REPOSITORY}#2"
        try:
            await _until_idle(loom, backend)
            sync = _entry(base, reader, org)["sync"]
            if sync["unconverted_reasons"].get("no_extractor"):
                pytest.skip("the server's extractor declares no PDF")
            assert (sync["status"], sync["documents_seen"], sync["changed"]) == ("ok", 3, 2)
            assert sync["unconverted_reasons"] == {"object_outside": 1}
            assert sync["objects_document"] == 2
            # The row outside the profile's buckets was never asked for.
            assert sorted(bucket.read) == ["decks/1.pdf", "decks/2.pdf"]
            hit = hits(1)[first]
            assert (hit["title"], hit["source_link"]) == (
                "Record 1",
                f"https://tracker.example.test/{REPOSITORY}/records/1",
            )
            assert second in hits(2)

            # Nothing changed: the copies are at their rows' revisions, and no file is read.
            sync = await turn()
            assert (sync["status"], sync["changed"]) == ("ok", 0)
            assert len(bucket.read) == 2

            # Row 2 now states other bytes than its object holds, and row 1's object is
            # gone while its row states new bytes: neither copy loses its text.
            manifest.row(2, _deck(2, "The marrowgate sluice is rebuilt."), minute=60)
            del bucket.objects["decks/1.pdf"]
            manifest.row(1, _deck(1, "The quillfen ledger is reopened."), minute=61)
            sync = await turn()
            assert (sync["status"], sync["changed"], sync["removed"]) == ("ok", 0, 0)
            reasons = sync["unconverted_reasons"]
            assert (reasons.get("object_mismatch"), reasons.get("object_missing")) == (1, 1)
            assert bucket.read[2:] == ["decks/2.pdf", "decks/1.pdf"]
            assert first in hits(1) and second in hits(2)

            # A row marked deleted loses its copy at the next turn.
            manifest.row(2, _deck(2), minute=62, deleted=1)
            sync = await turn()
            assert (sync["status"], sync["removed"]) == ("ok", 1)
            assert second not in hits(2) and first in hits(1)
        finally:
            await loom.aclose()
            await backend.aclose()
    finally:
        manifest.drop()


async def test_a_manifest_row_whose_list_is_stale_is_read_from_no_bucket(
    control_plane_url: str,
    mint_test_token: Any,
    worker_source_org: Any,
    ch_client: Any,
    tmp_path: Path,
) -> None:
    """Fails when a per-document row whose list was read longer ago than the source's lag
    is read from the bucket, sent or not counted, or when the copy of a row whose list
    is fresh is found by a person its list leaves out."""
    base = control_plane_url
    if not auth_on_sync(base):
        pytest.skip("who reads a mirrored copy is checked only where sign-in is required")
    org = worker_source_org(unique_org("manifest-acl"))
    seed_namespaces(ch_client, [{"org": org, "namespace": DOCS, "owner_email": HOST}])
    manifest = _Manifest(ch_client, tmp_path)
    bucket = _Bucket()
    try:
        ch_client.command(
            f"ALTER TABLE {manifest.table} ADD COLUMN acl_emails Array(String), "
            "ADD COLUMN acl_groups Array(String), ADD COLUMN acl_domains Array(String), "
            "ADD COLUMN acl_anyone UInt8, ADD COLUMN acl_checked_at Nullable(DateTime64(3, 'UTC'))"
        )
        now = datetime.now(UTC)
        # Row 1's list names the reader and was read now; row 2's two hours ago.
        for number, checked in ((1, now), (2, now - timedelta(hours=2))):
            bucket.objects[f"decks/{number}.pdf"] = _deck(number)
            manifest.row(
                number,
                _deck(number),
                minute=number,
                acl_emails=[READER.email],
                acl_groups=[],
                acl_domains=[],
                acl_anyone=0,
                acl_checked_at=checked,
            )
        access = {name: name for name in ACCESS_COLUMNS}
        columns = {**manifest.object_profile().config["columns"], **access}
        profile = manifest.object_profile(
            access="per_document", permission_lag_s=LAG_S, columns=columns
        )
        backend = _backend(profile, bucket)
        administrator = mint_test_token(org=org, namespaces=[DOCS], roles=["admin"], subject=HOST)
        _assign(base, administrator, org, profile, access="mirrored", permission_lag_bound_s=LAG_S)
        loom = _service(base, mint_test_token, org, tmp_path)
        sessions = {
            principal: session(mint_test_token, ch_client, principal, org=org, namespace=DOCS)
            for principal in (READER, OTHER)
        }

        def finds(principal: Principal, number: int) -> bool:
            """Whether `principal` finds the copy of deck `number`."""
            words = " ".join(_DECKS[number].split()[1:3])
            answer = httpx.post(
                f"{base}/v1/knowledge.search",
                json={"org": org, "namespace": DOCS, "query": words, "top_k": 5},
                headers={
                    "Authorization": f"Bearer {sessions[principal]}",
                    "X-Loom-Session-Protection": "v1",
                },
                timeout=60,
            )
            assert answer.status_code == 200, answer.text[:300]
            return _DECKS[number].split()[1] in json.dumps(answer.json()["results"])

        try:
            await _until_idle(loom, backend)
            entry = _entry(base, administrator, org)
            if entry["sync"]["unconverted_reasons"].get("no_extractor"):
                pytest.skip("the server's extractor declares no PDF")
            assert (entry["sync"]["status"], entry["access_missing"]) == ("ok", 1)
            assert bucket.read == ["decks/1.pdf"]
            assert [finds(principal, 1) for principal in (READER, OTHER)] == [True, False]
            assert not finds(READER, 2)
        finally:
            await loom.aclose()
            await backend.aclose()
    finally:
        manifest.drop()
