"""Fixtures shared by every suite, and the LOOM_TEST_SHARD split a run can
ask for (`_shards`).

The integration and analyzer suites need a migrated ClickHouse (`make migrate`)
at an explicit $LOOM_CH_HOST (LOOM_CH_PORT/USER/PASSWORD have local defaults);
the fixtures that need a control plane at $LOOM_BASE_URL live in
tests/integration/conftest.py. The unit suite shadows the `.env` loader and
the token seeding here (tests/unit/conftest.py) and needs no ClickHouse or
server.
"""

from __future__ import annotations

import asyncio
import gc
import os
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
import pytest_asyncio

from tests import _shards

# The SDK and server import from the source tree, not an installed copy.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))


def _integration_env_path() -> Path | None:
    """The dotenv that server processes under this test session use.

    An explicit empty LOOM_ENV_FILE disables dotenv loading. A nonempty value
    must win over the checkout's .env so an isolated integration stack cannot
    accidentally inherit another deployment's provider or signing settings.
    """
    configured = os.environ.get("LOOM_ENV_FILE")
    if configured is not None:
        return Path(configured) if configured else None
    return ROOT / ".env"


def _clickhouse_target() -> str | None:
    """LOOM_CH_HOST from the environment, else from the repo `.env` the
    session will load; None when neither sets it."""
    if os.environ.get("LOOM_CH_HOST"):
        return os.environ["LOOM_CH_HOST"]
    env_path = _integration_env_path()
    if env_path is not None and env_path.exists():
        try:
            from dotenv import dotenv_values
        except ImportError:
            return None
        return dotenv_values(env_path).get("LOOM_CH_HOST") or None
    return None


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    """LOOM_TEST_SHARD=k/n: collect only the test files of the k-th part (`_shards`)."""
    return _shards.ignored(collection_path, config)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Integration tests talk to ClickHouse, through the server or their own
    client, and the server's default target is localhost:8123. Without an
    explicit LOOM_CH_HOST they skip, so an unconfigured run never writes into
    whatever ClickHouse happens to listen there (a developer's own stack).
    Under LOOM_TEST_SHARD it first drops the other parts' items (`_shards`)."""
    _shards.deselect(config, items)
    if _clickhouse_target():
        return
    skip = pytest.mark.skip(
        reason="integration tests need an explicit ClickHouse target: set LOOM_CH_HOST "
        "(and LOOM_CH_PORT/USER/PASSWORD, LOOM_BASE_URL) for a disposable, migrated stack"
    )
    integration = ROOT / "tests" / "integration"
    for item in items:
        if item.path.is_relative_to(integration):
            item.add_marker(skip)


@pytest_asyncio.fixture(scope="session")
async def _shared_loop() -> asyncio.AbstractEventLoop:
    """The event loop the tests share: pyproject.toml runs every async test and fixture
    on the session's loop unless it asks for a loop of its own."""
    return asyncio.get_running_loop()


@pytest.fixture(scope="session", autouse=True)
def _op_registry_imported() -> None:
    """Import the op registry, and with it the module of every op's handler, before the
    first test, as a server imports it before it serves (`server.main`). A handler imports
    the registry inside a function (`labels.WriteContext.current`, the policy gate of a
    `code.symbol` lead), so a session whose files do not import it would first import those
    modules inside a test, inside the time bounds of the call that reached them. In the unit
    suite that import would also run under the test's doubles, and
    `_test_double_bound_at_import_dropped` (tests/unit/conftest.py) would drop the modules
    after it, for the next test to import again. A session-scoped setup is outside both.
    """
    import server.operations.registry  # noqa: F401 — imported for the modules it loads


@pytest.fixture(scope="session", autouse=True)
def _platform_seams_wired(_op_registry_imported: None) -> None:
    """The platform seams hold their domain pieces, as in every server process, wired
    after the op registry is imported, the order of `server/main.py`. The parameter
    holds that order: without it pytest sets up the two in the order of their names."""
    from server.wiring import wire

    wire()


@pytest.fixture(autouse=True)
def _heap_unfrozen() -> Iterator[None]:
    """The server's startup freezes the heap (`boot.freeze_startup_heap`), and a test that
    runs it in this process would leave every later test on a frozen heap: each test ends
    with nothing frozen."""
    yield
    gc.unfreeze()


@pytest.fixture(scope="session", autouse=True)
def _load_repo_dotenv():
    """Auto-load repo-root .env into the test process if present.

    A handful of integration tests run code that uses the embedding /
    LLM clients in-process (the embedding_worker's run_pass, parts of
    set_from_messages, etc). If the SERVER (running in docker) has
    OPENAI_API_KEY set via .env but the TEST process doesn't, the
    test's embedder raises EmbedderKeyMissing where the server's
    embeds, and the test's LLM falls back to the fake client where the
    server's calls its provider.

    Only fills missing variables; existing values stay (so CI's
    "no key" mode keeps working). The variables it added are removed at
    session end.
    """
    added: list[str] = []
    env_path = _integration_env_path()
    if env_path is not None and env_path.exists():
        try:
            from dotenv import dotenv_values

            for k, v in dotenv_values(env_path).items():
                if v is not None and k not in os.environ:
                    os.environ[k] = v
                    added.append(k)
        except ImportError:
            # python-dotenv missing — fall through. The mismatch warning
            # surfaces as test failures rather than a silent skew.
            pass
    yield
    for k in added:
        os.environ.pop(k, None)


@pytest.fixture(autouse=True)
def _seed_test_api_key(_load_repo_dotenv, request):
    """Own the test client's offline signer and remint fallback credentials.

    In-process handlers may load a serving keyring snapshot without owning its
    refresh worker. That snapshot must not leak into another test's issuer.
    Keep a caller-supplied LOOM_API_KEY. Use the test module's org name when it
    declares one. Some modules use ORG for a request body instead.
    """
    from server.auth import keyring
    from server.auth.jwt import mint_token

    with pytest.MonkeyPatch.context() as signer:
        signer.setattr(keyring, "_view", keyring._View(loaded=True))
        if os.environ.get("LOOM_API_KEY"):
            yield
            return
        org = getattr(request.module, "ORG", None)
        tok = mint_token(
            subject="test-suite",
            org=org if isinstance(org, str) and org else "test-org",
            namespaces=["*"],
            roles=["writer"],
            ttl_seconds=3600,
            is_service_account=True,
        )
        os.environ["LOOM_API_KEY"] = tok
        try:
            yield
        finally:
            os.environ.pop("LOOM_API_KEY", None)


@pytest.fixture
def pause_loom_memory_merges(ch_client):
    """Pause background merges on loom.memory for the test's duration.

    loom.memory is ReplacingMergeTree(version) keyed by identity+memory_key —
    version is NOT in the sort key, so a merge collapses every version of a key
    to the head. Tests that assert on the full version HISTORY (a read; no
    mutation) otherwise race the merge and flake. Pausing holds the versions in
    place; restarts even on failure. (Not usable for redact, which is an
    ALTER-UPDATE mutation that STOP MERGES also blocks — that test is xfail.)
    """
    ch_client.command("SYSTEM STOP MERGES loom.memory")
    try:
        yield
    finally:
        ch_client.command("SYSTEM START MERGES loom.memory")


@pytest.fixture
def ch_client():
    """Sync client for the ClickHouse the server under test uses ($LOOM_CH_*).

    Tests that assert on rows the server wrote use this, not a hard-coded
    localhost client, or a Cloud-backed run reads an empty local ClickHouse.
    Skips when LOOM_CH_HOST is unset.
    """
    import clickhouse_connect

    # No default host: an unconfigured run must not write into whatever
    # ClickHouse happens to listen on localhost:8123.
    host = os.environ.get("LOOM_CH_HOST")
    if not host:
        pytest.skip(
            "Set LOOM_CH_HOST (and LOOM_CH_PORT/USER/PASSWORD) to the ClickHouse "
            "the control plane under test uses."
        )
    port = int(os.environ.get("LOOM_CH_PORT", "8123"))
    secure = port == 8443 or os.environ.get("LOOM_CH_SECURE", "").lower() == "true"
    client = clickhouse_connect.get_client(
        host=host,
        port=port,
        username=os.environ.get("LOOM_CH_USER", "loom"),
        password=os.environ.get("LOOM_CH_PASSWORD", "loomdev"),
        database=os.environ.get("LOOM_CH_DATABASE", "loom"),
        secure=secure,
        # Tests assert on rows immediately after insert. CH Cloud's
        # `async_insert=1` default buffers them server-side for up to 1s.
        # Force synchronous write semantics for fixture-managed inserts so
        # tests don't have to bake in arbitrary `sleep(2)` after every
        # INSERT. The Loom server's CH client has the same override
        # applied in server/core/ch.py.
        # `insert_deduplicate=0`: SharedMergeTree drops identical-block
        # inserts as "duplicates" by default — but for event-shaped tables
        # two callers writing the same row is two events, not one.
        settings={
            "async_insert": 0,
            "wait_for_async_insert": 1,
            "insert_deduplicate": 0,
        },
    )
    yield client
    client.close()


def pytest_sessionstart(session: pytest.Session) -> None:
    """A test process mints its tokens itself without reading the server's
    keyring: it signs as kid `default`, which the server under test verifies."""
    from server.auth import keyring

    keyring.sign_with_root_only()


# Session-scoped, as it holds nothing: a module's fixture mints with it too.
@pytest.fixture(scope="session")
def mint_test_token():
    """A callable minting a JWT for the test's own org (a service account's unless
    `is_service_account=False`, a person's; an agent's that reads as the person who
    created it with `creator` and `reads_as_creator`), for tests that construct
    `Agent(...)` with their own identity:

        tok = mint_test_token(org="my-test-org", namespaces=["*"])
        async with Agent(org="my-test-org", ..., api_key=tok) as a: ...
    """
    from server.auth.jwt import mint_token

    def _mint(
        *,
        org: str,
        namespaces: list[str] | None = None,
        roles: list[str] | None = None,
        ttl_seconds: int = 600,
        subject: str = "test-suite",
        read_user_id: str | None = None,
        read_scope: str | None = None,
        is_service_account: bool = True,
        session_id: str | None = None,
        first_party: bool = False,
        aud_principal: str = "",
        creator: str | None = None,
        reads_as_creator: bool = False,
    ) -> str:
        return mint_token(
            subject=subject,
            org=org,
            namespaces=namespaces or ["*"],
            roles=roles or ["writer"],
            ttl_seconds=ttl_seconds,
            is_service_account=is_service_account,
            read_user_id=read_user_id,
            read_scope=read_scope,
            session_id=session_id,
            first_party=first_party,
            aud_principal=aud_principal,
            creator=creator,
            reads_as_creator=reads_as_creator,
        )

    return _mint
