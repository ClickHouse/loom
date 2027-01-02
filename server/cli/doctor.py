"""`loom doctor` and `loom report`: the pre-boot and live checks, the
problem list /v1/health carries, and the report body."""

from __future__ import annotations

import argparse
import functools
import json
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from server import __version__
from server.cli._ch import connect_declared, disconnect, reads
from server.core.ch_names import database, qualify, quote

if TYPE_CHECKING:
    from datetime import datetime

    from server.core.object_store import ReplicaRule
    from server.embedding.embedder import SavedEmbedder


def _version() -> str:
    return __version__


# Doctor grades. PASS and WARN exit 0; only FAIL exits 1 —
# a warning is a configuration the operator should look at, not a broken boot.
PASS, WARN, FAIL = "PASS", "WARN", "FAIL"


def _bounded_int(low: int, high: int) -> Callable[[str], int]:
    """An argparse type: an integer from `low` to `high`; outside them argparse exits 2
    with the range."""

    def parse(text: str) -> int:
        try:
            value = int(text)
        except ValueError:
            raise argparse.ArgumentTypeError(f"not an integer: {text!r}") from None
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"must be between {low} and {high}")
        return value

    return parse


def _grade(ok: bool) -> str:
    return PASS if ok else FAIL


def dev_jwt_secret_warning() -> str | None:
    """The one sentence `loom mint-token` prints to stderr and `loom doctor`
    grades WARN when the signing secret is the checked-in dev default while
    auth is on. ``None`` when there is nothing to say: a real
    secret, or single-user mode (no bearer is checked, so the secret is moot)."""
    from server.settings import DEV_JWT_SECRET, settings

    if not settings.auth_actually_required():
        return None
    if not settings.jwt_secret_is_dev_default():
        return None
    return (
        f"LOOM_JWT_SECRET is the dev default ({DEV_JWT_SECRET!r}) with auth on — "
        "anyone who has read this repo can mint tokens this server accepts. "
        "Set LOOM_JWT_SECRET before exposing it."
    )


def _doctor_llm_provider_check() -> tuple[str, str, str]:
    """The `llm_provider` doctor line.

    PASS names the resolved provider/model and the evidence behind it (an
    explicit LOOM_LLM_PROVIDER, the model name, or the key present). WARN when
    the provider is keyed but its key is not in the environment: an inferred
    `openai` from `LOOM_LLM_MODEL=gpt-6-luna` with no OPENAI_API_KEY runs
    extraction on the fake client and yields zero facts. An explicit `fake` is
    a PASS: the operator chose it, and so is `none`, which runs no server-side LLM job.
    """
    from server.core.llm_provider import KEY_ENV_BY_PROVIDER
    from server.llm.client import provider_key_missing
    from server.settings import settings

    provider, model = settings.llm_provider, settings.llm_model
    how = (
        f"inferred from {settings.llm_provider_source()}"
        if settings.llm_provider_inferred()
        else "set by LOOM_LLM_PROVIDER"
    )
    if provider == "vertex":
        how += ", uses Google Application Default Credentials"
    if settings.llm_disabled():
        # Ask AI runs on its own provider, which `none` leaves as it is.
        assistant = (
            f"; Ask AI still calls {settings.assistant_model or 'its model'} on "
            f"LOOM_ASSISTANT_PROVIDER={settings.assistant_provider}"
            if settings.assistant_provider
            else ""
        )
        return (
            "llm_provider",
            PASS,
            f"none ({how}): unless an LLM saved in Models & keys is in force, no "
            "server-side LLM job runs; extraction, entity tagging, conflict resolution and "
            f"answer synthesis are off, and the per-job model settings are unused{assistant}",
        )
    if provider_key_missing(provider):
        key_env = KEY_ENV_BY_PROVIDER.get(provider, "its API key")
        return (
            "llm_provider",
            WARN,
            f"{provider} ({how}) but {key_env} is not set — extraction and "
            "memory.ask run on the fake LLM and extract nothing. Set "
            f"{key_env}, or LOOM_LLM_PROVIDER=fake to make the fake explicit.",
        )
    return ("llm_provider", PASS, f"{provider} / {model} ({how})")


def _doctor_token_encoder_check(ch_ok: bool) -> tuple[str, str, str]:
    """The `token_encoder` line: FAIL where the served embedder counts its inputs with
    cl100k and that encoding does not load, as the server then refuses to start
    (`boot.require_embedder`). The served embedder is the saved configuration's, with its
    own provider, where one serves and ClickHouse answered, else the environment's."""
    from server.embedding._provider import encoder_refusal
    from server.embedding.embedder import CL100K_PROVIDERS, served_provider
    from server.settings import settings

    saved = _doctor_models_served().saved_embedder if ch_ok else None
    model, provider = (
        (saved.model, saved.provider) if saved else (settings.embedding_model, served_provider())
    )
    if provider not in CL100K_PROVIDERS:
        return ("token_encoder", PASS, f"not used: {model} does not count with cl100k")
    if refusal := encoder_refusal():
        return ("token_encoder", FAIL, str(refusal))
    return ("token_encoder", PASS, f"cl100k loaded for {model}")


# The erasure saga's ClickStack leg matches OTel rows by a Map
# value (`Attributes['loom.namespace'] = …`); a `mapValues(...)` bloom filter
# turns that from a full scan into a granule read. The collector's default
# logs/traces tables carry one, the metrics tables do not, so an erasure can
# read GiBs of metrics to find its own footprint.


def _ch_http_param(value: Any) -> str:
    """A query parameter as the HTTP interface reads it: a scalar is its text,
    an array is ClickHouse's own literal — `['a','b']`, single quotes,
    backslash-escaped — not JSON (a JSON-encoded Array(String) answers 400)."""
    if isinstance(value, (list, tuple)):
        items = ("'" + str(v).replace("\\", "\\\\").replace("'", "\\'") + "'" for v in value)
        return "[" + ",".join(items) + "]"
    return str(value)


def _doctor_ch_endpoint(settings: Any) -> tuple[str, tuple[str, str] | None]:
    """The ClickHouse HTTP base URL and basic-auth pair the doctor probes with
    (no pair without a password), resolved as the server's client resolves
    them: an unset `ch_secure` means HTTPS on 8443 only."""
    from server.core.ch_target import ch_secure

    secure = ch_secure(settings)
    base = f"{'https' if secure else 'http'}://{settings.ch_host}:{settings.ch_port}"
    auth = (str(settings.ch_user), str(settings.ch_password)) if settings.ch_password else None
    return base, auth


def _doctor_ch_query(
    settings: Any, sql: str, params: dict[str, Any], *, timeout_s: float = 10.0
) -> list[dict[str, Any]]:
    """One read-only statement over the HTTP interface, JSONEachRow rows, waited for
    `timeout_s`; the doctor runs before boot and holds no client. It carries the same
    `log_comment` a CHClient query would (`cli.doctor`), as a URL setting."""
    import json as _json

    import httpx

    from server.core.ch import query_settings

    base, auth = _doctor_ch_endpoint(settings)
    query = {k: str(v) for k, v in query_settings().items()}
    query.update({f"param_{k}": _ch_http_param(v) for k, v in params.items()})
    with httpx.Client(timeout=timeout_s) as c:
        r = c.post(
            f"{base}/", params=query, content=qualify(sql), auth=auth or httpx.USE_CLIENT_DEFAULT
        )
    r.raise_for_status()
    return [_json.loads(line) for line in r.text.splitlines() if line.strip()]


def _doctor_otel_erasure_index_check(settings: Any) -> tuple[str, str, str]:
    """The `otel_erasure_index` doctor line: WARN naming every
    OTel metrics table in the ClickStack database without a
    `mapValues(Attributes)` skip index — each erasure full-scans it. PASS
    when the leg is off or every table present carries the index."""
    from server.erasure.store.health import OTEL_INDEX_SQL, OTEL_METRICS_TABLES

    db = str(settings.clickstack_database)
    if not db:
        return ("otel_erasure_index", PASS, "skipped (LOOM_CLICKSTACK_DATABASE unset)")
    try:
        rows = _doctor_ch_query(
            settings,
            OTEL_INDEX_SQL + " FORMAT JSONEachRow",
            {"db": db, "tables": list(OTEL_METRICS_TABLES)},
        )
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("otel_erasure_index", WARN, f"could not read system.data_skipping_indices: {e}")
    missing = sorted(str(r["name"]) for r in rows if not int(r.get("n") or 0))
    if not missing:
        return (
            "otel_erasure_index",
            PASS,
            f"{len(rows)} metrics table(s) carry mapValues(Attributes)",
        )
    return (
        "otel_erasure_index",
        WARN,
        f"{db}.{', '.join(missing)} have no mapValues(Attributes) bloom filter — every "
        "erasure full-scans them (GiBs per saga). Fix: see ClickStack erasure index in "
        "docs/operations/maintenance.md "
        "(ALTER TABLE … ADD INDEX idx_attr_value mapValues(Attributes) TYPE bloom_filter, "
        "then MATERIALIZE INDEX).",
    )


def _doctor_ch_reachable(settings: Any, ch_host: str) -> tuple[bool, str]:
    """Whether ClickHouse answers /ping at LOOM_CH_HOST, and what to print."""
    from server.core.schema.preflight import host_problem

    if problem := host_problem(ch_host):
        return False, problem
    base, auth = _doctor_ch_endpoint(settings)
    try:
        import httpx

        # 10s covers serverless cold-start without dragging out a real
        # outage's failure feedback.
        with httpx.Client(timeout=10.0) as c:
            r = c.get(f"{base}/ping", auth=auth)
    except Exception as e:  # noqa: BLE001 — doctor reports any probe failure
        # The probed host is the first thing an operator needs on a
        # timeout: it tells a wrong `.env` from a blocked path.
        return False, f"{base} → {type(e).__name__}: {e}"
    ok = r.status_code == 200
    return ok, f"{base} → HTTP {r.status_code}" + ("" if ok else " (expected 200)")


def _doctor_preflight_check() -> tuple[str, str, str]:
    """The `clickhouse_preflight` line: FAIL with the fix where boot would
    refuse this ClickHouse; WARN, with every reason, when boot will create the
    database (the doctor never does), a fail-soft system table is unreadable or the
    next migration would refuse; PASS otherwise. A missing Keeper has its own line."""
    from server.core.schema import preflight
    from server.settings import settings

    try:
        server = preflight.require_ready(
            need="server",
            create_database=False,
            migrates=settings.boot_migrate,
        )
    except preflight.PreflightError as e:
        return ("clickhouse_preflight", FAIL, str(e))
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("clickhouse_preflight", FAIL, f"{type(e).__name__}: {e}")
    warnings = []
    if not server.database:
        warnings.append(f"database {quote(database())} does not exist yet; boot will create it")
    if line := preflight.warnings(server):
        warnings.append(line)
    if not warnings:
        return (
            "clickhouse_preflight",
            PASS,
            f"ClickHouse {server.version}, database {quote(database())} and its grants in place",
        )
    return ("clickhouse_preflight", WARN, f"ClickHouse {server.version}: " + "; ".join(warnings))


def _doctor_clickhouse_version() -> tuple[str, str, str]:
    """The `clickhouse_version` line: the oldest replica's version against Loom's floor.
    Below the floor `clickhouse_preflight` fails with the same sentence; this line is
    the one the upgrade notes name."""
    from server.core.schema import preflight

    try:
        version = preflight.read_oldest_version()
    except preflight.PreflightError as e:
        return ("clickhouse_version", FAIL, str(e))
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("clickhouse_version", FAIL, f"{type(e).__name__}: {e}")
    if refusal := preflight.floor_refusal(version):
        return ("clickhouse_version", FAIL, refusal)
    return (
        "clickhouse_version",
        PASS,
        f"ClickHouse {version} on every replica; floor {preflight.floor_of(version)}",
    )


def _doctor_keyring_check(settings: Any) -> tuple[str, str, str]:
    """The `signing_keyring` doctor line, read with this host's root secret:
    the kid that signs, kids that do not unseal here, and whether the
    keyring was recorded under another root (`server.auth.keyring`). Under the
    Postgres authority the keyring is read from Postgres."""
    from datetime import datetime

    from server.auth import keyring, pg_keyring
    from server.core import pg, secrets_at_rest

    if pg.enabled():
        try:
            rows = _doctor_pg_read(pg_keyring.rows)
        except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
            why = _read_failure(e, _DOCTOR_PG_READ_S)
            return ("signing_keyring", WARN, f"could not read loom.signing_keys in Postgres: {why}")
    else:
        try:
            rows = _doctor_ch_query(settings, keyring.READ_SQL + " FORMAT JSONEachRow", {})
        except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
            return ("signing_keyring", WARN, f"could not read loom.signing_keys: {e}")
        for r in rows:
            r["activate_at"] = datetime.fromisoformat(r["activate_at"])
            r["server_now"] = datetime.fromisoformat(r["server_now"])
            r["retired"] = bool(int(r["retired"]))
    st = keyring.status(rows)
    problems = []
    if st["root_row"] == "other":
        problems.append("LOOM_JWT_SECRET here is not the root the keyring was recorded under")
    if st["unsealable"]:
        kids = ", ".join(st["unsealable"])
        if secrets_at_rest.sealing_state() == "unavailable":
            problems.append(f"{kids} open once the key manager unwraps the sealing root")
        else:
            problems.append(f"{kids} do not unseal with {secrets_at_rest.root_names()}")
    if not st["signing_kid"]:
        why = (
            "'default' is retired"
            if any(r["kid"] == keyring.ROOT_KID and r["retired"] for r in rows)
            else "LOOM_JWT_SECRET is neither an HMAC secret nor an RSA private key,"
        )
        problems.append(f"no key signs: {why} and no other key is active")
    if problems:
        return ("signing_keyring", WARN, "; ".join(problems))
    return ("signing_keyring", PASS, f"signs as {st['signing_kid']}; {len(rows)} row(s)")


# not a setting: a bound on one diagnostic read, which may run the key manager's command
_SEALING_READ_S = 60.0


