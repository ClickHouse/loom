"""The backend of a worker an operator runs as a service.

A profile is a JSON file the operator mounts: `{"reader": <name>, ...}`, where the
other keys are that reader's configuration. Its digest is the SHA-256 of its canonical
JSON, the `profile_digest` an administrator approves when assigning a source, and the
worker claims only a source whose digest it holds. What a reader reaches comes from its
profile alone: the claim names no address, root or credential. A credential is sent only
to the profile's `origin`, as a bearer token: one a file the profile names holds, read
before each request (`credential_file`), or one the worker mints with the client
credentials the profile's `credential` block names (`client_credentials`). The profile
names files only, so its digest covers no secret. A profile may declare a `link_pattern`
(`link_pattern.check`), which its digest covers: the harness checks it on the recorded
fixtures, and the server resolves links through it once that check passed.
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import hashlib
import ipaddress
import os
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import httpx
from pydantic import ValidationError

from . import link_pattern
from ._mcp_transport import resolve_public_address
from ._startup import read_file, read_token
from ._syntax import ProfileRefused, canonical, https_origin, loads_once, loopback_http_origin
from .client_credentials import ClientCredentials, TokenSource
from .conformance.fake_upstream import NO_FAULTS, Faults, Recorded
from .conformance.harness import Subject
from .conformance.spec import Conformance
from .page_step import NO_STEP
from .readers.http_mapped import HttpSite
from .readers.mapped import Binder, MappedOperation, MappedSite, bound_reader
from .readers.mcp_mapped import McpBinder, McpSite
from .readers.sitemap import SitemapSite
from .readers.table import TableSource
from .sync_binding import SyncBinding
from .sync_types import ReaderError, SourceReader
from .upstream_http import Resolver, SiteTransport, Spacing

# The profiles one claim names at most, and the reader names.
MAX_PROFILES = 64
MAX_READERS = 16
# The bytes of one profile file read at most.
PROFILE_BYTES = 1024 * 1024
# A reader's name, as an assignment may spell it.
_READER = re.compile(r"[a-z][a-z0-9_]{0,31}")
# The profile's own keys: every other key is its reader's configuration.
PROFILE_OWN_KEYS = frozenset(
    {"reader", "origin", "credential_file", "credential", "conformance", "link_pattern"}
)
# The address a recorded origin's name resolves to. A reader asks only a public address,
# and no request reaches this one: the recorded epoch's transport answers each itself.
_RECORDED_ADDRESS = ipaddress.IPv6Address("2600::10")


class Upstream:
    """The one way a profile's credential leaves the worker: a request to the profile's
    origin. The token is read from the credential file before each request, or minted
    from the client credentials and kept until its refresh (`TokenSource`), and sent as
    a bearer token; no redirect is followed and the process's proxy settings are not
    read, so the credential reaches no other address. A profile without either sends
    none. `transport` and `resolve` are what a request and a mint are sent with and the
    token endpoint's name resolved with."""

    def __init__(
        self,
        origin: str,
        credential_file: Path | None,
        credential: ClientCredentials | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        resolve: Resolver = resolve_public_address,
    ) -> None:
        assert credential_file is None or credential is None  # checked by `parse_profile`
        self.origin = origin
        self._credential_file = credential_file
        self._credential = credential
        self._transport, self._resolve = transport, resolve
        # Built on the first request, so a profile that `--check` or `spec-check` only
        # parses builds no client and leaves nothing to close.
        self._client: httpx.AsyncClient | None = None
        self._tokens: TokenSource | None = None
        self._mint_transport = SiteTransport(transport)

    @property
    def sends_credential(self) -> bool:
        """Whether the profile names a credential file or client credentials."""
        return self._credential_file is not None or self._credential is not None

    def over(self, transport: httpx.AsyncBaseTransport) -> Upstream:
        """This origin and credential file, with every request sent through `transport`:
        the upstream of a reader that reads a recording. Client credentials are left out:
        a recording takes no token, and a mint would reach the token endpoint. The
        caller closes it."""
        return Upstream(self.origin, self._credential_file, transport=transport)

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
        await self._mint_transport.aclose()

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self.origin,
                transport=self._transport,
                follow_redirects=False,
                trust_env=False,
            )
        return self._client

    async def token(self, deadline: float, refused: str = "", /) -> str:
        """The bearer token for one request that ends by `deadline` (`upstream_http.Token`):
        the one the credential file holds now, or the client credentials' token, minted
        again when `refused` is the one held. A file that holds none, and a profile that
        names neither, raise `reconnect_required`."""
        if self._credential is not None:
            if self._tokens is None:
                # The process's one token source of the client credentials.
                self._tokens = TokenSource(
                    self._credential, transport=self._mint_transport.get(), resolve=self._resolve
                )
            return await self._tokens(deadline, refused)
        if self._credential_file is None:
            raise ReaderError("reconnect_required")
        try:
            return read_token(self._credential_file)
        except OSError:
            raise ReaderError("reconnect_required") from None

    async def get(self, path: str, *, deadline: float) -> httpx.Response:
        """The answer to a GET of `path`, which starts with one `/`. `deadline` is on
        the running loop's clock, and the call ends by it. An answer of 401 is asked
        once more when the token's source then holds another token. A failure raises
        `ReaderError`."""
        if not path.startswith("/") or path.startswith("//") or "\\" in path:
            raise ReaderError("protocol")
        bearer = await self.token(deadline) if self.sends_credential else ""
        answer = await self._get(path, bearer, deadline)
        if answer.status_code != 401 or not bearer:
            return answer
        fresh = await self.token(deadline, bearer)
        return answer if fresh == bearer else await self._get(path, fresh, deadline)

    async def _get(self, path: str, bearer: str, deadline: float) -> httpx.Response:
        headers = {"Authorization": f"Bearer {bearer}"} if bearer else {}
        left = deadline - asyncio.get_running_loop().time()
        if left <= 0:
            raise ReaderError("timeout")
        try:
            client = self._http()
            request = client.build_request("GET", path, headers=headers, timeout=left)
        except (httpx.InvalidURL, UnicodeError):
            # `InvalidURL`: a control character, or a path over the client's bound.
            # `UnicodeError`: a lone surrogate, which has no UTF-8 form.
            raise ReaderError("protocol") from None
        if str(request.url.copy_with(raw_path=b"/")).removesuffix("/") != self.origin:
            raise ReaderError("protocol")
        try:
            # The request's timeout bounds each read; the deadline bounds the call, so an
            # upstream that sends its answer a few bytes at a time does not hold the turn.
            async with asyncio.timeout_at(deadline):
                return await client.send(request)
        except (TimeoutError, httpx.TimeoutException):
            raise ReaderError("timeout") from None
        except httpx.HTTPError:
            raise ReaderError("upstream_unavailable") from None


