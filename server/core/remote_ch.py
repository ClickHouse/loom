"""Connections to a ClickHouse that is not the deployment's own, pinned to a vetted address
where the caller has one and by name where it has none, and why one failed."""

import contextlib
from typing import Any, Literal

import aiohttp
from clickhouse_connect.driver.asyncclient import AsyncClient
from clickhouse_connect.driver.exceptions import DatabaseError, OperationalError

from server.core.schema.preflight import AUTH_FAILED
from server.settings import settings


def _hold_sessions(client: AsyncClient, *, direct: bool) -> None:
    """Make every request of `client` go to the address the client was built for: sent
    with `allow_redirects=False`, and with no proxy when `direct`. The driver has an
    option for neither and sends through aiohttp, which follows a redirect unless the
    request says otherwise. So the request method of each session is wrapped where the
    driver opens one, at start-up and each time it replaces its connections, which it
    does by itself once they reach their age. A driver without that factory raises here,
    and `tests/unit/test_remote_ch_follows_no_redirect.py` fails for one that sends
    another way."""
    backend = client._backend
    open_session = backend._new_session

    def held() -> aiohttp.ClientSession:
        session = open_session()
        request = session._request

        async def send(method: str, str_or_url: Any, **kwargs: Any) -> aiohttp.ClientResponse:
            kwargs.update(allow_redirects=False)
            if direct:
                kwargs.update(proxy=None)
            return await request(method, str_or_url, **kwargs)

        session._request = send  # type: ignore[method-assign]
        return session

    backend._new_session = held  # type: ignore[method-assign]


async def driver_client(
    *, host: str, port: int, secure: bool, server_host_name: str | None = None, **arguments: Any
) -> AsyncClient:
    """The one constructor of an async clickhouse-connect client for a ClickHouse that is not
    the deployment's own (a tracker host, a query-history source, a live source, a record
    database); `blocking_client` builds a blocking one. It takes the keywords of the
    driver's client class, with `secure` in place of `interface`, and for the keywords its
    callers pass it builds the client the driver's factory builds, except that the client's
    requests go to `host` and no further (`tests/unit/test_remote_ch_follows_no_redirect.py`
    compares the two). A redirect is an answer with its status, which fails the statement:
    the address it names passed no host check. With a `server_host_name`, `host` is a vetted
    address, and a plain connection to it goes through no proxy the environment names: the
    proxy would read the credential and reach the address from its own network."""
    # As the driver's factory reads them: TLS when asked for and on its two TLS ports, and
    # no session unless the caller asks for one.
    tls = bool(secure) or int(port) in (443, 8443)
    client = AsyncClient(
        interface="https" if tls else "http",
        host=host,
        port=int(port),
        server_host_name=server_host_name,
        **{"autogenerate_session_id": False, **arguments},
    )
    # The factory sends a client's start-up statements before it returns the client. This
    # builds the class, holds its sessions, and then enters it, which sends them.
    _hold_sessions(client, direct=server_host_name is not None and not tls)
    entered = await client.__aenter__()
    # The session the start-up statements went through is one `_hold_sessions` wrapped. A
    # driver that opens its sessions some other way gets no client at all.
    session = client._backend.session
    if session is None or "_request" not in vars(session):
        await client.close()
        raise RuntimeError("the ClickHouse driver opened a session this client does not hold")
    return entered


# The keywords that shape the driver's own pool. With a pool passed in, the driver applies
# none of them, so `blocking_client` refuses them rather than drop them.
_POOL_KEYWORDS = frozenset(
    {
        "ca_cert",
        "client_cert",
        "client_cert_key",
        "dedicated_pool",
        "http_proxy",
        "https_proxy",
        "pool_mgr",
        "server_host_name",
        "verify",
    }
)