def _sealing_line(grade: str, detail: str) -> tuple[str, str, str]:
    """A `sealing_root` line, which ends with the line saying tracker feed credentials are
    not checked."""
    from server.core.sealed_columns import FEED_NOT_CHECKED

    return ("sealing_root", grade, f"{detail}. {FEED_NOT_CHECKED}")


def _doctor_sealing_config_check() -> tuple[str, str, str] | None:
    """The `sealing_root` outcomes that need no ClickHouse: a configuration readiness refuses
    fails (an auth-on server with no root among them) and an unset root with auth off warns;
    None for a root readiness accepts."""
    from server.auth import sealing
    from server.core import secrets_at_rest

    if refusal := sealing.configuration_refusal():
        return _sealing_line(FAIL, refusal)
    if not secrets_at_rest.configured():
        return _sealing_line(WARN, secrets_at_rest.NO_ROOT_TEXT)
    return None


def _doctor_sealing_check() -> tuple[str, str, str]:
    """The `sealing_root` doctor line: a configuration readiness refuses (an auth-on server
    with no root among them) or a key manager that does not unwrap the root fails; stored
    values still under the previous root or under none (counted by root, at most
    `_SCAN_MAX` of them) warn. With auth off and no root, nothing is stored. Every outcome
    ends with the line saying tracker feed credentials are not checked."""
    import asyncio

    from server.auth import sealing
    from server.cli import secrets as secrets_cli
    from server.core import secrets_at_rest

    if config := _doctor_sealing_config_check():
        return config

    async def read(client: Any) -> tuple[Any, bool] | None:
        await sealing.unwrap_once()
        if secrets_at_rest.sealing_state() != "ready":
            return None
        return await secrets_cli.stored_roots(client)

    try:
        found = asyncio.run(
            _doctor_client_read(
                "loom doctor counts sealed values",
                read,
                timeout_s=_SEALING_READ_S,
                check_authority=True,
            )
        )
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        reason = str(e) or f"no answer within {_SEALING_READ_S:g} s"
        return _sealing_line(WARN, f"not checked: {type(e).__name__}: {reason}")
    if found is None:
        refusal = sealing.configuration_refusal() or secrets_cli.NOT_UNWRAPPED
        return _sealing_line(
            FAIL, f"{refusal}: stored credentials under the sealing root do not open"
        )
    counts, capped = found
    total = sum(counts.values())
    cut = f" (the first {total} read)" if capped else ""
    older = [(root, n) for root, n in sorted(counts.items()) if root not in ("sealing", "none")]
    behind = []
    if older:
        named = ", ".join(f"{n} under {secrets_at_rest.root_name(root)}" for root, n in older)
        behind.append(f"{named} of {total} value(s){cut}: run `loom secrets reseal`")
    if lost := counts.get("none", 0):
        # No reseal rewrites a value no root opens: `--dry-run` names each to enter again.
        behind.append(
            f"{lost} of {total} value(s){cut} open under no root: enter them again, as "
            "`loom secrets reseal --dry-run` names them"
        )
    if behind:
        return _sealing_line(WARN, "; ".join(behind))
    return _sealing_line(PASS, f"sealed under the sealing root; {total} value(s){cut}")


def _doctor_bucket_lifecycle_check(settings: Any) -> tuple[str, str, str]:
    """The `document_bucket_lifecycle` line: whether an erased or removed original's last
    version leaves the document bucket and each bucket it replicates into. Loom deletes the
    current object; a versioned bucket keeps it as a noncurrent version until a lifecycle
    rule expires it, and a replica keeps its copy unless delete markers are replicated
    and its own rule expires it. A missing rule fails and a refused read warns, since
    Loom cannot tell then. The window a rule sets is the deployment's restore window for
    erased originals, so any covering rule passes, naming how long it keeps them. Never
    prints a bucket's name."""
    name = "document_bucket_lifecycle"
    bucket = settings.document_s3_bucket
    if not bucket:
        return (name, PASS, "no document bucket")
    from server.core import object_store

    try:
        rules = object_store.bucket_rules(bucket, object_store.root_prefix())
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return (name, WARN, f"bucket rules unreadable ({type(e).__name__})")
    if rules.refused:
        return (
            name,
            WARN,
            f"bucket rules unreadable ({rules.error}): grant {rules.refused} to check that "
            "erased originals expire",
        )
    if rules.error:
        return (name, WARN, f"bucket rules unreadable ({rules.error})")
    if not rules.versioned:
        return (name, PASS, "not versioned: a delete is final")
    if rules.days is None:
        return (
            name,
            FAIL,
            "versioned with no noncurrent-version expiry under the document prefix: erased "
            "originals stay as noncurrent versions; add NoncurrentVersionExpiration "
            "(NoncurrentDays 1)",
        )
    lines = [
        (
            PASS,
            f"noncurrent versions expire after {rules.days} day(s): an erased original's "
            f"last version is gone within {object_store.bound_hours(rules.days)} h",
        )
    ]
    lines += [_replica_line(n, r) for n, r in enumerate(rules.replicas, 1)]
    worst = max((grade for grade, _ in lines), key=(PASS, WARN, FAIL).index)
    return (name, worst, "; ".join(words for _, words in lines))


def _replica_line(n: int, replica: ReplicaRule) -> tuple[str, str]:
    """The grade and words of the `n`th bucket the document bucket replicates into,
    numbered, never named."""
    from server.core.object_store import bound_hours

    if not replica.delete_markers:
        return (
            FAIL,
            f"replica {n} does not replicate delete markers: it keeps erased originals as "
            "current versions",
        )
    if not replica.readable:
        return (
            WARN,
            f"replica {n}: lifecycle not readable with this credential; check its noncurrent "
            "expiry",
        )
    if replica.days is None:
        return (FAIL, f"replica {n} has no noncurrent-version expiry")
    return (PASS, f"replica {n}: delete markers replicated, {bound_hours(replica.days)} h")


# The attempt kinds keyed by the caller's address (`server.auth.attempts.client_address`).
_ADDRESS_KINDS = ("login.address", "signup.human", "signup.agent")
# Fewer address-keyed attempts than this in the window is too little to judge by.
_PROXY_MIN_ATTEMPTS = 20
# Under Postgres, the attempt buckets the doctor sums at most: the count only has to
# reach _PROXY_MIN_ATTEMPTS.
_PROXY_COUNT_ROWS = 1000  # not a setting: bounds a diagnostic read, not a pass
_LOOPBACK = ("127.0.0.1", "::1")


def _doctor_scim_token_check(
    settings: Any, first: tuple[bool, str] | None = None
) -> tuple[str, str, str]:
    """The `scim_token` line: FAIL when the server would refuse to start with it."""
    from server.auth.scim import tokens
    from server.auth.scim_routes import scim_settings_problem

    problem = scim_settings_problem(
        settings.scim_token,
        settings.oauth_login_provider,
        settings.auth_actually_required(),
        cell_name=settings.cell,
        first=first,
    )
    if problem:
        return ("scim_token", FAIL, problem)
    count = len(tokens(settings.scim_token))
    if settings.cell and count and first is None:
        return ("scim_token", FAIL, "cell first identity not read; SCIM token policy not checked")
    return ("scim_token", PASS, f"{count} token(s) set" if count else "SCIM off")


def _doctor_trusted_proxies_check(settings: Any) -> tuple[str, str, str]:
    """The `trusted_proxies` doctor line: WARN when LOOM_TRUSTED_PROXIES is the
    default and the last day's address-keyed attempts (under Postgres the last
    hour's, which its retention keeps) all came from one non-loopback peer, which
    is a load balancer whose X-Forwarded-For is ignored: every client then shares
    one sign-in and sign-up limit."""
    from server.core import pg

    trusted = str(settings.trusted_proxies).strip()
    if trusted != "127.0.0.1":
        return ("trusted_proxies", PASS, f"LOOM_TRUSTED_PROXIES={trusted}")
    if pg.enabled():
        return _doctor_pg_trusted_proxies_check()
    return _doctor_ch_trusted_proxies_check(settings)


def _doctor_ch_trusted_proxies_check(settings: Any) -> tuple[str, str, str]:
    from server.auth.attempts import _digest

    sql = (
        "SELECT sum(c) AS n, max(c) AS top_n, argMax(k, c) AS top FROM ("
        "SELECT key_sha256 AS k, count() AS c FROM loom.auth_attempts "
        "WHERE kind IN {kinds:Array(String)} AND at > now64(3) - toIntervalHour(24) "
        "GROUP BY k) FORMAT JSONEachRow"
    )
    try:
        rows = _doctor_ch_query(settings, sql, {"kinds": list(_ADDRESS_KINDS)})
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("trusted_proxies", WARN, f"could not read loom.auth_attempts: {e}")
    row = rows[0] if rows else {}
    n, top_n = int(row.get("n") or 0), int(row.get("top_n") or 0)
    top = str(row.get("top") or "")
    if n < _PROXY_MIN_ATTEMPTS or top_n < n or top in {_digest(a) for a in _LOOPBACK}:
        return ("trusted_proxies", PASS, f"default; {n} address-keyed attempt(s) in 24 h")
    return (
        "trusted_proxies",
        WARN,
        f"all {n} sign-in/sign-up attempts in 24 h came from one non-loopback address while "
        "LOOM_TRUSTED_PROXIES is the default: behind a load balancer every client shares its "
        "limits. Set LOOM_TRUSTED_PROXIES to the balancer's addresses or CIDRs.",
    )


_DOCTOR_PG_READ_S = 10.0  # not a setting: a bound on one diagnostic read, not on serving
# not a setting: the share of that bound a statement may take; the rest opens the session
_DOCTOR_PG_STATEMENT_S = 5.0


def _doctor_pg_read[T](
    read: Callable[[Any], Awaitable[T]], *, statement_s: float = _DOCTOR_PG_STATEMENT_S
) -> T:
    """`read(conn)` on a session of this deployment's Postgres, each statement bounded by
    `statement_s` seconds, and the connect and the read by that and the time left to open
    the session (`_DOCTOR_PG_READ_S` in all for the default). The session's own close,
    bounded by `pg._RELEASE_TIMEOUT_S`, stays inside that bound; the client's close, and
    with it the pool's, runs after it (`_doctor_client_read`)."""
    import asyncio

    from server.core import pg

    async def on_session(_client: Any) -> T:
        async with pg.dedicated(statement_timeout_ms=max(1, int(statement_s * 1000))) as conn:
            return await read(conn)

    opening_s = _DOCTOR_PG_READ_S - _DOCTOR_PG_STATEMENT_S
    return asyncio.run(
        _doctor_client_read(
            "loom doctor reads Postgres",
            on_session,
            timeout_s=statement_s + opening_s,
            check_authority=True,
        )
    )


def _doctor_pg_trusted_proxies_check() -> tuple[str, str, str]:
    """The line under Postgres: bounded probes of the last hour's address-keyed attempts
    (`pg_attempts.address_spread`), on a session of this deployment's Postgres."""
    from server.auth import pg_attempts
    from server.auth.attempts import _digest

    try:
        n, top, other = _doctor_pg_read(
            lambda conn: pg_attempts.address_spread(conn, _ADDRESS_KINDS, _PROXY_COUNT_ROWS)
        )
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        why = _read_failure(e, _DOCTOR_PG_READ_S)
        return ("trusted_proxies", WARN, f"could not read loom.auth_attempts in Postgres: {why}")
    if n < _PROXY_MIN_ATTEMPTS or other or top in {_digest(a) for a in _LOOPBACK}:
        return ("trusted_proxies", PASS, f"default; {n} address-keyed attempt(s) in the last hour")
    return (
        "trusted_proxies",
        WARN,
        f"all of the last hour's sign-in/sign-up attempts ({n} or more) came from one "
        "non-loopback address while LOOM_TRUSTED_PROXIES is the default: behind a load "
        "balancer every client shares its limits. Set LOOM_TRUSTED_PROXIES to the "
        "balancer's addresses or CIDRs.",
    )


def _doctor_keeper_check(settings: Any) -> tuple[str, str, str]:
    """The `keeper` doctor line: FAIL without a ClickHouse Keeper, which holds the
    KeeperMap tables (the boot migrator's lock in both modes, and under ClickHouse-only
    every lease and claim), WARN before `loom migrate` made the lock table or when
    `graph_projections` is not the KeeperMap table its migration makes."""
    from server.core import pg
    from server.core.schema.migrate_lease import KeeperRequired

    sql = (
        "SELECT database, name, engine FROM system.tables WHERE "
        "(database = {db:String} AND name IN ('graph_projections', '_migration_lock')) "
        "OR (database = 'system' AND name = 'zookeeper_connection') FORMAT JSONEachRow"
    )
    try:
        rows = _doctor_ch_query(settings, sql, {"db": database()})
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("keeper", WARN, f"could not read system.tables: {e}")
    tables = {(str(r.get("database")), str(r.get("name"))): str(r.get("engine")) for r in rows}
    if ("system", "zookeeper_connection") not in tables:
        return ("keeper", FAIL, str(KeeperRequired("the server has no Keeper configured")))
    if (database(), "_migration_lock") not in tables:
        return (
            "keeper",
            WARN,
            "Keeper present; loom._migration_lock is missing: run `loom migrate`",
        )
    engine = tables.get((database(), "graph_projections"))
    if engine is not None and engine != "KeeperMap":
        return (
            "keeper",
            WARN,
            f"loom.graph_projections is a {engine} (a part per memory.set): drop it and run "
            "the KeeperMap statement of 034_graph_projections.sql",
        )
    if pg.enabled():
        return (
            "keeper",
            PASS,
            "Keeper present; it holds the KeeperMap tables, the boot migrator's lock among them",
        )
    return ("keeper", PASS, "Keeper present; leases and claims are KeeperMap keys")