@dataclass(frozen=True, repr=False)
class Profile:
    """One approved profile. `config` holds the reader's own keys: the file without
    `reader`, `origin`, `credential_file`, `credential`, `conformance` and
    `link_pattern`. `upstream` is None for a profile that names no origin, `conformance`
    for one that claims no word; `link_pattern` is '' for one that declares none. `name`
    is the file it was read from, '' for one read from no directory."""

    reader: str
    digest: str
    config: Mapping[str, Any]
    upstream: Upstream | None
    conformance: Conformance | None = None
    link_pattern: str = ""
    name: str = ""


class ProfileReader(Protocol):
    """One profile's reader, built when the process starts. One that holds a connection
    of its own has an `aclose`, which the backend awaits when it closes."""

    def reader(self, binding: SyncBinding) -> SourceReader:
        """The reader of one claimed source, or `ReaderError` with the code its turn
        ends on."""
        ...


class ReaderClass(Protocol):
    """A reader a service runs: called with a profile, it answers that profile's reader
    or raises `ValueError` for a profile it does not admit. `transport` and `resolve`
    take the network's place: what every request is sent with and the origin's name
    resolved with. Not `paced`, no request waits for a delay or a pace of the upstream.
    The conformance harness passes all three to read a recording, which answers each
    request at once."""

    def __call__(
        self,
        profile: Profile,
        *,
        transport: httpx.AsyncBaseTransport | None = ...,
        resolve: Resolver = ...,
        paced: bool = ...,
    ) -> ProfileReader: ...


