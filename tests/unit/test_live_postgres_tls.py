"""A Postgres connection goes to the address vetted for the registration's host, and its
TLS checks the certificate against the host's name, not the address: the driver passes
the address it connects to as the server's name, which the context replaces. Proved
through the driver's own TLS upgrade, under each event loop the server runs on."""

from __future__ import annotations

import asyncio
import datetime
import ssl
from collections.abc import Callable
from pathlib import Path

import asyncpg
import pytest
import uvloop
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from server.live.app.engines import postgres
from server.live.domain.model import SourceRow
from tests.fixtures.live.postgres import pg_source_row, postgres_registration

LOOPS: dict[str, Callable[[], asyncio.AbstractEventLoop]] = {
    "asyncio": asyncio.new_event_loop,
    "uvloop": uvloop.new_event_loop,
}


def _certificate(
    name: str,
    key: ec.EllipticCurvePrivateKey,
    signed_by: tuple[x509.Certificate, ec.EllipticCurvePrivateKey] | None = None,
) -> x509.Certificate:
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    issuer, issuer_key = (signed_by[0].subject, signed_by[1]) if signed_by else (subject, key)
    now = datetime.datetime.now(datetime.UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=signed_by is None, path_length=None), critical=True)
    )
    if signed_by:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False
        ).add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
    return builder.sign(issuer_key, hashes.SHA256())


@pytest.fixture(scope="module")
def certs(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path, Path]:
    """(the authority's bundle, the certificate of `live.test` it signed, its key)."""
    directory = tmp_path_factory.mktemp("pg-tls")
    pem = serialization.Encoding.PEM
    authority_key, host_key = (
        ec.generate_private_key(ec.SECP256R1()),
        ec.generate_private_key(ec.SECP256R1()),
    )
    authority = _certificate("a test authority", authority_key)
    leaf = _certificate("live.test", host_key, signed_by=(authority, authority_key))
    files = {
        "authority.pem": authority.public_bytes(pem),
        "host.crt": leaf.public_bytes(pem),
        "host.key": host_key.private_bytes(
            pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ),
    }
    for name, data in files.items():
        (directory / name).write_bytes(data)
    return directory / "authority.pem", directory / "host.crt", directory / "host.key"


async def _handshake(host: str, certs: tuple[Path, Path, Path]) -> tuple[str | None, list[str]]:
    """Connect as the runner does to a server on 127.0.0.1 that answers the driver's TLS
    request and then the handshake: (the name the client sent, the server's outcome)."""
    authority, crt, key = certs
    server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_tls.load_cert_chain(crt, key)
    sent: list[str | None] = [None]
    outcome: list[str] = []

    def sni(sslobj: ssl.SSLObject, name: str | None, ctx: ssl.SSLContext) -> None:
        sent[0] = name

    server_tls.sni_callback = sni

    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readexactly(8)  # SSLRequest
        writer.write(b"S")
        await writer.drain()
        try:
            await writer.start_tls(server_tls)
            outcome.append("handshake")
        except (ssl.SSLError, ConnectionError):
            outcome.append("refused")
        writer.close()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    client_tls = postgres._tls(host)
    client_tls.load_verify_locations(authority)
    try:
        await asyncpg.connect(
            host="127.0.0.1", port=port, user="u", password="p", ssl=client_tls, timeout=5
        )
    except ssl.SSLCertVerificationError:
        outcome.append("verification failed")
    except (ConnectionError, OSError, asyncpg.PostgresError, asyncpg.InterfaceError):
        pass  # the server closes after the handshake: the login never runs
    finally:
        server.close()
        await server.wait_closed()
    return sent[0], outcome


@pytest.mark.parametrize("loop", sorted(LOOPS))
def test_the_host_name_is_checked_on_a_pinned_address(
    loop: str, certs: tuple[Path, Path, Path]
) -> None:
    with asyncio.Runner(loop_factory=LOOPS[loop]) as runner:
        sent, outcome = runner.run(_handshake("live.test", certs))
        assert (sent, outcome) == ("live.test", ["handshake"])
        sent, outcome = runner.run(_handshake("other.test", certs))
        assert sent == "other.test"
        assert "verification failed" in outcome and "handshake" not in outcome


def test_a_connection_goes_to_the_address_with_the_host_name_for_tls() -> None:
    row = pg_source_row(postgres_registration())
    args = postgres._connect_args(row, "pg.example.com", "203.0.113.9", "secret")
    assert (args["host"], args["port"], args["user"], args["database"]) == (
        "203.0.113.9",
        5432,
        "loom_reader",
        "app",
    )
    assert args["ssl"].server_name == "pg.example.com"
    assert args["ssl"].verify_mode == ssl.CERT_REQUIRED and args["ssl"].check_hostname
    assert args["statement_cache_size"] == 0
    assert args["server_settings"] == {
        "application_name": "loom-live",
        "standard_conforming_strings": "on",
    }
    plain_row: SourceRow = pg_source_row(postgres_registration(), secure=0)
    plain = postgres._connect_args(plain_row, "localhost", "127.0.0.1", "secret")
    assert plain["ssl"] is False