# not a setting: the memory docs/operations/deployment.md says a ClickHouse server needs
_CH_MEMORY_MIN_GIB = 4
# not a setting: ClickHouse's default `max_server_memory_usage_to_ram_ratio`, the share
# of the memory it sees that a server limits itself to by default
_CH_MEMORY_SHARE = 0.9
# `system.server_settings` answers the limit in force, not the configuration's 0, and no
# row from a server that holds no such setting. The value is read as the server sends it,
# so one that is no number fails the read and is never taken for a limit of 0.
_CH_MEMORY_SQL = (
    "SELECT value AS bytes FROM system.server_settings WHERE name = 'max_server_memory_usage'"
)


def _doctor_clickhouse_memory_check(settings: Any) -> tuple[str, str, str]:
    """The `clickhouse_memory` doctor line: WARN while the memory limit of the ClickHouse
    server that answers is below the one a server that sees the documented minimum sets
    itself. A lower limit refuses statements for memory sooner, whether the server sees
    less memory, its configuration sets the limit or other processes hold the memory.
    Skipped on Loom Lite: its engine runs in the Loom process, so this read would reach
    another server or none."""
    name = "clickhouse_memory"
    if settings.storage == "chdb":
        return (name, PASS, "skipped (Loom Lite's engine runs in the Loom process)")
    unread = "could not read system.server_settings"
    try:
        rows = _doctor_ch_query(settings, f"{_CH_MEMORY_SQL} FORMAT JSONEachRow", {})
        limit = int(rows[0]["bytes"]) if rows else None
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return (
            name,
            WARN,
            f"{unread} (if the server refused the read, an admin can run GRANT SELECT ON "
            f"system.server_settings TO `{settings.ch_user}`): {' '.join(str(e).split())}",
        )
    if limit is None:
        return (name, WARN, f"{unread}: it holds no max_server_memory_usage")
    if not limit:
        return (name, PASS, "the server sets no memory limit (max_server_memory_usage is 0)")
    # Whole MiB, the unit both values print in, so a warning never prints two equal ones.
    floor = int(_CH_MEMORY_MIN_GIB * 1024 * _CH_MEMORY_SHARE)
    read = f"max_server_memory_usage is {limit >> 20} MiB"
    least = (
        f"the {floor} MiB a server that sees the minimum of {_CH_MEMORY_MIN_GIB} GiB of "
        "memory sets itself"
    )
    if limit >> 20 >= floor:
        return (name, PASS, f"{read}, not below {least}")
    return (
        name,
        WARN,
        f"{read}, below {least}. Give the server at least {_CH_MEMORY_MIN_GIB} GiB of "
        "memory of its own, or raise the limit its configuration sets: see "
        "docs/operations/deployment.md#clickhouse-requirements",
    )


# Tables whose guarantees rest on a sequentially consistent read seeing every acknowledged
# insert: the sign-in/sign-up limits and the single signing-key retire (under
# ClickHouse-only; the Postgres authority holds both tables in Postgres), task.create's
# idempotency key (ClickHouse-only: under the Postgres authority a task is a Postgres
# row), the single coverage ready event, the one decision that rejects of a change request
# sent together record, the bucket walk and user erasure of document originals, and a
# knowledge delete's read after a restore (under the Postgres authority also the read that
# confirms a head ClickHouse does not hold, an erasure's read of the document ids it
# refuses afterwards and the originals sweep's ClickHouse read after its read of the
# unpublished commits), a skill save's compare-and-set and per-namespace bounds, the
# archive gate of a skill fetch (an archive another replica acknowledged stops the fetch
# serving), the retirement of a memory's links to the turns a capture stored beside it and
# the evidence reads of those links, which must see the memory's newest version and every
# retirement acknowledged before it, under either authority, and the order of a
# namespace's vector index resets and the state read of a write an erasure overtook. Under
# the Postgres authority that state is Postgres's: the one sequential read of its
# ClickHouse table left is the boot's copy, before any process serves, which waits for the
# replica it reads.
_SEQUENTIAL_TABLES = (
    "auth_attempts",
    "signing_keys",
    "tasks",
    "task_events",
    "document_blobs",
    "blob_uploads",
    "documents",
    "skills",
    "skill_reviews",
    "memory_change_requests",
    "memory",
    "memory_belief_sources",
    "chunk_vector_state",
    "audit_log",
)
_POSTGRES_HELD = ("auth_attempts", "signing_keys", "tasks", "chunk_vector_state")
# Under the Postgres authority also the code-link worker's: its rescans of loom.memory
# (named above), its first pass's read of the queue's tail, and its read of its cursors,
# rescan entries and first-pass marker, each of which must see every row acknowledged
# before it; and the conversation reads of a message's saved state and tombstone after a
# write.
_SEQUENTIAL_TABLES_PG = (
    "memory_code_link_queue",
    "code_index_state",
    "conversation_states",
)


def _doctor_replica_consistency_check(settings: Any) -> tuple[str, str, str]:
    """The `replica_consistency` doctor line: WARN on a self-managed ReplicatedMergeTree
    cluster with more than one replica of those tables. A sequential read there waits
    only for inserts written with `insert_quorum`, which Loom's async inserts cannot
    use, so a recount, a retire, a task.create retry, a ready-event check, a second
    reject of a change request, the document bucket's walk or user erasure, a knowledge
    delete's read after a restore, a knowledge head's check, an erasure's evidence read,
    the originals sweep's read, a memory's link retirement or evidence read, a skill
    save's compare-and-set and per-namespace bounds, a skill fetch's archive gate, a
    vector index reset, the state read of a write an erasure overtook or an audit
    verifier pass on one replica can miss another's write; under the Postgres authority
    so can the code-link worker's rescans and its reads of the queue's tail and of its
    cursors, which then leave a write unlinked until it is rewritten, and a conversation
    read after a save or a compaction. SharedMergeTree and one server are exact."""
    from server.core import pg

    # Under Postgres the sign-in limits, the keyring, the tasks and the vector index state
    # live in Postgres.
    ch_authority = not pg.enabled()
    sql = (
        "SELECT table, total_replicas FROM system.replicas WHERE database = {db:String} "
        "AND table IN {tables:Array(String)} AND total_replicas > 1 AND table IN ("
        "SELECT name FROM system.tables WHERE database = {db:String} "
        "AND engine LIKE 'Replicated%') FORMAT JSONEachRow"
    )
    read = [t for t in _SEQUENTIAL_TABLES if ch_authority or t not in _POSTGRES_HELD]
    if not ch_authority:
        read += _SEQUENTIAL_TABLES_PG
    try:
        rows = _doctor_ch_query(settings, sql, {"db": database(), "tables": read})
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("replica_consistency", WARN, f"could not read system.replicas: {e}")
    if not rows:
        return ("replica_consistency", PASS, "sequential reads see every acknowledged insert")
    tables = ", ".join(f"loom.{r['table']} ({r['total_replicas']} replicas)" for r in rows)
    limits, vector, worker = "", "", ""
    if ch_authority:
        limits = "a sign-in limit, a signing-key retire, a task.create retry, "
        vector = ", a vector index reset, the state read of a write an erasure overtook"
    else:
        worker = (
            "; the code-link worker's rescans and its reads of the queue's tail and of its "
            "cursors can miss one and leave a write unlinked, and so can a conversation "
            "read after a save or a compaction"
        )
    return (
        "replica_consistency",
        WARN,
        f"{tables}: {limits}a coverage ready event, a second reject of a change request, the "
        "document bucket's walk or user erasure, a knowledge delete's read after a restore, a "
        "knowledge head's check, an erasure's evidence read, the originals sweep's read, a "
        "memory's link retirement or evidence read, a skill save's compare-and-set and "
        "per-namespace bounds, a skill fetch's archive "
        f"gate{vector} or an audit verifier pass on one replica can miss another's "
        f"write{worker}. Send every Loom process to one replica.",
    )


def _doctor_block_columns_check(settings: Any) -> tuple[str, str, str]:
    """The `block_number_columns` doctor line: WARN naming each table a migration set
    the block-number columns on that exists without them. Either a migration is pending,
    or a ClickHouse that sets them only at creation refused the migration's ALTER on a
    table that held rows (`server/core/schema/block_columns.py`)."""
    from server.core.schema import block_columns

    try:
        rows = _doctor_ch_query(
            settings,
            block_columns.LACKING_SQL + " FORMAT JSONEachRow",
            {"db": database(), "tables": block_columns.declared_tables()},
        )
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("block_number_columns", WARN, f"could not read system.tables: {e}")
    if not rows:
        return ("block_number_columns", PASS, "every table a migration sets them on carries them")
    tables = ", ".join(f"loom.{r['name']}" for r in rows)
    return (
        "block_number_columns",
        WARN,
        f"{tables}: without the block-number columns. `loom migrate` sets them where a "
        "migration is pending. On a ClickHouse that sets them only at creation, a table "
        "that held rows keeps its layout: a retention restamp of it runs as an ALTER UPDATE "
        "mutation, as on a server without lightweight updates, and no action is needed.",
    )


def _doctor_empty_parts_check(settings: Any) -> tuple[str, str, str]:
    """The `remove_empty_parts` doctor line: WARN naming each replicated table of
    sequential quorum inserts that `loom migrate` has still to set it on
    (`server/core/schema/quorum_parts.py`): a boot with no pending file does not."""
    from server.core.schema import quorum_parts

    try:
        rows = _doctor_ch_query(
            settings,
            quorum_parts.KEEPING_SQL + " FORMAT JSONEachRow",
            {"db": database(), "tables": list(quorum_parts.TABLES)},
        )
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("remove_empty_parts", WARN, f"could not read system.tables: {e}")
    lacking = quorum_parts.lacking((r["name"], r["engine_full"]) for r in rows)
    if not lacking:
        detail = (
            "no table `loom migrate` sets it on lacks it (it leaves out a loom.namespaces "
            "partitioned by org)"
        )
        return ("remove_empty_parts", PASS, detail)
    return (
        "remove_empty_parts",
        WARN,
        f"{', '.join(lacking)}: `loom migrate` has still to set `remove_empty_parts = 0`, last "
        "of the settings. On a table without it, a delete that empties the last part of a "
        "quorum insert makes every sequentially consistent read fail with code 289.",
    )


def _doctor_restore_backlog_check(settings: Any) -> tuple[str, str, str]:
    """The `restore_backlog` doctor line: WARN while `loom.restore_backlog`, the scratch
    table of a reconcile after a ClickHouse restore, is left: the run stopped before its
    end, and the table still holds the memory rows it copied
    (`server/memory/store/restore_backlog.py`). Only the Postgres authority creates it."""
    from server.core import pg

    if not pg.enabled():
        return ("restore_backlog", PASS, "no reconcile republishes on this deployment")
    try:
        rows = _doctor_ch_query(
            settings,
            "SELECT name FROM system.tables WHERE database = {db:String} "
            "AND name = 'restore_backlog' FORMAT JSONEachRow",
            {"db": database()},
        )
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("restore_backlog", WARN, f"could not read system.tables: {e}")
    if not rows:
        return ("restore_backlog", PASS, "no reconcile's scratch table is left")
    return (
        "restore_backlog",
        WARN,
        "loom.restore_backlog is left by a `loom reconcile --restored clickhouse` that did "
        "not finish, and holds the memory rows it copied: run the reconcile again, which "
        "drops it when it ends (a server's boot drops it too)",
    )


def _doctor_org_layer_name_check(settings: Any) -> tuple[str, str, str]:
    """The `org_layer_name` doctor line. `_org` is the reserved namespace whose vocabulary
    rows every namespace of their org inherits (`ontology_layers.ORG_LAYER`). WARN for a
    directory row of that name, a namespace no token reaches since the name is reserved;
    and, while this build's org migration is not applied, for vocabulary rows under it: a
    build before the org layer stored them for a namespace of that name, and once the
    migration applies every namespace of their org reads them as org terms
    (docs/architecture/rolling-upgrades.md)."""
    from server.core import pg, pg_registry
    from server.identity.domain.ontology_layers import ONTOLOGY_ORG_MIGRATION, ORG_LAYER

    try:
        if pg.enabled():
            # under the Postgres authority the directory's head; the column store holds
            # its mirror
            held_by = _doctor_pg_read(
                functools.partial(pg_registry.orgs_holding, namespace=ORG_LAYER, limit=20)
            )
            named = [{"org": org} for org in held_by]
        else:
            named = _doctor_ch_query(
                settings,
                "SELECT DISTINCT org FROM loom.namespaces FINAL WHERE namespace = {ns:String} "
                "ORDER BY org LIMIT 20 FORMAT JSONEachRow",
                {"ns": ORG_LAYER},
            )
        applied = _doctor_ch_query(
            settings,
            "SELECT filename FROM loom._migrations FINAL WHERE startsWith(filename, {n:String}) "
            "FORMAT JSONEachRow",
            {"n": f"{ONTOLOGY_ORG_MIGRATION}_"},
        )
        # once the migration applied, rows under the name are the org layer's: no scan
        held: list[dict[str, Any]] = []
        if not applied:
            held = _doctor_ch_query(
                settings,
                "SELECT org, count() AS terms FROM loom.namespace_ontology FINAL WHERE "
                "namespace = {ns:String} GROUP BY org ORDER BY org LIMIT 20 FORMAT JSONEachRow",
                {"ns": ORG_LAYER},
            )
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("org_layer_name", WARN, f"could not read the namespaces named {ORG_LAYER}: {e}")
    problems = []
    if named:
        orgs = ", ".join(str(r["org"]) for r in named)
        problems.append(
            f"a namespace named {ORG_LAYER} is registered in org {orgs}; the name is reserved "
            "for the org's vocabulary and no request reaches it: export what it holds and "
            "delete it"
        )
    if held:
        orgs = ", ".join(f"{r['org']} ({r['terms']} terms)" for r in held)
        problems.append(
            f"vocabulary rows under {ORG_LAYER} in org {orgs} become org terms, which every "
            "namespace of the org inherits, once this build's migrations apply: move them to "
            "an ordinary namespace and retire them first"
        )
    if problems:
        return ("org_layer_name", WARN, "; ".join(problems))
    return ("org_layer_name", PASS, f"no namespace named {ORG_LAYER} holds rows of its own")