# The mapped readers, whose profile holds a read mapping and whose every upstream call
# ends by its own deadline.
MAPPED_READERS: dict[str, type[MappedSite]] = {"mcp_mapped": McpSite, "http_mapped": HttpSite}
# The readers a service runs, by the name a profile and an assignment give them.
READERS: dict[str, ReaderClass] = {"sitemap": SitemapSite, "table": TableSource, **MAPPED_READERS}


def reader_classes(
    *, call_timeout_s: float, sleep: Callable[[float], Awaitable[None]]
) -> dict[str, ReaderClass]:
    """`READERS`, with each upstream call of a mapped reader ended `call_timeout_s`
    after it starts, and each wait of its pace waited with `sleep`."""
    timed = {
        name: functools.partial(mapped, call_timeout_s=call_timeout_s, sleep=sleep)
        for name, mapped in MAPPED_READERS.items()
    }
    return {**READERS, **timed}


def _credential(block: Any) -> ClientCredentials:
    """The profile's `credential` block; `ProfileRefused` naming the first key at fault,
    and never a value."""
    try:
        return ClientCredentials.model_validate(block)
    except ValidationError as e:
        error = e.errors(include_url=False, include_input=False)[0]
        where = "".join(f"[{p}]" if isinstance(p, int) else f".{p}" for p in error["loc"])
        message = error["msg"].removeprefix("Value error, ")
        raise ProfileRefused(f"a credential block: {message}", f"$.credential{where}") from None


def parse_profile(
    raw: bytes,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    resolve: Resolver = resolve_public_address,
) -> Profile:
    """The profile `raw` holds. Bytes `loads_once` refuses raise as it raises them, a key
    written twice as `WrittenTwice` at its key path, and JSON that is no profile raises
    `ProfileRefused`, naming the key. `transport` and `resolve` are what the upstream's
    requests and mints are sent with and the token endpoint's name resolved with."""
    document = loads_once(raw.decode("utf-8"))
    if not isinstance(document, dict):
        raise ProfileRefused("a profile is a JSON object", "$")
    reader, origin = document.get("reader"), document.get("origin")
    credential_file = document.get("credential_file")
    if not isinstance(reader, str) or not _READER.fullmatch(reader):
        raise ProfileRefused("a profile names its reader", "$.reader")
    encrypted = isinstance(origin, str) and https_origin(origin)
    if origin is not None and not (
        encrypted or (isinstance(origin, str) and loopback_http_origin(origin))
    ):
        raise ProfileRefused(
            "a profile's origin is https, or http at a loopback address", "$.origin"
        )
    # A credential is sent as a bearer token, so never over plain text.
    if credential_file is not None and not (
        isinstance(credential_file, str) and Path(credential_file).is_absolute() and encrypted
    ):
        raise ProfileRefused(
            "a credential file is an absolute path beside an https origin", "$.credential_file"
        )
    credential = None
    if "credential" in document:
        if credential_file is not None:
            raise ProfileRefused(
                "a profile names a credential file or a credential block, not both",
                "$.credential",
            )
        if not encrypted:
            raise ProfileRefused("a credential block sits beside an https origin", "$.credential")
        credential = _credential(document["credential"])
    conformance = None
    if "conformance" in document:
        try:
            conformance = Conformance.model_validate_json(canonical(document["conformance"]))
        except (ValidationError, ValueError, TypeError):
            raise ProfileRefused(
                "a profile's conformance block is malformed", "$.conformance"
            ) from None
    pattern = document.get("link_pattern", "")
    if not isinstance(pattern, str):
        raise ProfileRefused("a profile's link_pattern is a link with one {id}", "$.link_pattern")
    if pattern and (rule := link_pattern.check(pattern)) is not None:
        raise ProfileRefused(f"a profile's link_pattern breaks the {rule} rule", "$.link_pattern")
    upstream = None
    if origin is not None:
        upstream = Upstream(
            origin,
            Path(credential_file) if credential_file is not None else None,
            credential,
            transport=transport,
            resolve=resolve,
        )
    config = {key: value for key, value in document.items() if key not in PROFILE_OWN_KEYS}
    digest = hashlib.sha256(canonical(document)).hexdigest()
    return Profile(reader, digest, config, upstream, conformance, pattern)


