"""The entity hash key: drawn once under its cluster lease and stored sealed, loaded into
each process before any entity value is hashed, refused and never redrawn when the
stored row opens with neither root secret, loaded from a row sealed under the previous
root and resealed under the same lease into the same key, and loaded at boot without
stopping it."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import logging
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server import boot
from server.cli import secrets as cli_secrets
from server.core import keyed_hash, leases, sealed_keys
from server.core.sealed_columns import STORED
from server.core.secrets_at_rest import seal
from server.memory.app import entity_key
from server.settings import settings

PURPOSE = entity_key.KEY.purpose


def hashes_as(key: bytes) -> bool:
    """Whether the loaded entity hash key is `key`: it hashes a value as `key` does."""
    label_key = hmac.new(key, keyed_hash.MATCH_LABEL, hashlib.sha256).digest()
    expected = hmac.new(label_key, b"BILL", hashlib.sha256).hexdigest()
    return keyed_hash.entity_keyed(keyed_hash.MATCH_LABEL, "BILL") == expected


class KeyTable:
    """loom.entity_hash_key: the sealed row, and the statements and leases seen."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, sealed: str | None = None) -> None:
        self.sealed = sealed
        self.reads = 0
        self.inserted: list[str] = []
        self.leases: list[str] = []
        self.busy = False

        async def stored(key: sealed_keys.SealedKey, **_: Any) -> str | None:
            assert key == entity_key.KEY
            self.reads += 1
            return self.sealed

        async def insert(key: sealed_keys.SealedKey, value: str, **_: Any) -> None:
            assert self.leases, "the key was written outside its lease"
            self.inserted.append(value)
            self.sealed = value

        @contextlib.asynccontextmanager
        async def cluster_lease(name: str, **_: Any) -> AsyncIterator[None]:
            if self.busy:
                raise leases.LeaseBusy(name, "replica-b")
            self.leases.append(name)
            yield None

        monkeypatch.setattr(sealed_keys, "stored", stored)
        monkeypatch.setattr(sealed_keys, "insert", insert)
        monkeypatch.setattr(leases, "cluster_lease", cluster_lease)


@pytest.fixture(autouse=True)
def unloaded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    monkeypatch.setattr(settings, "sealing_secret", "unit-test-root")
    monkeypatch.setattr(settings, "sealing_secret_previous", "")


async def test_the_first_caller_draws_the_key_under_its_lease_and_the_next_one_reuses_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    table = KeyTable(monkeypatch)
    await entity_key.ensure()
    assert table.leases == [PURPOSE] and len(table.inserted) == 1
    drawn = keyed_hash.match_key("acme", "ticket", "BILL")
    reads = table.reads
    await entity_key.ensure()
    assert table.reads == reads, "a loaded key costs no read"
    # Another process loads the stored key and hashes alike.
    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    await entity_key.ensure()
    assert keyed_hash.match_key("acme", "ticket", "BILL") == drawn
    assert len(table.inserted) == 1


async def test_a_stored_key_is_loaded_without_the_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    table = KeyTable(monkeypatch, seal(PURPOSE, "ab" * 32))
    await entity_key.ensure()
    assert table.leases == [] and table.inserted == []
    assert hashes_as(bytes.fromhex("ab" * 32))


async def test_a_key_another_replica_is_drawing_answers_a_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    table = KeyTable(monkeypatch)
    table.busy = True
    with pytest.raises(keyed_hash.EntityKeyUnavailable) as busy:
        await entity_key.ensure()
    assert busy.value.status_code == 503 and busy.value.extra["retry_after_s"] == 5
    assert not keyed_hash.entity_key_loaded()


async def test_a_key_sealed_under_another_root_is_refused_and_never_redrawn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    table = KeyTable(monkeypatch, "gAAAA-sealed-under-another-root")
    with pytest.raises(keyed_hash.EntityKeyUnavailable) as refused:
        await entity_key.ensure()
    assert "loom secrets reseal" in refused.value.message
    assert table.inserted == [] and table.leases == []
    assert not keyed_hash.entity_key_loaded()


async def test_a_row_sealed_under_the_previous_root_loads_and_its_reseal_keeps_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A root rotation: the row opens with LOOM_SEALING_SECRET_PREVIOUS only, the reseal's
    rewrite of the row (its `STORED` entry) opens with the new root alone, and the key,
    and so every hash, is the same before and after."""
    monkeypatch.setattr(settings, "sealing_secret", "old-root")
    old_row = seal(PURPOSE, "cd" * 32)
    monkeypatch.setattr(settings, "sealing_secret", "new-root")
    monkeypatch.setattr(settings, "sealing_secret_previous", "old-root")
    table = KeyTable(monkeypatch, old_row)
    await entity_key.ensure()
    before = keyed_hash.match_key("acme", "ticket", "BILL")
    assert hashes_as(bytes.fromhex("cd" * 32))
    [(column, path, purpose)] = [
        (c.column, c.path, c.purpose) for c in STORED if c.table == entity_key.KEY.table
    ]
    resealed, opens = cli_secrets._resealed_value(old_row, path, purpose)
    assert column == "sealed" and opens and resealed is not None
    monkeypatch.setattr(settings, "sealing_secret_previous", "")
    table.sealed = resealed
    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    await entity_key.ensure()
    assert hashes_as(bytes.fromhex("cd" * 32))
    assert keyed_hash.match_key("acme", "ticket", "BILL") == before
    assert table.inserted == [] and table.leases == []


async def test_boot_logs_a_key_that_does_not_load_and_serves_on(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    table = KeyTable(monkeypatch)
    table.busy = True
    with caplog.at_level(logging.WARNING):
        await boot.load_entity_key()
    assert "entity hash key did not load" in caplog.text
    assert not keyed_hash.entity_key_loaded()
    table.busy = False
    await boot.load_entity_key()
    assert keyed_hash.entity_key_loaded()


def test_the_reseal_rewrites_the_key_row_under_the_drawing_lease() -> None:
    sealed = {c.table: c.purpose for c in STORED}
    assert sealed["loom.entity_hash_key"] == PURPOSE
    assert cli_secrets._keys("loom.entity_hash_key") == ("id",)
    assert cli_secrets._LEASED["loom.entity_hash_key"] is cli_secrets._entity_key_lease


async def test_the_reseal_lease_is_the_drawing_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    table = KeyTable(monkeypatch)
    async with cli_secrets._entity_key_lease(None):
        pass
    assert table.leases == [PURPOSE]