def _doctor_repo_audience_check(settings: Any) -> tuple[str, str, str]:
    """The `repo_audience_config` doctor line, graded on every stored row of the operator
    entries that set `audience_grants` as the configuration step grades it
    (`config_decision`): WARN naming the entries whose value differs from a row stored at
    this deployment's configuration generation, a maintainer's included (only what both
    values allow is served), those whose value differs from a row stored at a newer
    generation (never applied), and those that serve less than their value from a row of
    that value at this generation (a restriction, or another value at the generation,
    dropped the rest, which only a newer generation stores again); or, at generation 0,
    that a later change applies only its narrowing. PASS otherwise."""
    from server.code.app.index.audience_config import local_value, owning_entries
    from server.code.domain.audience import config_decision
    from server.code.domain.index import repos
    from server.code.store.index.code_repo_audience import stored

    name = "repo_audience_config"
    try:
        if not owning_entries():
            return (name, PASS, "no operator entry sets audience_grants")
        _read_code_registry()  # the entries as a maintainer's restriction leaves them
        keyed = owning_entries()
        rows = _doctor_ch_query(
            settings,
            "SELECT org, namespace, audience_grants, source, config_generation, config_digest "
            "FROM loom.code_repo_audience FINAL "
            "WHERE org IN {orgs:Array(String)} AND namespace IN {ns:Array(String)} "
            "FORMAT JSONEachRow",
            {"orgs": sorted({e.org for e in keyed}), "ns": sorted({e.namespace for e in keyed})},
        )
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return (name, WARN, f"could not read loom.code_repo_audience: {type(e).__name__}: {e}")
    generation = int(settings.config_generation)
    held = {(r["org"], r["namespace"]): stored(r) for r in rows}
    configured = repos.configured_audience_grants()
    # Until the registry is read, an entry a maintainer restricted still names `public`,
    # which its stored row no longer holds: no row is graded narrower then.
    restrictions_read = not repos.registry_unread()
    drifted: list[str] = []
    behind: list[str] = []
    short: list[str] = []
    newest = 0
    for entry in keyed:
        row = held.get((entry.org, entry.namespace))
        if row is None:
            continue
        local = local_value(entry, generation, configured)
        if config_decision(local, row).drift:
            drifted.append(entry.label)
        elif row.generation > generation and row.digest != local.digest:
            behind.append(entry.label)
            newest = max(newest, row.generation)
        elif (
            restrictions_read
            and row.generation == generation
            and not set(local.grants or ()) <= set(row.grants)
        ):
            short.append(entry.label)
    found = []
    if drifted:
        found.append(
            f"configuration changed without a new generation: {', '.join(drifted)} serve "
            "only what both values allow; raise configGeneration (Helm) or "
            "LOOM_CONFIG_GENERATION, then roll out"
        )
    if behind:
        found.append(
            f"configuration older than the stored one: {', '.join(behind)} keep the stored "
            f"value; raise configGeneration (Helm) or LOOM_CONFIG_GENERATION above {newest}, "
            "then roll out"
        )
    if short:
        found.append(
            f"stored narrower than the configuration: {', '.join(short)} serve only what "
            "a restriction, or another value at this generation, left stored; raise "
            "configGeneration (Helm) or LOOM_CONFIG_GENERATION, then roll out"
        )
    if found:
        return (name, WARN, "; ".join(found))
    if generation == 0:
        return (
            name,
            WARN,
            "config_generation is 0: a later change to audience_grants applies only its "
            "narrowing; set configGeneration (Helm) or LOOM_CONFIG_GENERATION",
        )
    return (
        name,
        PASS,
        f"the operator entries' audience grants are applied at generation {generation}",
    )


# An `ops.health` check's status as a doctor grade. A probe that cannot read the parts
# (`fail`) is a WARN, as every other ClickHouse read of the doctor is: session search
# still answers, and a FAIL makes the doctor's exit code fail a deployment.
_GRADE_BY_STATUS = {"ok": PASS, "warn": WARN, "fail": WARN}
_SESSION_SEARCH_READ_S = 10.0  # not a setting: a bound on one diagnostic read, not on serving


def _doctor_session_search_checks() -> list[tuple[str, str, str]]:
    """The `session_search` lines `ops.health` reports, each with its fix: one WARN per
    gap in past-session search (the extraction worker off, no search by meaning, old parts
    without the text indexes, which `scripts/ops/materialize_partitions.py` builds), or
    one PASS line when there is none. No search by meaning is graded on the embedder that
    serves (`_doctor_models_served`): the environment's, or the saved configuration's
    where that serves and opens. A WARN marked not checked where the saved configuration
    does not open, or where the doctor cannot read which serves, whatever the
    environment's embedder, with what stopped the read: its fix names the embedder's
    `problem:` line where there is one, and is `UNREAD_REPAIR` otherwise. While the
    gateway check refuses the saved configuration, the gap names
    `model_configuration_refused`, whose hold stops model work, with that problem's fix."""
    import asyncio

    from server.insights.app.ops import session_search_checks

    async def read(client: Any, *, served: _Served) -> list[Any]:
        return await session_search_checks(
            client,
            models_served=served.models_served,
            saved_embedder=served.saved_embedder,
            models_unread=served.unread,
            refused=served.refused,
        )

    try:
        served = _doctor_models_served()  # outside the read: it runs its own event loop
        checks = asyncio.run(
            _doctor_client_read(
                "loom doctor reads session search",
                functools.partial(read, served=served),
                timeout_s=_SESSION_SEARCH_READ_S,
            )
        )
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return [
            ("session_search", WARN, f"not checked: {_read_failure(e, _SESSION_SEARCH_READ_S)}")
        ]
    return [
        (
            check.name,
            _GRADE_BY_STATUS[check.status],
            f"{check.detail} Fix: {check.repair}" if check.repair else check.detail,
        )
        for check in checks
    ]


_SOURCES_CAPPED_READ_S = 5.0  # not a setting: a bound on one diagnostic read, not on serving


def setting_in_force(snapshot: Any, name: str) -> Any:
    """Setting `name`'s value as the server applies it, its stored override in `snapshot`
    (a `runtime_overrides.Snapshot`, from `load()` or `stored()`) first, read on the
    reading line's own connection, so a failed read says so on that line rather than
    leaving the environment's value."""
    import contextlib

    from server.core import runtime_overrides, settings_overrides
    from server.core.errors import ValidationError

    stored = snapshot.get(runtime_overrides.SETTING, {}).get((name,))
    if stored is not None:
        with contextlib.suppress(ValidationError):  # the server ignores it too
            return settings_overrides.check_field(name, stored)
    return settings_overrides.started_with(name)


async def _doctor_client_read[T](
    purpose: str,
    read: Callable[[Any], Awaitable[T]],
    *,
    timeout_s: float,
    check_authority: bool = False,
) -> T:
    """`read(client)` on a client connected for the org-free read `purpose`, the connect and
    the read within `timeout_s` (TimeoutError past it), then disconnected outside that
    bound, whether the read answered, failed or ran past it: a cut close would leave this
    loop's Postgres pool registered once `asyncio.run` closes the loop, and every later
    line's pool close would refuse. Raises what the read raises, kept when the close fails
    too; a cancel or an interrupt during the close (Ctrl-C) goes through."""
    import asyncio

    from server.core.ch import get_client

    client = get_client()
    try:
        async with asyncio.timeout(timeout_s):
            await connect_declared(client, org_free=reads(purpose), check_authority=check_authority)
            return await read(client)
    finally:
        first = sys.exception()
        try:
            await disconnect(client)
        except Exception:  # keep the diagnostic failure when close also fails
            if first is None:
                raise


def _doctor_overrides_read[T](
    purpose: str, timeout_s: float, read: Callable[[Any, Any], Awaitable[T]]
) -> T:
    """`read(client, snapshot)` on a client of the deployment the doctor checks
    (`check_authority`), `snapshot` being its stored overrides (`runtime_overrides.load()`),
    which `read` takes in (`setting_in_force`, `_doctor_overrides`' adopt), the connect and
    both reads within `timeout_s` and the close after it. Raises what the read raises, kept
    when the close raises too."""
    import asyncio

    from server.core import runtime_overrides

    async def with_overrides(client: Any) -> T:
        return await read(client, await runtime_overrides.load(ch=client))

    return asyncio.run(
        _doctor_client_read(purpose, with_overrides, timeout_s=timeout_s, check_authority=True)
    )


def _not_checked(name: str, e: Exception, timeout_s: float) -> tuple[str, str, str]:
    """The WARN line `name` answers when its read raised `e` or ran past `timeout_s`, its
    reason as `_read_failure` writes it, so no Postgres driver text, which can quote
    LOOM_PG_DSN, reaches the line."""
    return (name, WARN, f"not checked: {_read_failure(e, timeout_s)}")


def _doctor_sources_capped_check() -> tuple[str, str, str]:
    """The `sources_capped` doctor line: how many mirrored sources assigned to a worker
    store a `permission_lag_bound_s` above the deployment's cap, so every read applies the
    cap to them instead, and whether the cap is below the least bound an assignment may
    set. The cap is the one the server applies, its stored override first, read on this
    line's own connection, so a failed read says so on this line rather than leaving the
    environment's cap. A WARN while either holds, never a FAIL: the cap is the narrower
    bound."""
    from server.knowledge.domain.assigned_source import bound_floor_s
    from server.knowledge.store import sources as source_store
    from server.settings import PERMISSION_LAG_CAP_SETTING as CAP

    async def read(client: Any, snapshot: Any) -> tuple[int, int]:
        cap = int(setting_in_force(snapshot, CAP))
        return await source_store.count_bound_above(cap, ch=client), cap

    try:
        capped, cap = _doctor_overrides_read(
            "loom doctor counts capped sources", _SOURCES_CAPPED_READ_S, read
        )
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return _not_checked("sources_capped", e, _SOURCES_CAPPED_READ_S)
    held = (
        f"{capped} mirrored source(s) store a permission_lag_bound_s above {CAP} ({cap} s) "
        "and are read at the cap."
    )
    if cap < (floor := bound_floor_s()):
        below = (
            f"{CAP} ({cap} s) is below the least permission_lag_bound_s, twice "
            f"knowledge_source_sync_interval_seconds ({floor} s): every bound an assignment "
            "sends is refused, and an access list can expire before the turn that reads it "
            "again."
        )
        fix = (
            f"Fix: raise the cap to at least {floor} s (`loom settings set {CAP} {floor}`), "
            "or lower LOOM_KNOWLEDGE_SOURCE_SYNC_INTERVAL_SECONDS."
        )
        return ("sources_capped", WARN, f"{below} {held} {fix}" if capped else f"{below} {fix}")
    if not capped:
        return ("sources_capped", PASS, f"no mirrored source's bound is above the cap ({cap} s)")
    return (
        "sources_capped",
        WARN,
        f"{held} Fix: none to keep the cap; a platform admin who raises it (`loom settings "
        f"set {CAP} <seconds>`) restores each source's own bound.",
    )


_ACK_DUE_READ_S = 10.0  # not a setting: a bound on one diagnostic read, not on serving
_ACK_DUE_PAGES = 20  # not a setting: the pages of deadlines one doctor line reads at most


def _doctor_collection_wide_ack_check() -> tuple[str, str, str]:
    """The `collection_wide_ack` doctor line: of the sources read by every reader of
    their namespace that hold the deadline of an acknowledgement or a declaration they
    lack, in the orgs the registry lets work run for, how many are past it, so withheld,
    and how many are due within `knowledge_collection_wide_ack_alert_days` of it, the days
    the server applies, its stored override first, read on this line's own connection:
    the count the retirement pass's metric makes (`collection_wide_ack.count_due`). Up to
    `_ACK_DUE_PAGES` pages of them, the count marked as at least that past them. A WARN
    while any is withheld or due soon, or while the registry cannot be read, never a FAIL:
    a withheld source serves nothing, the narrower answer."""
    from server.core import org_registry
    from server.core.errors import BackendUnavailableError
    from server.knowledge.app import collection_wide_ack
    from server.settings import ACK_ALERT_DAYS_SETTING as ALERT_DAYS

    async def read(client: Any, snapshot: Any) -> tuple[int, collection_wide_ack.DueCount]:
        refused = await org_registry.work_refused()
        if refused is None:
            raise BackendUnavailableError("the org registry is not read", operation="org_registry")
        days = int(setting_in_force(snapshot, ALERT_DAYS))
        counted = await collection_wide_ack.count_due(
            refused, alert_days=days, pages=_ACK_DUE_PAGES, ch=client
        )
        return days, counted

    try:
        days, counted = _doctor_overrides_read(
            "loom doctor counts sources due an acknowledgement", _ACK_DUE_READ_S, read
        )
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return _not_checked("collection_wide_ack", e, _ACK_DUE_READ_S)
    if not (counted.withheld or counted.due_soon):
        return (
            "collection_wide_ack",
            PASS,
            "no source is withheld or due soon for an acknowledgement",
        )
    plus = "+" if counted.more else ""
    return (
        "collection_wide_ack",
        WARN,
        f"{counted.withheld}{plus} source(s) read by every reader of their namespace are "
        "withheld past the deadline of an acknowledgement or an upstream_rights declaration, "
        f"and {counted.due_soon}{plus} are due within {days} days ({ALERT_DAYS}). Fix: a "
        "person admin of each namespace acknowledges or declares each source over HTTP; "
        "`loom worklist --namespace <ns> --kind acknowledgement_due` and `--kind "
        "declaration_due` list them.",
    )


_SETTINGS_NOTICES_READ_S = 10.0  # not a setting: a bound on one diagnostic read, not on serving


