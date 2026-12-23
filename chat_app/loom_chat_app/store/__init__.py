"""The turn store and its two backends."""

from __future__ import annotations

from importlib import resources

from loom_chat_app.config import ChatAppConfig
from loom_chat_app.store.base import Store


def migration_files(backend: str) -> list[tuple[int, str]]:
    """The backend's numbered migration files, as (number, SQL), oldest first."""
    folder = resources.files(__package__) / "migrations" / backend
    found = [
        (int(entry.name.split("_", 1)[0]), entry.read_text(encoding="utf-8"))
        for entry in folder.iterdir()
        if entry.name.endswith(".sql")
    ]
    return sorted(found)


def for_config(cfg: ChatAppConfig) -> Store:
    """Postgres when the config names a DSN file, else the embedded file."""
    # Imported here: each backend module imports `migration_files` from this package.
    from loom_chat_app.store.embedded import EmbeddedStore
    from loom_chat_app.store.postgres import PostgresStore

    if cfg.store.dsn_file is None:
        return EmbeddedStore(cfg.store.embedded_file)
    # A store call holds a connection only for its own statements, never across a
    # Loom call; the four spare ones serve the background tasks.
    return PostgresStore(cfg.store.dsn_file, pool_size=cfg.limits.inflight_per_replica + 4)