def blocking_client(*, host: str, port: int, secure: bool, **arguments: Any) -> Any:
    """The blocking clickhouse-connect client of a ClickHouse a URL names, which a thread
    reads: an absorb's source, which a platform admin names in `instance.absorb` and the
    worker opens after the outbound host gate, and the ClickHouse servers a deployment
    move copies between. It takes the keywords of the driver's factory but those that
    shape its pool, and the factory builds it on a pool of its own, whose every request is
    sent with `redirect=False`: a redirect is an answer with its status, which fails the
    statement, from the first statement on. The client owns its connection pool, so
    closing the client closes it; each caller closes the clients it opens. It connects by
    name, through the proxy the environment names as the async client reads it,
    `HTTPS_PROXY` over TLS and `HTTP_PROXY` on a plain connection, never `ALL_PROXY`; the
    driver's own blocking factory also takes `HTTP_PROXY` over TLS when `HTTPS_PROXY` is
    unset (`tests/unit/test_remote_ch_follows_no_redirect.py`)."""
    import clickhouse_connect
    from clickhouse_connect.driver import httputil

    if shaping := sorted(_POOL_KEYWORDS & arguments.keys()):
        raise TypeError(f"blocking_client builds its own pool: {', '.join(shaping)}")
    # As the driver's factory reads them: TLS when asked for and on its two TLS ports.
    scheme = "https" if bool(secure) or int(port) in (443, 8443) else "http"
    proxy = httputil.check_env_proxy(scheme, host, int(port))
    if scheme == "https":
        pool = httputil.get_pool_manager(https_proxy=proxy)
    else:
        pool = httputil.get_pool_manager(http_proxy=proxy)
    send = pool.urlopen

    def held(method: str, url: str, redirect: bool = True, **kw: Any) -> Any:
        return send(method, url, redirect=False, **kw)

    pool.urlopen = held
    try:
        client: Any = clickhouse_connect.get_client(
            host=host, port=int(port), secure=secure, pool_mgr=pool, **arguments
        )
    except BaseException:
        # Cleared and out of the driver's list of pools; the start's error is the one to
        # report, so a failure to close is not raised over it.
        with contextlib.suppress(Exception):
            httputil._close_pool_manager(pool)
        raise
    # The driver closes only a pool it built; this one is the client's alone.
    client._backend.owns_pool_manager = True
    return client


async def connect(
    host: str,
    *,
    address: str,
    port: int,
    secure: bool,
    database: str,
    user: str,
    password: str,
    client_name: str,
    send_receive_timeout: int,
    query_settings: dict[str, Any] | None = None,
    readonly: int | None = 2,
) -> Any:
    """The read-only clickhouse-connect client of another ClickHouse (a tracker host,
    a query-history source, a live source). With a vetted `address` the client connects
    to it and keeps `host` as the Host header, TLS SNI and the certificate name, so a DNS
    answer that changes after the vet cannot point it elsewhere; with none it connects by
    name. `readonly` is sent with every statement; None sends none, for a user the target
    holds at `readonly = 1`, which refuses a statement that sets it. The default, 2, allows
    SELECT only, no DDL and no writes, but lets a statement set settings: `readonly = 1`
    also refuses the `remoteSecure` table function a tracker host's `version_history` and
    `checks` views are built on ("Cannot execute query in readonly mode")."""
    settings_ = dict(query_settings or {})
    if readonly is not None:
        settings_ = {"readonly": readonly, **settings_}
    return await driver_client(
        host=address or host,
        server_host_name=host if address else None,
        port=int(port),
        username=user,
        password=password,
        database=database,
        secure=bool(secure),
        connect_timeout=settings.tracker_source_connect_timeout_s,
        send_receive_timeout=send_receive_timeout,
        compress=True,
        client_name=client_name,
        settings=settings_,
        # No session: a session runs one statement at a time (373), and the live checklist
        # reads its objects at once on one client.
        autogenerate_session_id=False,
    )


def failure(e: BaseException) -> Literal["auth", "unreachable"] | None:
    """Why another ClickHouse failed a statement: "auth" when it refused the login,
    "unreachable" when no answer came, None for anything else. Read from the driver's
    exception type and ClickHouse's code only: the driver's text names the account and the
    address, and can hold a credential."""
    if isinstance(e, TimeoutError):  # the caller's own deadline on the connection or a read
        return "unreachable"
    if isinstance(e, DatabaseError) and e.code in AUTH_FAILED:
        return "auth"
    # The driver raises OperationalError from its transport's error for an address with no
    # route, a refused or dropped connection, a failed TLS handshake and a timeout. A
    # proxy's status, a redirect and the server's own states have no such cause.
    if isinstance(e, OperationalError) and isinstance(
        e.__cause__, aiohttp.ClientConnectionError | TimeoutError
    ):
        return "unreachable"
    return None
