"""A mail server on the loopback address for a test whose own Loom server sends mail.

It offers STARTTLS under a certificate of its own, as Loom sends nothing over `smtp://`
in the clear, and keeps every message it takes. The Loom server trusts the certificate
through `SSL_CERT_FILE` (`env`), which its default TLS context reads.
"""

from __future__ import annotations

import ipaddress
import socket
import socketserver
import ssl
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from email import message_from_bytes, policy
from email.message import EmailMessage
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID


def _certificate(home: Path) -> tuple[Path, Path]:
    """A self-signed certificate for 127.0.0.1 and its key."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "smtp sink")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = home / "smtp-sink.crt", home / "smtp-sink.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, tls: ssl.SSLContext) -> None:
        super().__init__(("127.0.0.1", 0), _Session)
        self.tls = tls
        self.messages: list[EmailMessage] = []


class _Session(socketserver.BaseRequestHandler):
    """One SMTP session: EHLO, STARTTLS, EHLO again, then MAIL, RCPT and DATA."""

    server: _Server

    def handle(self) -> None:
        conn: socket.socket = self.request
        conn.settimeout(10)
        reader = conn.makefile("rb")
        conn.sendall(b"220 sink ESMTP\r\n")
        encrypted = False
        while line := reader.readline():
            verb = line.split(b" ", 1)[0].strip().upper()
            if verb == b"EHLO":
                conn.sendall(b"250 sink\r\n" if encrypted else b"250-sink\r\n250 STARTTLS\r\n")
            elif verb == b"STARTTLS":
                conn.sendall(b"220 go ahead\r\n")
                conn = self.server.tls.wrap_socket(conn, server_side=True)
                reader = conn.makefile("rb")
                encrypted = True
            elif verb == b"DATA":
                conn.sendall(b"354 end with a lone dot\r\n")
                body = bytearray()
                while (chunk := reader.readline()) not in (b".\r\n", b""):
                    body += chunk[1:] if chunk.startswith(b"..") else chunk
                message = message_from_bytes(bytes(body), policy=policy.default)
                self.server.messages.append(message)  # type: ignore[arg-type]
                conn.sendall(b"250 queued\r\n")
            elif verb == b"QUIT":
                conn.sendall(b"221 bye\r\n")
                return
            else:  # MAIL, RCPT, RSET, NOOP
                conn.sendall(b"250 ok\r\n")


class SmtpSink:
    def __init__(self, server: _Server, cert: Path) -> None:
        self._server = server
        self.url = f"smtp://127.0.0.1:{server.server_address[1]}"
        # What the Loom server's environment needs to send here.
        self.env = {
            "LOOM_SMTP_URL": self.url,
            "LOOM_MAIL_FROM": "Loom <loom@example.com>",
            "SSL_CERT_FILE": str(cert),
        }

    @property
    def messages(self) -> list[EmailMessage]:
        return list(self._server.messages)


@contextmanager
def smtp_sink(home: Path) -> Iterator[SmtpSink]:
    cert, key = _certificate(home)
    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    tls.load_cert_chain(cert, key)
    server = _Server(tls)
    thread = threading.Thread(target=server.serve_forever, name="smtp-sink", daemon=True)
    thread.start()
    try:
        yield SmtpSink(server, cert)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