def _doctor_settings_notices_check() -> tuple[str, str, str]:
    """The `settings_notices` doctor line: the notices Deployment settings shows beside a
    value in force (`setting_notices.standing`), each value as the server applies it, its
    stored override first (`setting_in_force`). A WARN carrying each notice's sentence while
    any holds, such as `audit_reads_required` on a two-replica self-hosted ClickHouse, which
    refuses every read it covers while one replica is down; never a FAIL."""
    from server.insights.app import setting_notices

    async def read(client: Any, snapshot: Any) -> list[dict[str, Any]]:
        in_force = functools.partial(setting_in_force, snapshot)
        return await setting_notices.standing(client, in_force=in_force)

    try:
        notices = _doctor_overrides_read(
            "loom doctor reads setting notices", _SETTINGS_NOTICES_READ_S, read
        )
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return _not_checked("settings_notices", e, _SETTINGS_NOTICES_READ_S)
    if not notices:
        return ("settings_notices", PASS, "no notice holds for a value in force")
    return ("settings_notices", WARN, " ".join(n["text"] for n in notices))


_MIRROR_READINESS_READ_S = 10.0  # not a setting: a bound on one diagnostic read, not on serving


def _doctor_mirror_readiness_check() -> tuple[str, str, str]:
    """The `mirror_readiness` doctor line: green, red or unknown, each prerequisite that is
    not green, the rolling window while the switch is on and the fleet mark is red, and,
    while the switch is off, the restart step of its settings refusal, in the words
    Deployment settings shows (`mirror_readiness.describe`). A WARN while the switch is on
    and readiness is not green, since per-item paths then stay off; never a FAIL."""
    import asyncio

    from server.knowledge.app import mirror_readiness

    async def read(_client: Any) -> mirror_readiness.Readiness:
        return await mirror_readiness.state()

    try:
        readiness = asyncio.run(
            _doctor_client_read(
                "loom doctor reads mirror readiness", read, timeout_s=_MIRROR_READINESS_READ_S
            )
        )
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return _not_checked("mirror_readiness", e, _MIRROR_READINESS_READ_S)
    level = PASS if mirror_readiness.settled(readiness) else WARN
    return ("mirror_readiness", level, mirror_readiness.describe(readiness))


_VECTOR_COPY_READ_S = 30.0  # not a setting: a bound on one diagnostic read, not on serving


def _doctor_vector_copy_check(settings: Any) -> tuple[str, str, str]:
    """The `vector_copy` doctor line: PASS once the ledger records the migration past which,
    once every live server process of every deployment runs it, a chunk write stores the
    vector of every document chunk but an access mirror's and a derived shadow's in its
    coded copy alone; every copy is then complete
    (`server/knowledge/domain/vector_copy.py`). Before it, how many document namespaces'
    copies the previous build has completed, a PASS either way: the migration's runner
    completes the others before it applies the migration. The copies
    counted are those of the embedder that serves (`_doctor_models_served`): the
    environment's, or the saved configuration's where that serves. A WARN marked not
    checked where the doctor cannot read which serves, or where the saved configuration
    serves and does not open: the copies of no model it can name are the ones searches
    read."""
    import asyncio

    from server.core.ch import stops_when_cut
    from server.core.secrets_at_rest import root_names
    from server.embedding.embedder import served_model_label
    from server.knowledge.app import vector_copy_state

    async def read(client: Any, model: str) -> tuple[int, int] | None:
        # A read the bound below cuts stops in ClickHouse too, not at its own limit.
        with stops_when_cut():
            if await vector_copy_state.copies_whole(ch=client):
                return None
            return await vector_copy_state.census(model, ch=client)

    try:
        served = _doctor_models_served()  # outside the read: it runs its own event loop
        saved = served.saved_embedder
        if served.models_served is None:
            why = f": {served.unread}" if served.unread else ""
            return (
                "vector_copy",
                WARN,
                f"not checked: which model configuration serves could not be read{why}",
            )
        if served.models_served is False and saved is None:
            return (
                "vector_copy",
                WARN,
                "not checked: the configuration saved in Settings → Models & keys serves, "
                f"and it does not open with {root_names()}",
            )
        # A saved configuration's model is its stored label: it names no fake, prefix or
        # alias model, and a local one as `local` or `local:<alias>`.
        model = saved.model if saved else served_model_label(str(settings.embedding_model))
        counted = asyncio.run(
            _doctor_client_read(
                "loom doctor counts vector copies",
                functools.partial(read, model=model),
                timeout_s=_VECTOR_COPY_READ_S,
                check_authority=True,
            )
        )
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return _not_checked("vector_copy", e, _VECTOR_COPY_READ_S)
    if counted is None:
        return ("vector_copy", PASS, "complete: every chunk write stores its vector there")
    ready, total = counted
    if not total:
        return ("vector_copy", PASS, "no namespace holds document vectors")
    line = f"{ready:,} of {total:,} namespaces ready"
    if ready == total:
        return ("vector_copy", PASS, line)
    return ("vector_copy", PASS, f"{line}: the upgrade's migration copies the others first")


def _doctor_run_reads_durability_check(settings: Any) -> tuple[str, str, str]:
    """The `run_reads_durability` doctor line: how a run's record of the namespaces it
    read is stored. Its insert waits for a majority of the table's replicas, so on two
    ClickHouse replicas one replica down refuses the reads of every bot that can write and
    the `run.begin` of every run that is recorded."""
    from server.core import pg
    from server.memory.store import run_reads as run_reads_store
    from server.observability.problems import RUN_READS_TWO_REPLICAS

    name = "run_reads_durability"
    if pg.enabled():
        return (name, PASS, "the Postgres authority holds run reads")
    try:
        rows = _doctor_ch_query(
            settings, f"{run_reads_store.REPLICA_SHAPE_SQL} FORMAT JSONEachRow", {"db": database()}
        )
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return (name, WARN, f"could not read system tables: {e}")
    engine = str(rows[0]["engine"]) if rows else ""
    replicas = int(rows[0]["replicas"] or 0) if rows else 0
    shape = run_reads_store.shape(engine, replicas)
    if shape == "two_replicas":
        return (name, WARN, RUN_READS_TWO_REPLICAS)
    if shape == "quorum":
        return (name, PASS, f"{replicas} replicas take a majority quorum")
    if shape == "shared":
        return (name, PASS, "a shared engine holds every acknowledged insert")
    return (name, PASS, "one replica holds every acknowledged insert")


def _doctor_ch_read_checks(settings: Any | None) -> list[tuple[str, str, str]]:
    """The doctor lines that read ClickHouse; skipped (`settings` None) when it
    did not answer."""
    if settings is None:
        skipped = "skipped (ClickHouse not reachable)"
        return [
            ("otel_erasure_index", PASS, skipped),
            # Its configuration needs no ClickHouse, and readiness refuses a start on it.
            _doctor_sealing_config_check() or _sealing_line(PASS, skipped),
            *(
                (name, PASS, skipped)
                for name in (
                    "signing_keyring",
                    "trusted_proxies",
                    "keeper",
                    "clickhouse_memory",
                    "replica_consistency",
                    "run_reads_durability",
                    "block_number_columns",
                    "remove_empty_parts",
                    "restore_backlog",
                    "org_layer_name",
                    "repo_audience_config",
                    "session_search",
                    "sources_capped",
                    "collection_wide_ack",
                    "settings_notices",
                    "mirror_readiness",
                    "governance_journal",
                    "backups",
                    "restore_drill",
                    "vector_copy",
                    "last_restore",
                )
            ),
        ]
    return [
        _doctor_otel_erasure_index_check(settings),
        # Before the keyring's and the session search's: a key-manager root it unwraps opens
        # the signing keys and a saved model configuration (`_doctor_models_served`).
        _doctor_sealing_check(),
        _doctor_keyring_check(settings),
        _doctor_trusted_proxies_check(settings),
        _doctor_keeper_check(settings),
        _doctor_clickhouse_memory_check(settings),
        _doctor_replica_consistency_check(settings),
        _doctor_run_reads_durability_check(settings),
        _doctor_block_columns_check(settings),
        _doctor_empty_parts_check(settings),
        _doctor_restore_backlog_check(settings),
        _doctor_org_layer_name_check(settings),
        _doctor_repo_audience_check(settings),
        *_doctor_session_search_checks(),
        _doctor_sources_capped_check(),
        _doctor_collection_wide_ack_check(),
        _doctor_settings_notices_check(),
        _doctor_mirror_readiness_check(),
        _doctor_governance_journal_check(),
        _doctor_backups_check(settings),
        _doctor_restore_drill_check(settings),
        _doctor_vector_copy_check(settings),
        _doctor_last_restore_check(settings),
    ]


def _doctor_last_restore_check(settings: Any) -> tuple[str, str, str]:
    """The `last_restore` doctor line: the `restore_recovery_target` readiness check's
    answer (`restore_state.verdict`) from the same rows, read over HTTP. WARN while the last
    restore of either store missed its recovery target and no governance backup completed
    after it, else PASS (also with no restore recorded)."""
    from server.core import backup_points, deployment_config, restore_state

    json_rows = " FORMAT JSONEachRow"

    def stored(store: str) -> dict[str, Any] | None:
        sql = deployment_config.READ_SQL + json_rows
        rows = _doctor_ch_query(settings, sql, {"name": restore_state.row_name(store)})
        return deployment_config.stored_object(rows[0]) if rows else None

    def backed_up_after(at: datetime) -> bool:
        after = at.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        sql = backup_points.FIRST_COMPLETED_SQL + json_rows
        rows = _doctor_ch_query(settings, sql, {"g": "governance", "after": after})
        return bool(rows and int(rows[0]["n"]))

    try:
        rows = {store: stored(store) for store in restore_state.STORES}
        later = {store: backed_up_after(at) for store, at in restore_state.missed(rows).items()}
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("last_restore", WARN, f"could not read the last restore: {e}")
    ok, detail = restore_state.verdict(rows, later)
    return ("last_restore", PASS if ok else WARN, detail)


def _doctor_backups_check(settings: Any) -> tuple[str, str, str]:
    """The `backups` doctor line: the migration head `loom backup restore` can take every
    group at, each group's age from its backup there and its recovery point
    (`backup_groups.backups_check`), as `ops.health` reports it. Loom Lite takes no native
    backup: its data directory is its backup."""
    from server.core import backup_groups, backup_points
    from server.core.datetimes import naive_utc_now

    if settings.storage == "chdb":
        return ("backups", PASS, backup_groups.LITE)
    try:
        rows = _doctor_ch_query(settings, backup_points.RESTORABLE_SQL + " FORMAT JSONEachRow", {})
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("backups", WARN, f"could not read loom.backup_points: {e}")
    reading = backup_groups.restorable_set(backup_points.head_rows(rows))
    status, detail, repair = backup_groups.backups_check(reading, naive_utc_now())
    text = f"{detail}: {repair}" if repair else detail
    return ("backups", _DOCTOR_GRADE[status], text)


def _doctor_restore_drill_check(settings: Any) -> tuple[str, str, str]:
    """The `restore_drill` doctor line: the newest drill `loom restore-drill record` wrote,
    its class, its total against the recovery time and the indexes it built again. Loom
    Lite takes no native backup to drill: its data directory is its backup."""
    from datetime import timedelta

    from server.core import backup_points
    from server.core.backup_groups import LITE, duration_text
    from server.core.datetimes import naive_utc_now

    if settings.storage == "chdb":
        return ("restore_drill", PASS, LITE)
    try:
        rows = _doctor_ch_query(
            settings, backup_points.LATEST_DRILL_SQL + " FORMAT JSONEachRow", {}
        )
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("restore_drill", WARN, f"could not read loom.backup_points: {e}")
    drill = backup_points.drill_of(rows)
    if drill is None:
        return (
            "restore_drill",
            WARN,
            "none recorded: run loom restore-drill each release; see "
            "docs/operations/backup-and-recovery.md#the-restore-drill",
        )
    d = drill.detail
    timings = d.get("timings") or {}
    rebuilt = sum(int(r.get("rebuilt") or 0) for r in (d.get("index_rebuild") or {}).values())
    age = duration_text(naive_utc_now() - drill.finished_at)
    total = duration_text(timedelta(seconds=float(timings.get("total_s") or 0)))
    bound = duration_text(timedelta(seconds=float(d.get("bound_s") or 0)))
    rebuild = duration_text(timedelta(seconds=float(timings.get("index_rebuild_s") or 0)))
    text = (
        f"{'passed' if drill.passed else 'failed'} {age} ago ({d.get('capacity_class')}, "
        f"{total} of {bound}, {rebuilt} index scopes rebuilt in {rebuild})"
    )
    if drill.passed:
        return ("restore_drill", PASS, text)
    reasons = "; ".join(str(r) for r in d.get("reasons") or ())
    return ("restore_drill", FAIL, f"{text}: {reasons}" if reasons else text)


_GOVERNANCE_JOURNAL_READ_S = 30.0  # not a setting: a bound on one diagnostic read
_DOCTOR_GRADE = {"ok": PASS, "warn": WARN, "fail": FAIL}


def _doctor_governance_journal_check() -> tuple[str, str, str]:
    """The `governance_journal` doctor line: the journal's health as `ops.health` reports
    it (the store, the genesis, the failure domain, the coverage start and the first
    covered restore point), then the store's setup. FAIL when the store is unreachable or
    misconfigured, WARN when the recovery target is not met, else PASS."""
    import asyncio

    from server.workers import governance_journal_health as journal_health

    async def read(client: Any) -> tuple[Any, list[tuple[str, str]]]:
        h = await journal_health.health(ch=client)
        return h, await _governance_journal_setup(h)

    try:
        h, setup = asyncio.run(
            _doctor_client_read(
                "loom doctor reads the governance journal",
                read,
                timeout_s=_GOVERNANCE_JOURNAL_READ_S,
            )
        )
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return ("governance_journal", FAIL, f"not checked: {type(e).__name__}")
    grade = _DOCTOR_GRADE[h.status()]
    lines = [h.detail()]
    if h.repair:
        lines.append(h.repair)
    for line_grade, text in setup:
        lines.append(text)
        if line_grade == FAIL or (line_grade == WARN and grade == PASS):
            grade = line_grade
    if h.limitation and h.limitation not in lines:
        lines.append(h.limitation)
    return ("governance_journal", grade, "; ".join(lines))