async def _recorded_address(host: str) -> ipaddress.IPv6Address:
    return _RECORDED_ADDRESS


def load_profiles(directory: Path) -> dict[str, Profile]:
    """The profiles of `directory`, one a `*.json` file, by file name. A directory that
    cannot be listed raises `OSError`, a file that is no profile `ValueError` or
    `OSError`, and so do more profiles or reader names than a claim carries."""
    # `os.listdir` raises for a path that is absent, no directory or not readable; a
    # glob answers nothing for one, which would start a worker that claims nothing.
    profiles = {
        name: dataclasses.replace(
            parse_profile(read_file(directory / name, PROFILE_BYTES)), name=name
        )
        for name in sorted(os.listdir(directory))
        if name.endswith(".json")
    }
    digests = {profile.digest for profile in profiles.values()}
    readers = {profile.reader for profile in profiles.values()}
    if len(digests) > MAX_PROFILES or len(readers) > MAX_READERS:
        raise ValueError("more profiles or readers than a claim names")
    return profiles


def _reader_of(reader: ReaderClass, profile: Profile) -> ProfileReader:
    """`reader` of `profile`. A refusal names the profile's file."""
    try:
        return reader(profile)
    except ProfileRefused as refused:
        if not profile.name:
            raise
        named = f"{profile.name}: {refused}"
        raise ProfileRefused(named, refused.where, code=refused.code) from None