async def _governance_journal_setup(h: Any) -> list[tuple[str, str]]:
    """The journal store's setup lines, whenever the store answered: before the drainer's
    first pass too, as before go-live. A setup read that fails is its own FAIL line."""
    from server.workers import governance_journal_health as journal_health

    if h.store is None or not h.reachable:
        return []
    try:
        return await journal_health.store_setup(h.store)
    except Exception as e:  # noqa: BLE001 — a doctor line names a failed check, never crashes
        return [(FAIL, f"the journal store's setup was not read ({type(e).__name__})")]


_GRADE_BY_SEVERITY = {"error": FAIL, "warn": WARN, "info": PASS}


def _doctor_reader_probe(settings: Any) -> tuple[str, str]:
    """Whether ClickHouse accepts the boot probe's read as LOOM_CH_READER_USER,
    under the caller-shaped caps: `("ok", "")`, `("failing", <error>)`, or
    `("not_probed", <reason>)`. The reason is empty when the user is unset or
    ClickHouse does not answer (`clickhouse_reachable` says so), and names the
    missing table before migrations created loom.memory."""
    import httpx

    from server.core.ch import (
        BEFORE_MIGRATIONS_CODES,
        READER_PROBE_SQL,
        caller_shaped,
        statement_settings,
    )
    from server.core.ch_errors import error_code

    if not settings.ch_reader_user or not settings.ch_host:
        return "not_probed", ""
    base, _ = _doctor_ch_endpoint(settings)
    auth = (str(settings.ch_reader_user), str(settings.ch_password))
    with caller_shaped():
        query = {k: str(v) for k, v in statement_settings(READER_PROBE_SQL).items()}
    try:
        with httpx.Client(timeout=10.0) as c:
            r = c.post(f"{base}/", params=query, content=qualify(READER_PROBE_SQL), auth=auth)
    except httpx.HTTPError:
        return "not_probed", ""
    if r.status_code != 200:
        if error_code(r.text) in BEFORE_MIGRATIONS_CODES:
            return "not_probed", "reader user not probed: loom.memory missing"
        return "failing", r.text.strip()
    if r.text.split("\t")[0] != settings.ch_reader_user:
        return "failing", ""
    return "ok", ""


@functools.cache  # read once a run: every line that needs them asks
def _doctor_overrides() -> None:
    """Adopt the deployment's runtime setting overrides, read once from its stores
    (`_doctor_overrides_read`), as a server's refresh adopts them, so a LIVE setting
    reads what a running server reads. The deployment check runs first, so overrides are
    read only from the stores of the deployment this configuration names
    (`pg_profile.check_configured`). Bounded at 5 s; where ClickHouse is not configured,
    the check refuses or the read fails, the environment's values stand, as at a server's
    boot before its first refresh."""
    from server.core import settings_overrides
    from server.settings import settings

    if not settings.ch_host:
        return

    async def adopt(_client: Any, snapshot: Any) -> None:
        settings_overrides.adopt(snapshot)

    try:
        _doctor_overrides_read("loom doctor reads the runtime setting overrides", 5, adopt)
    except Exception:  # noqa: BLE001 — a doctor line must never crash the doctor
        return


@functools.cache  # `--json` builds the problem list twice; read once
def _doctor_tier_failures() -> tuple[Any, ...] | None:
    """The failing code-index tiers as `/v1/health` reports them, read once from
    ClickHouse; None when they cannot be read (ClickHouse down or slow past 5 s, or the
    registry unread): the doctor then says nothing of them. The same read fills the
    out-of-date coverage gaps (`event_coverage_gaps.gaps`), graded with the deployment's
    runtime overrides (`_doctor_overrides`)."""
    import asyncio

    from server.code.app.index import repo_registry, tier_health
    from server.memory.app import event_coverage_gaps
    from server.settings import settings

    if not settings.code_intel_enabled or not settings.ch_host:
        return None  # nothing runs a tier, or no ClickHouse to read
    _doctor_overrides()  # the thresholds `/v1/health` grades with

    async def read(_client: Any) -> tuple[Any, ...] | None:
        if not repo_registry.registry_read():
            return None  # which entries are configured is unknown: say nothing
        await tier_health.refresh_failing()
        await event_coverage_gaps.refresh()
        return tier_health.problem_rows()

    _read_code_registry()  # the self-service entries too; a no-op once a read succeeded
    try:
        # bounded: with ClickHouse down, `clickhouse_reachable` already says so
        return asyncio.run(_doctor_client_read("reads", read, timeout_s=5))
    except Exception:  # noqa: BLE001 — a doctor line must never crash the doctor
        return None


def _read_code_registry() -> None:
    """Read the self-service registry, bounded; a failure leaves it unread."""
    import asyncio

    from server.code.app.index import repo_registry
    from server.settings import settings

    if repo_registry.registry_read() or not settings.ch_host:
        return

    async def read(_client: Any) -> None:
        await repo_registry.refresh_db_repos(force=True)

    try:
        asyncio.run(_doctor_client_read("reads", read, timeout_s=5))
    except Exception:  # noqa: BLE001 — a doctor line must never crash the doctor
        return


def _doctor_egress() -> tuple[tuple[Any, ...], bool]:
    """The last hour's calls to unlisted hosts and whether enforce waits for a process
    without the check, read once from ClickHouse as `/v1/health` reads them; neither
    when ClickHouse cannot be read within 5 s."""
    import asyncio

    from server.observability import egress
    from server.settings import settings

    if not settings.ch_host:
        return (), False

    async def read(_client: Any) -> tuple[tuple[Any, ...], bool]:
        return await egress.refusals_for_health(), await egress.egress_state() == "pending"

    try:
        return asyncio.run(
            _doctor_client_read("loom doctor reads outbound hosts", read, timeout_s=5)
        )
    except Exception:  # noqa: BLE001 — a doctor line must never crash the doctor
        return (), False


@dataclass(frozen=True)
class _Served:
    """Which model configuration serves, as the doctor grades it: whether the environment's
    settings do (`HealthState.models_served`); where a saved configuration serves instead
    (False), its embedder, None where no root this environment holds opens it;
    why the gateway check refuses the saved configuration ('' when it does not); and,
    where which serves is unknown (None), why the read failed
    (`HealthState.models_unread`)."""

    models_served: bool | None
    saved_embedder: SavedEmbedder | None = None
    refused: str = ""
    unread: str = ""


@functools.cache  # `--json` builds the problem list twice; read once
def _doctor_models_served() -> _Served:
    """Which configuration serves, from the committed row of what
    `_doctor_saved_configurations` reads, as the server picks it at boot
    (`provider_runtime.load_active_configuration`): the environment's settings with none
    saved or a reset to them, else the saved configuration, whose envelope is opened in
    memory with the roots this environment holds, as the server opens it, to read its
    embedder and which keys it holds; no key's value leaves this function. An envelope
    sealed under a sealing root this environment does not hold (the `sealing_root` line,
    which runs first, asks the key manager) leaves which serves unread. Read whatever
    the environment's embedder is, as the saved one replaces it. Where the gateway check
    refuses the saved configuration the server keeps the environment's settings, holds
    model work and starts without the embedder check, so they are graded as served. That
    check reads LIVE settings, such as `model_endpoint_insecure_allowed`, so the
    deployment's runtime overrides are adopted first (`_doctor_overrides`), whichever doctor
    line asks first: it grades as a running server's configuration refresh does, while a
    boot checks before it adopts them."""
    from server.auth import sealing
    from server.core.secrets_at_rest import SealingUnavailable
    from server.insights.app.provider_credentials import open_configuration
    from server.insights.app.provider_runtime import gateway_refusal, setup_embedder
    from server.insights.domain.provider_setup import committed_configuration

    _doctor_overrides()  # first: the gateway check reads LIVE settings
    rows = _doctor_saved_configurations()
    if isinstance(rows, str):
        return _Served(None, unread=rows)
    saved = committed_configuration(rows)
    if saved is None or saved["state"] == "environment":  # the environment's settings serve
        return _Served(True)
    try:
        setup = open_configuration(str(saved["envelope"]), warn=False)
    except ValueError:
        return _Served(False)
    except SealingUnavailable as e:
        # A refused sealing configuration says why, as `sealing_root` names it.
        return _Served(None, unread=sealing.configuration_refusal() or str(e))
    if refusal := gateway_refusal(setup):
        return _Served(True, refused=refusal)
    return _Served(False, setup_embedder(setup))


_SAVED_CONFIGURATIONS_READ_S = 5.0  # not a setting: a bound on one diagnostic read


def _doctor_saved_configurations() -> list[dict[str, Any]] | str:
    """The model provider configurations, newest first, as the boot reads them
    (`boot.held_configuration_rows`): an empty list before the migrations or the first
    boot. Where they cannot be read, why (`_read_failure`, or the setting that is not
    set). The read returns the rows as stored, each envelope sealed, so its errors carry
    no provider key, and `_read_failure` prints no Postgres driver text, which can quote
    LOOM_PG_DSN; `_doctor_models_served` opens the envelope and prints nothing of it.
    A ClickHouse that records another authority than the configured one is unread, as the
    boot refuses it. Which store holds them:
    docs/architecture/llm-architecture.md#selection."""
    import asyncio

    from server.boot import held_configuration_rows
    from server.core import pg, pg_profile
    from server.core.ch import BEFORE_MIGRATIONS_CODES
    from server.core.ch_errors import error_code
    from server.settings import settings

    if not settings.ch_host:
        return "LOOM_CH_HOST is not set"

    async def read(client: Any) -> list[dict[str, Any]]:
        # The record first in either mode: one naming another authority than this
        # configuration's is refused, as the boot refuses it.
        recorded = await pg_profile.recorded_authority(client)
        if pg.enabled():
            # No boot has recorded it (`loom migrate` ran, nothing booted): none saved.
            if recorded is None:
                return []
            await pg_profile.check_configured(client)
        return await held_configuration_rows(client)

    try:
        return asyncio.run(
            _doctor_client_read(
                "loom doctor reads the saved model configuration",
                read,
                timeout_s=_SAVED_CONFIGURATIONS_READ_S,
            )
        )
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        # The connection or the authority record: no database or table yet, so the first
        # boot migrates and finds nothing saved; anything else, or the bound, unknown.
        if error_code(e) in BEFORE_MIGRATIONS_CODES:
            return []
        return _read_failure(e, _SAVED_CONFIGURATIONS_READ_S)


def _read_failure(e: Exception, bound_s: float) -> str:
    """Why a diagnostic read failed, on one line: `<ExceptionType>: <message>` for an error
    whose text ClickHouse, Loom's Postgres or chDB checks or the operating system writes,
    with SQL passwords and hashes redacted. Other errors may quote a setting's value,
    so only their type and code from `error_summary` are shown. A read that did not
    answer gives its time limit."""
    from clickhouse_connect.driver.exceptions import DatabaseError

    from server.core.ch_errors import redact_sql_error
    from server.core.chdb import ChdbUnavailable
    from server.core.error_summary import error_summary
    from server.core.pg import AuthorityMismatch, PostgresUnavailableError

    if isinstance(e, TimeoutError) and not str(e):
        return f"TimeoutError: no answer within {bound_s:g} s"
    text = redact_sql_error(" ".join(str(e).split()))
    if text and isinstance(
        e, (DatabaseError, AuthorityMismatch, PostgresUnavailableError, ChdbUnavailable, OSError)
    ):
        return f"{type(e).__name__}: {text}"
    return error_summary(e)


def _doctor_problems() -> list[Any]:
    """The shared problem list as the doctor sees it: settings, and the failing
    code-index tiers, out-of-date coverage gaps and calls to unlisted outbound hosts read
    once from ClickHouse, with their repositories, forge hosts and outbound hosts named,
    and whether a saved model configuration serves instead of the environment's —
    no probed dim, breaker or lease before boot. It first adopts the deployment's runtime
    setting overrides (`_doctor_overrides`), so every problem is graded as a running server
    grades it; with ClickHouse unconfigured or not answering, the environment's values.
    Empty when settings do not load (the `settings_load` check already says so)."""
    try:
        from server.code.app.index import tier_health
        from server.code.app.index.sandbox import job_owed, layout_refusal, sandbox_available
        from server.code.domain.index.repos import known_repo_count
        from server.core import settings_overrides
        from server.memory.app import event_coverage_gaps
        from server.observability.problems import HealthState, Problem, collect_problems
        from server.settings import OUTBOUND_HOSTS_MODE_SETTING, settings

        _doctor_overrides()  # first: every problem is graded with them
        tiers = _doctor_tier_failures()
        status, detail = _doctor_reader_probe(settings)
        served = _doctor_models_served()
        egress_refusals, egress_pending = _doctor_egress()
        # Probed on every host: the probe's warning, printed above the checks, is where a
        # refused add sends the operator. A problem only where a repository job is owed.
        sandboxed = sandbox_available()
        problems = collect_problems(
            settings,
            HealthState(
                repo_sandbox=sandboxed if job_owed() else None,
                code_repos=known_repo_count(),
                repo_sandbox_refusal=layout_refusal(),
                ch_reader_ok={"ok": True, "failing": False}.get(status),
                ch_reader_error=detail if status == "failing" else "",
                code_tier_failures=tiers,
                code_tier_names="all",  # the host's own view, with the deployment's credentials
                # the same read as `tiers`; None when it did not run
                code_tier_passing_lags=tier_health.passing_lags() if tiers is not None else None,
                out_of_date_gaps=event_coverage_gaps.gaps(),
                out_of_date_names=True,  # only the operator runs the doctor
                counts_shown=True,  # the operator's: every org's counts
                endpoint_names="hosts",
                egress_refusals=egress_refusals,
                egress_names="hosts",
                egress_pending=egress_pending,
                egress_mode_ignored=settings_overrides.ignored(OUTBOUND_HOSTS_MODE_SETTING),
                # The settings and keys graded are the environment's; a saved
                # configuration, when one serves, is graded by what it holds.
                models_served=served.models_served,
                models_unread=served.unread,
                saved_embedder=served.saved_embedder,
                refused_configuration=served.refused,
                # graded as a restart reads it: the boot refuses before the overrides apply
                rerank_refusal_at_boot=settings_overrides.as_started().rerank_default_refusal(),
            ),
        )
        if status == "not_probed" and detail:
            problems.append(
                Problem("ch_reader_user_not_probed", "info", detail, "run `loom migrate`.")
            )
        return problems
    except Exception:  # noqa: BLE001 — a doctor line must never crash the doctor
        return []