class ServiceBackend:
    """`SyncBackend` over the profiles a service holds. Each profile whose reader has a
    class in `readers` is built here, so a profile its reader does not admit raises
    `ValueError` before the first claim, and one that breaks its table contract
    `ProfileRefused` with the rule's code, whose message names the profile's file."""

    def __init__(
        self, profiles: Iterable[Profile], readers: Mapping[str, ReaderClass] = READERS
    ) -> None:
        self._profiles = {profile.digest: profile for profile in profiles}
        self._readers = readers
        self._built = {
            digest: _reader_of(readers[profile.reader], profile)
            for digest, profile in self._profiles.items()
            if profile.reader in readers
        }

    @property
    def readers(self) -> list[str]:
        """The reader names a claim lists."""
        return sorted({profile.reader for profile in self._profiles.values()})

    @property
    def digests(self) -> list[str]:
        """The profile digests a claim lists."""
        return sorted(self._profiles)

    async def aclose(self) -> None:
        for built in self._built.values():
            close = getattr(built, "aclose", None)
            if close is not None:
                await close()
        for profile in self._profiles.values():
            if profile.upstream is not None:
                await profile.upstream.aclose()

    async def bind(self, binding: SyncBinding) -> SourceReader:
        profile = self._profiles.get(binding.profile_digest)
        # The source was approved on another profile, or on this one for another reader.
        if profile is None or profile.reader != binding.reader:
            raise ReaderError("mapping_changed")
        built = self._built.get(binding.profile_digest)
        if built is None:
            raise ReaderError("tool_not_allowed")
        return built.reader(binding)

    async def still_bound(self, binding: SyncBinding) -> bool:
        return binding.profile_digest in self._profiles

    def link_pattern(self, binding: SyncBinding) -> str:
        """The link pattern the bound profile declares; '' for none."""
        profile = self._profiles.get(binding.profile_digest)
        return profile.link_pattern if profile is not None else ""

    def declared_contract(self, binding: SyncBinding) -> dict[str, Any] | None:
        """The contract the bound profile's `conformance` block declares; None for none."""
        profile = self._profiles.get(binding.profile_digest)
        conformance = profile.conformance if profile is not None else None
        if conformance is None or conformance.contract is None:
            return None
        return conformance.contract.wire()

    def qualification_plan(self, binding: SyncBinding) -> Subject | None:
        """The bound profile as the conformance harness qualifies it: over a recorded
        epoch, a new reader of the profile whose requests the epoch answers with no
        delay or pace between them, bound to the container item the recording lists,
        asking no failing listing page again and, for a mapped profile, reading its clock
        at the recording's time; live, the reader `bind` answers. A mapped profile's live
        operations call the recorded epoch through such a reader class, and the upstream
        itself through the profile's own, at the pace of its readers. A replayed reader's
        profile has an `upstream` that sends to the recording too, so a reader that sends
        its credential through it reaches no origin, and mints no token. A tool recording
        holds the tool calls, not the HTTP exchanges of a session, so an `mcp_mapped`
        profile's reader and live operations call the recorded tools instead, as a host's
        qualification does. The report names the API version a mapped profile's mapping
        was reviewed against. None for a profile with no `conformance` block, or whose
        reader this service does not run."""
        profile = self._profiles.get(binding.profile_digest)
        site = self._built.get(binding.profile_digest)
        if profile is None or profile.conformance is None or site is None:
            return None
        reader_class = self._readers[profile.reader]
        tools = site if isinstance(site, McpSite) else None
        # What the replayed readers hold, closed once the harness is done with them.
        held: list[Upstream | ProfileReader] = []

        def replay(upstream: Recorded, faults: Faults) -> ProfileReader:
            """The profile's reader class over the recorded epoch `upstream`."""
            transport = upstream.transport(faults)
            replayed = profile
            if profile.upstream is not None:
                recorded = profile.upstream.over(transport)
                held.append(recorded)
                replayed = dataclasses.replace(profile, upstream=recorded)
            built = reader_class(
                replayed, transport=transport, resolve=_recorded_address, paced=False
            )
            held.append(built)
            return built

        async def make_reader(upstream: Recorded | None, faults: Faults) -> SourceReader:
            if upstream is None:
                return await self.bind(binding)
            # The recording lists its own container item. A replayed listing asks no
            # failing page again: the smaller page is not in the recording, and the
            # harness fails a word on any request the recording does not hold.
            scope = (upstream.scope,) if upstream.scope else binding.items
            scoped = dataclasses.replace(binding, items=scope, page_step=NO_STEP)
            # A mapped reader reads its clock at the recording's time, as beside a host:
            # a changed-since listing then names the time the recording asked.
            if tools is not None:
                binder = McpBinder(tools.mapping, upstream.caller(faults))
                unpaced = Spacing(timeout_s=tools.call_timeout_s)
                return bound_reader(
                    tools.mapping, binder, scoped, now=upstream.now, spacing=unpaced
                )
            replayed = replay(upstream, faults)
            if isinstance(replayed, MappedSite):
                return replayed.reader(scoped, now=upstream.now)
            return replayed.reader(scoped)

        async def aclose() -> None:
            # A reader class closes before the upstream it was built on.
            while held:
                close = getattr(held.pop(), "aclose", None)
                if close is not None:
                    await close()

        live_ops: tuple[MappedOperation, ...] = ()
        if isinstance(site, MappedSite):
            mapped = site

            def binder_of(upstream: Recorded | None) -> Binder:
                if upstream is None:
                    return mapped.turn_binder()
                if tools is not None:
                    return McpBinder(tools.mapping, upstream.caller())
                recorded = replay(upstream, NO_FAULTS)
                assert isinstance(recorded, MappedSite)  # the class that built `mapped`
                return recorded.turn_binder()

            live_ops = tuple(
                MappedOperation(op, mapped.mapping, binder_of, spacing=mapped.spacing)
                for op in mapped.mapping.live_ops
            )
        service = profile.upstream is not None and profile.upstream.sends_credential
        return Subject(
            spec_digest=profile.digest,
            conformance=profile.conformance,
            make_reader=make_reader,
            credential_mode="service" if service else "none",
            live_ops=live_ops,
            # A mapped reader names the API version its mapping was reviewed against.
            api_version=site.api_version if isinstance(site, MappedSite) else "",
            aclose=aclose,
            link_pattern=profile.link_pattern,
        )