def _problem_checks(problems: list[Any]) -> list[tuple[str, str, str]]:
    """Render problems as doctor lines: `problem:<code>`, graded error→FAIL,
    warn→WARN, info→PASS, detail `message Fix: …` — the same list `/v1/health`
    carries, so the two surfaces cannot disagree. A problem about the data a deployment
    holds (`NOT_DEPLOYMENT_FAULTS`) is at most WARN, as it never degrades `status`: the
    doctor's exit code is a deployment gate too."""
    from server.observability.problems import NOT_DEPLOYMENT_FAULTS

    def grade(p: Any) -> str:
        g = _GRADE_BY_SEVERITY.get(p.severity, WARN)
        return WARN if g == FAIL and p.code in NOT_DEPLOYMENT_FAULTS else g

    return [(f"problem:{p.code}", grade(p), f"{p.message} Fix: {p.fix}") for p in problems]


def _run_doctor_checks(allowed_roles: tuple[str, ...] = ()) -> list[tuple[str, str, str]]:
    """The live checks (Python, settings, JWT, ClickHouse, LLM) followed
    by the shared problem list, as (name, grade, detail). `allowed_roles` is
    `--pg-allow-role`, for a cell's checks."""
    return (
        _run_live_checks(allowed_roles)
        + _code_mirror_checks()
        + _problem_checks(_doctor_problems())
    )


def _code_mirror_checks() -> list[tuple[str, str, str]]:
    try:
        from server.code.app.index.mirrors import doctor_checks

        _read_code_registry()  # the entries the checks list refuse until it is read
        return doctor_checks()
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return [("code_mirrors", WARN, f"not checked: {type(e).__name__}: {e}")]


def _run_live_checks(allowed_roles: tuple[str, ...] = ()) -> list[tuple[str, str, str]]:
    """Run the doctor's live checks and return them as (name, grade, detail)
    with grade one of PASS / WARN / FAIL.

    Shared by `_cmd_doctor` and `_cmd_report`. Each check captures its own
    exception to stay independent — one failure doesn't short-circuit the rest.
    """
    import sys

    checks: list[tuple[str, str, str]] = []  # (name, grade, detail)

    # 1. Python version (matches pyproject's requires-python>=3.12)
    py = sys.version_info
    py_ok = (py.major, py.minor) >= (3, 12)
    checks.append(
        (
            "python_version",
            _grade(py_ok),
            f"{py.major}.{py.minor}.{py.micro}"
            + ("" if py_ok else " — Loom requires Python 3.12 or newer"),
        )
    )

    # 2. Settings load (Pydantic surfaces missing env vars cleanly).
    try:
        from server.settings import settings

        ch_host = settings.ch_host
        jwt_secret_present = bool(settings.jwt_secret)
        settings_ok = bool(ch_host)
    except Exception as e:  # noqa: BLE001 — doctor reports any settings load failure
        checks.append(("settings_load", FAIL, f"{type(e).__name__}: {e}"))
        settings_ok = False
        ch_host = ""
        jwt_secret_present = False
    else:
        checks.append(
            (
                "settings_load",
                _grade(settings_ok),
                "loaded" if settings_ok else "LOOM_CH_HOST is empty",
            )
        )

    # 3. JWT secret. FAIL when empty even if auth_required is off — the secret
    # is needed for `loom mint-token` and the dashboard's token minting. WARN when it is
    # the checked-in dev default with auth on: the server
    # boots and works, and anyone with the repo can mint tokens it accepts.
    if not jwt_secret_present:
        jwt_grade, jwt_detail = (
            FAIL,
            "LOOM_JWT_SECRET is empty — `loom mint-token` and minting in the dashboard will fail",
        )
    elif settings_ok and (dev_warning := dev_jwt_secret_warning()):
        jwt_grade, jwt_detail = WARN, dev_warning
    else:
        jwt_grade, jwt_detail = PASS, "set"
    checks.append(("jwt_secret", jwt_grade, jwt_detail))
    if settings_ok and (not settings.cell or not ch_host):
        checks.append(_doctor_scim_token_check(settings))

    # 4. ClickHouse reachability. HTTP probe avoids spinning up asyncio.
    if not settings_ok or not ch_host:
        ch_ok, ch_detail = False, "skipped (no LOOM_CH_HOST configured)"
    else:
        ch_ok, ch_detail = _doctor_ch_reachable(settings, ch_host)
    checks.append(("clickhouse_reachable", _grade(ch_ok), ch_detail))
    if settings_ok and settings.cell and ch_host and not ch_ok:
        checks.append(_doctor_scim_token_check(settings))

    # 4a. The checks boot runs before it migrates: version, database, grants.
    checks.append(
        _doctor_preflight_check()
        if settings_ok and ch_ok
        else ("clickhouse_preflight", WARN, "skipped (ClickHouse not reachable)")
    )
    checks.append(
        _doctor_clickhouse_version()
        if settings_ok and ch_ok
        else ("clickhouse_version", WARN, "skipped (ClickHouse not reachable)")
    )

    # 4b. The OTel erasure index and the signing keyring: only once ClickHouse answered.
    checks += _doctor_ch_read_checks(settings if settings_ok and ch_ok else None)

    # 4c. The document bucket's noncurrent-version expiry; a bucket read, no ClickHouse.
    if settings_ok:
        checks.append(_doctor_bucket_lifecycle_check(settings))

    # 4d. A cell's state, its tenancy marker and its org triggers (LOOM_CELL set only).
    if settings_ok and ch_ok and settings.cell:
        from server.cli import doctor_cell

        checks += doctor_cell.cell_checks(allowed_roles)

    # 4d. The SQL surface's grants in Postgres, read through ClickHouse (Postgres only).
    if settings_ok and ch_ok:
        checks += _sql_surface_checks()
    # 4e. The content warehouses' backups, deleted orgs' warehouses, the orgs due for
    # dedicated shards, the shards whose rewrite waits past its bound, those whose daily
    # step is late and what the content cutover would refuse (Postgres only).
    if settings_ok:
        checks += (
            _content_backups_checks()
            + _deleted_org_warehouse_checks()
            + _content_capacity_checks()
            + _content_compaction_checks()
            + _content_daily_step_checks()
            + _content_cutover_checks()
        )

    # 5. LLM provider resolution: what extraction runs on and
    # what decided it; WARN when the provider was inferred (or named) but its
    # key is absent — the runtime then falls back to the echo client. Then whether the
    # served embedder's token count loads.
    if settings_ok:
        checks += [_doctor_llm_provider_check(), _doctor_token_encoder_check(ch_ok)]
    else:
        checks += [
            (name, PASS, "skipped (settings did not load)")
            for name in ("llm_provider", "token_encoder")
        ]

    return checks


_SQL_SURFACE_READ_S = 60.0  # not a setting: a bound on one diagnostic read, not on serving


def _sql_surface_checks() -> list[tuple[str, str, str]]:
    """Under the Postgres authority, the SQL surface as each replica reads it
    (`sql_surface_pg.doctor_checks`); nothing under ClickHouse-only."""
    import asyncio

    from server.core import pg

    if not pg.enabled():
        return []
    from server.insights.app import sql_surface_pg

    try:
        # Each request of the probe's login and read, in a thread, times out within
        # LOGIN_WITHIN_S (30 s), so the thread ends soon after this gives up.
        return asyncio.run(
            _doctor_client_read(
                "loom doctor reads the SQL surface",
                sql_surface_pg.doctor_checks,
                timeout_s=_SQL_SURFACE_READ_S,
            )
        )
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return [("sql_surface", WARN, f"not checked: {_read_failure(e, _SQL_SURFACE_READ_S)}")]


# Not a setting: a bound on one content shard diagnostic's reads, not on serving.
_CONTENT_READ_S = 60.0
_CONTENT_CLOSE_S = 5.0  # not a setting: a bound on closing the shard clients after a read


def _content_backups_checks() -> list[tuple[str, str, str]]:
    """Under the Postgres authority, the `content_backups` line: what keeps a content
    warehouse from a window of restorable backups (`content_backups.findings`): what the
    boot refuses, a Cloud configuration that falls short and a shard with no recent
    complete backup; nothing under ClickHouse-only."""
    from server.core import pg

    if not pg.enabled():
        return []
    from server.knowledge.app import content_backups

    passed = "every content warehouse holds a backup window"
    return _findings_line("content_backups", content_backups.findings, passed)


def _deleted_org_warehouse_checks() -> list[tuple[str, str, str]]:
    """Under the Postgres authority, the `deleted_org_warehouses` line: each service of a
    deleted org's dedicated warehouses that still answers once their backups expired, to
    delete (`org_delete_content.findings`). A line of its own: a failed read here leaves
    the `content_backups` line's findings standing. Nothing under ClickHouse-only."""
    from server.core import pg

    if not pg.enabled():
        return []
    from server.erasure.app import org_delete_content

    passed = "no deleted org's warehouse is left to delete"
    return _findings_line("deleted_org_warehouses", org_delete_content.findings, passed)


def _content_daily_step_checks() -> list[tuple[str, str, str]]:
    """Under the Postgres authority, the `content_daily_step` line: a FAIL for each content
    shard whose handed keys have waited for the masking pass's daily step past the
    compaction interval plus a day, and a WARN for the shards that did not answer
    (`content_masking.findings`); nothing under ClickHouse-only."""
    from server.core import pg

    if not pg.enabled():
        return []
    from server.erasure.app import content_masking

    passed = (
        "no content shard's handed keys have waited for the daily step past the compaction "
        "interval plus a day"
    )
    return _findings_line("content_daily_step", content_masking.findings, passed)


def _content_cutover_checks() -> list[tuple[str, str, str]]:
    """Under the Postgres authority, the `content_cutover` line: a WARN for each waiting
    erasure the content cutover's copy would refuse or the release leg has not finished and
    each thing a content writer lacks, as `loom content cutover check` names them
    (`content_cutover_check.refusals`); nothing under ClickHouse alone. A WARN, not a
    FAIL: this build serves without them, and the build that switches documents onto
    content shards refuses them at its boot."""
    from server.core import pg

    if not pg.enabled():
        return []
    from server.knowledge.app import content_cutover_check

    async def findings() -> list[tuple[str, str]]:
        refused = await _doctor_client_read(
            "loom doctor reads what the content cutover would refuse",
            lambda _client: content_cutover_check.refusals(),
            timeout_s=_CONTENT_READ_S,
        )
        return [(WARN, text) for text in refused]

    return _findings_line("content_cutover", findings, content_cutover_check.CLEAN)


def _findings_line(
    line: str, findings: Callable[[], Awaitable[list[tuple[str, str]]]], passed: str
) -> list[tuple[str, str, str]]:
    """Doctor line `line` from `findings`' (grade, text) pairs, read within
    `_CONTENT_READ_S`: a WARN when the read fails, `passed` when it finds nothing."""
    import asyncio

    from server.core import ch, pg

    async def go() -> list[tuple[str, str]]:
        try:
            async with asyncio.timeout(_CONTENT_READ_S):
                return await findings()
        finally:
            # No pool or shard client keyed by this loop stays behind once it closes. A
            # failed close neither skips the other nor replaces what the read answered.
            # Only the shard clients' close is cut off: they leave their map before they
            # close, so none is reused. asyncpg bounds the pool's close by its command
            # timeout, and cutting it off would leave the pool registered to this loop.
            try:
                async with asyncio.timeout(_CONTENT_CLOSE_S):
                    await ch.disconnect_content_shard_clients()
            except Exception:  # noqa: BLE001 — closing is best effort; the line is the read's
                pass
            try:
                await pg.close_pool()
            except Exception:  # noqa: BLE001 — closing is best effort; the line is the read's
                pass

    try:
        found = asyncio.run(go())
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return [(line, WARN, f"not checked: {_read_failure(e, _CONTENT_READ_S)}")]
    if not found:
        return [(line, PASS, passed)]
    return [(line, FAIL if grade == FAIL else WARN, text) for grade, text in found]


def _content_capacity_checks() -> list[tuple[str, str, str]]:
    """Under the Postgres authority, the `content_capacity` line: each org whose chunks
    pass a tenth of a content shard's while it holds chunks on pooled shards and has no
    dedicated shard, which takes them, each namespace that holds more chunks on one shard
    than a shard holds, which spreads over shards, the pooled shards or an org's dedicated
    ones when no shard of the set that placement draws from is under its target size, the
    shards that placement leaves out for totals more than an hour behind, and the shards
    that did not answer (`content_capacity.findings`); nothing under ClickHouse-only."""
    from server.core import pg

    if not pg.enabled():
        return []
    from server.knowledge.app import content_capacity

    passed = (
        f"every org past {content_capacity.dedicated_chunks()} chunks has dedicated shards, "
        "no namespace holds more chunks on one shard than a shard holds, and new namespaces "
        "have a shard under its target size to start on"
    )
    return _findings_line("content_capacity", content_capacity.findings, passed)


def _content_compaction_checks() -> list[tuple[str, str, str]]:
    """Under the Postgres authority, the `content_compaction` line, from the compaction
    worker's cursor: a PASS when no shard waits past its bound, else a WARN for each serving
    content shard whose rewrite waits for a writer replica past its compaction bound, naming
    its warehouse, and one for the shards the cursor had no room to name. The content
    directory's registry is read only for a shard past its bound.

    While the worker is off (`erasure_reclaim_enabled` false), no look moves the cursor, so
    the line says the pass is off and reads nothing. Nothing under ClickHouse-only."""
    import asyncio

    from server.core import pg
    from server.settings import settings
    from server.workers.registry import enabled_worker_names

    if not pg.enabled():
        return []
    if "content_compaction" not in enabled_worker_names():
        # No look runs, so the cursor the last pass left says nothing now.
        off = (
            "the content compaction is off (LOOM_ERASURE_RECLAIM_ENABLED is false): no "
            "content shard runs the compaction pass "
            "(docs/architecture/content-shards.md#the-compaction-pass): masked rows stay in "
            "their parts until merges, and erased heads, unreferenced access groups and the "
            "centres of slices with an erased version are kept; set it true to run the pass"
        )
        return [("content_compaction", WARN, off)]
    from server.core import content_directory
    from server.erasure.workers import content_compaction

    async def waiting(client: Any) -> tuple[dict[int, tuple[float, str]], int]:
        late, left = await content_compaction.waiting_past_bound(client)
        if not late:
            # No shard to name: a registry read could only fail the line.
            return {}, left
        # A shard the registry no longer serves has nothing left to rewrite; the worker's
        # next look drops it from the cursor.
        shards = (await content_directory.registry()).shards
        serving = {
            s: (hours, shards[s].warehouse)
            for s, hours in late.items()
            if s in shards and shards[s].state != content_directory.REPLACED
        }
        return serving, left

    try:
        late, left = asyncio.run(
            _doctor_client_read(
                "loom doctor reads the content compaction's cursor",
                waiting,
                timeout_s=_CONTENT_READ_S,
            )
        )
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return [("content_compaction", WARN, f"not checked: {_read_failure(e, _CONTENT_READ_S)}")]
    if not late and not left:
        passed = "no content shard's rewrite waits for a writer replica past its bound"
        return [("content_compaction", PASS, passed)]
    interval = settings.content_compaction_interval_hours
    lines = [
        (
            "content_compaction",
            WARN,
            f"content shard {shard}'s rewrite has waited for a writer replica {hours:.1f} h "
            f"past its compaction bound; it runs on the replicas that answer once {interval} h "
            f"past the bound: bring warehouse {warehouse}'s writer replicas back, or record "
            "the least its writer service keeps (`loom content warehouse set "
            f"--warehouse {warehouse} --writer-replicas <n> --apply`)",
        )
        for shard, (hours, warehouse) in sorted(late.items())
    ]
    if left:
        text = (
            f"the compaction's cursor had no room to name {left} more content shards whose "
            "run failed or whose rewrite waits for a writer replica: the next pass over "
            "every shard runs them, and this line checks none of them"
        )
        lines.append(("content_compaction", WARN, text))
    return lines


def _stray_org_checks(budget_s: float) -> list[tuple[str, str, str]]:
    """`--stray-orgs`, on a cell only (LOOM_CELL set)."""
    from server.settings import settings

    if not settings.cell:
        return [("cell_stray_orgs", WARN, "not read: LOOM_CELL is unset (no cell)")]
    from server.cli import doctor_cell

    return doctor_cell.stray_org_checks(budget_s)


def _client_checks(args: argparse.Namespace) -> list[tuple[str, str, str]]:
    """`loom doctor --client`: the checks from the machine a
    coding agent runs on, with the CLI's own HTTP helpers. A crash in one of
    them is a FAIL line, never a crash of the doctor."""
    try:
        from server.cli._client import get_json, post_op
        from server.cli.doctor_client import client_checks

        return client_checks(args, get_json=get_json, post_json=post_op)
    except Exception as e:  # noqa: BLE001 — a doctor line must never crash the doctor
        return [("client", FAIL, f"client checks crashed: {type(e).__name__}: {e}")]


def _without_repeated_problems(
    checks: list[tuple[str, str, str]], client: list[tuple[str, str, str]]
) -> list[tuple[str, str, str]]:
    """The client lines without each `client:server:<code>` whose code the host's own
    list prints as a `problem:<code>` line graded WARN or FAIL: on the server's host both
    lists hold it. A host PASS (an `info` there) hides nothing, or a server's warning
    would be lost. The whole code is compared: a code can hold a colon."""
    printed = {
        name.removeprefix("problem:")
        for name, grade, _ in checks
        if name.startswith("problem:") and grade in (WARN, FAIL)
    }
    return [
        line
        for line in client
        if not line[0].startswith("client:server:")
        or line[0].removeprefix("client:server:") not in printed
    ]


def _client_machine_grades(
    checks: list[tuple[str, str, str]], client: list[tuple[str, str, str]]
) -> list[tuple[str, str, str]]:
    """Under `--client`, a machine whose server answered
    `/v1/health` clean is a client. Its own direct ClickHouse probe (run only
    because a `.env` loaded here) is then not a failure — the hooks and the
    MCP server go through the server, which reaches ClickHouse itself — so a
    FAIL on `clickhouse_reachable` becomes a WARN that says so. Anything else,
    and a server that did not answer, is left as graded."""
    server = next((c for c in client if c[0] == "client:server"), None)
    if server is None or server[1] != PASS:
        return checks
    note = (
        " — not required on a client machine: the server answers and reaches "
        "ClickHouse itself; the hooks and the MCP server go through it. Ignore, or "
        "run `loom doctor` from outside a checkout to skip the server checks."
    )
    return [
        (name, WARN, detail + note)
        if name == "clickhouse_reachable" and grade == FAIL
        else (name, grade, detail)
        for name, grade, detail in checks
    ]


def _cmd_doctor(_args: argparse.Namespace) -> int:
    """Diagnose common pre-boot misconfigurations.

    Reports every check before exiting (not just the first failure), so the
    operator sees the full picture. Exit 0 = nothing failed (warnings are
    listed but do not fail); 1 = at least one FAIL.
    """
    from server.cli import doctor_security

    if refusal := doctor_security.usage_refusal(_args):
        print(f"ERROR: {refusal}", file=sys.stderr)
        return 2
    if getattr(_args, "security", False):
        return doctor_security.run_security(_args)
    checks = _run_doctor_checks(tuple(getattr(_args, "pg_allow_role", None) or ()))
    if getattr(_args, "capacity", False):
        from server.cli.doctor_capacity import capacity_checks

        checks += capacity_checks(
            _args.capacity_org, _args.capacity_namespace, check=getattr(_args, "check", False)
        )
    elif getattr(_args, "capacity_org", None) or getattr(_args, "capacity_namespace", None):
        checks.append(("capacity_scope", FAIL, "scope selection requires --capacity"))
    if getattr(_args, "check", False) and not getattr(_args, "capacity", False):
        checks.append(("capacity_check", FAIL, "--check requires --capacity"))
    if getattr(_args, "stray_orgs", False):
        checks += _stray_org_checks(_args.stray_orgs_budget)
    if getattr(_args, "rollback_to", None) is not None:
        from server.cli.doctor_rollback import QUIET_S, WINDOW_S, rollback_checks

        checks += rollback_checks(
            _args.rollback_to,
            quiet_s=_args.quiet_s or QUIET_S,
            window_s=_args.writers_window_s or WINDOW_S,
        )
    elif any(getattr(_args, f, None) is not None for f in ("quiet_s", "writers_window_s")):
        checks.append(
            ("rollback_flags", FAIL, "--quiet-s and --writers-window-s require --rollback-to")
        )
    # The client's side of the same picture, when asked.
    client = _client_checks(_args) if getattr(_args, "client", False) else []
    client = _without_repeated_problems(checks, client)
    checks = _client_machine_grades(checks, client) + client
    failed = [name for name, grade, _ in checks if grade == FAIL]
    warned = [name for name, grade, _ in checks if grade == WARN]
    if getattr(_args, "json", False):
        from server.core import instances

        # The same problem list `/v1/health` carries, for scripts.
        print(
            json.dumps(
                {
                    "ok": not failed,
                    # This build's last migration: the number `--rollback-to` takes.
                    "schema_version": instances.schema_version(),
                    "checks": [{"name": n, "grade": g, "detail": d} for n, g, d in checks],
                    "problems": [p.as_dict() for p in _doctor_problems()],
                    "client_checks": [{"name": n, "grade": g, "detail": d} for n, g, d in client],
                },
                indent=2,
            )
        )
        return 1 if failed else 0

    width = max(len(name) for name, _, _ in checks)
    for name, grade, detail in checks:
        print(f"  [{grade}]  {name:<{width}}  {detail}")

    if failed:
        print(f"\n{len(failed)} check(s) failed: {', '.join(failed)}")
        return 1
    suffix = f" ({len(warned)} warning(s): {', '.join(warned)})" if warned else ""
    print(f"\nAll {len(checks)} checks passed.{suffix}")
    return 0


# The issue form `loom report --open` fills (.github/ISSUE_TEMPLATE/).
BUG_FORM = "30_bug-report.yaml"


def _build_report_body(*, header_only: bool = False) -> str:
    """The bug form's Environment field, plain text: versions, platform and the
    `loom doctor` checks (`header_only`: the versions, short enough for a URL).

    No secrets — doctor reports presence booleans + the CH host only.
    """
    import platform as _platform

    loom_version = _version()
    py_version = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    platform_str = _platform.platform()

    header = f"Loom version: {loom_version}\nPython: {py_version}\nPlatform: {platform_str}\n"
    if header_only:
        return header

    checks = _run_doctor_checks()
    width = max(len(name) for name, _, _ in checks)
    doctor_block = "\n".join(
        f"  [{grade}]  {name:<{width}}  {detail}" for name, grade, detail in checks
    )
    return f"{header}\nloom doctor:\n{doctor_block}\n"


def _cmd_report(args: argparse.Namespace) -> int:
    """Print the bug form's Environment field with the doctor diagnostic.

    `--open` also opens the bug form with the versions pre-filled; the full
    diagnostic stays on stdout, since browsers truncate long URLs.
    """
    import urllib.parse
    import webbrowser

    body = _build_report_body()
    print(body)

    if args.open:
        header = _build_report_body(header_only=True)
        url = "https://github.com/ClickHouse/loom/issues/new?" + urllib.parse.urlencode(
            {"template": BUG_FORM, "environment": header}
        )
        opened = webbrowser.open(url)
        if opened:
            print(
                "\nOpened the bug form in your browser. "
                "Replace its Environment field with the output above.",
            )
        else:
            print(
                "\nCould not open a browser. Visit:\n  "
                f"https://github.com/ClickHouse/loom/issues/new?template={BUG_FORM}\n"
                "and put the output above in its Environment field.",
            )
    return 0


_DOCTOR_HELP = (
    "Diagnose pre-boot misconfig (Python version, settings, JWT, CH reachability) "
    "and print the problem list /v1/health carries, each with its fix. With --client, "
    "also examine this machine as a coding-agent client."
)
# One sentence: the CLI reference prints a help's first sentence only.
_REPORT_HELP = (
    "Print the bug form's Environment field: versions and the `loom doctor` checks "
    "(a report on a memory or a document is filed and read with `loom reports`)."
)


def _add_doctor_flags(p_doc: argparse.ArgumentParser) -> None:
    """`loom doctor`'s flags (kept out of `main`, which is at its length
    baseline)."""
    p_doc.add_argument(
        "--json",
        action="store_true",
        help=(
            "Emit the checks and the problem list as JSON; with --security, the round "
            "(or the removal) as one object."
        ),
    )
    p_doc.add_argument(
        "--client",
        action="store_true",
        help=(
            "Also examine this machine as a coding-agent client: the "
            "server the hooks would call, the token they would present, whether it is "
            "accepted and can write the intended namespace, the Claude Code / Codex "
            "wiring, the code hook of each client and what it answers in the current "
            "checkout, and capture jobs that never reached the server."
        ),
    )
    p_doc.add_argument("--server-url", default=None, help="Override the client's server URL.")
    p_doc.add_argument(
        "--pg-allow-role",
        action="append",
        default=[],
        help="On a cell: a Postgres role that may make an org held (the servers' role).",
    )
    p_doc.add_argument(
        "--stray-orgs",
        action="store_true",
        help="On a cell: also read the orgs its stores hold without a tenancy row.",
    )
    p_doc.add_argument(
        "--stray-orgs-budget",
        type=float,
        default=60.0,
        help="Seconds --stray-orgs may read for, smallest tables first (default 60).",
    )
    p_doc.add_argument(
        "--capacity",
        action="store_true",
        help="Read bounded capacity observations from the configured deployment.",
    )
    p_doc.add_argument(
        "--rollback-to",
        type=int,
        default=None,
        metavar="SCHEMA_VERSION",
        help="Check a rollback to the build at this schema version (the number of its last "
        "migration, the highest-numbered file in its schemas/migrations/): refused while "
        "labelled state or bot writers exist.",
    )
    p_doc.add_argument(
        "--quiet-s",
        type=_bounded_int(60, 86_400),
        default=None,
        help="Only with --rollback-to: seconds no bot may have written for (60-86400, "
        "default 600); at least the longest write a bot runs.",
    )
    p_doc.add_argument(
        "--writers-window-s",
        type=_bounded_int(600, 2_592_000),
        default=None,
        help="Only with --rollback-to: seconds of bot writers to list (600-2592000, default "
        "86400).",
    )
    p_doc.add_argument(
        "--check",
        action="store_true",
        help="With --capacity: fail when a vector scope of --capacity-org (of every org "
        "without it) is past its method's threshold in its knowledge.vector_search_report "
        "row, read from the stores, or the vector method watch has not completed a pass in "
        "15 minutes; warn when one is past its report share.",
    )
    p_doc.add_argument("--capacity-org", default=None, help="The single org to observe.")
    p_doc.add_argument(
        "--capacity-namespace",
        default=None,
        help="The single namespace to observe with --capacity-org.",
    )
    p_doc.add_argument("--token", default=None, help="Override the client's token.")
    p_doc.add_argument(
        "--security",
        action="store_true",
        help="Run one security canary round on the server, or attach to the one running, "
        "and print each check; exit 1 on any failure.",
    )
    p_doc.add_argument(
        "--last",
        action="store_true",
        help="With --security: print the newest finished round without starting one.",
    )
    p_doc.add_argument(
        "--remove",
        action="store_true",
        help="With --security: disable the canary principal and erase and delete its two "
        "namespaces, after a confirmation.",
    )
    p_doc.add_argument(
        "--yes",
        action="store_true",
        help="With --remove: skip the confirmation; needed off a terminal.",
    )
