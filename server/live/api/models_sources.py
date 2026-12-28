"""A namespace's live sources: another ClickHouse or Postgres database, or a
Prometheus-compatible query API, an agent reads at request time, each registered by a
namespace admin with a sealed credential on a vetted host, or a mapped source whose
operations the source worker runs from a live profile; and the named operations of its
spec, which an admin approves by digest."""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Annotated, Any, Final, Literal
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
    PrivateAttr,
    field_validator,
    model_validator,
)

from server.core.content_tag import CONTENT
from server.core.environment_tier import REASON_CHARS, TierCheckView
from server.core.input_bounds import ClosedModel
from server.core.read_envelope import AudienceEcho, AudienceInput

# A wire model alone, so the live plane still loads no knowledge app module at import time.
from server.knowledge.api.models_catalog import KnowledgeSourceRate
from server.live.api.models_catalogues import LiveCatalogueChange, LiveCatalogueState
from server.live.domain import promql
from server.live.domain.model import (
    COLUMN_PATTERN,
    DIGEST_PATTERN,
    NAME_PATTERN,
    OBJECT_PATTERN,
    OBJECTS_MAX,
    OPERATION_PATTERN,
    VALUE_COLUMN_PATTERN,
    CheckState,
    CredentialMode,
    OpKind,
    ProbeState,
    ServingState,
)
from server.live.domain.spec import LiveColumnIn, LiveParamIn
from server.operations.arguments import PerItemInput
from server.operations.base import CREDENTIAL
from server.operations.read_projection import ProjectedRow
from server.operations.reply_shape import ReplyResume
from server.settings.catalog import ascii_host

# A name another part of the live plane keeps for itself.
RESERVED_NAMES: Final = frozenset({"composite"})
# The most JSON one spec holds.
# not a setting: the stored rows and the diff an approval reads are sized for it
SPEC_MAX_BYTES: Final = 256 * 1024
# Where a person approves a spec, and the command that does it, as the MCP refusal of an
# approval names them; the HTTP refusal names the command too.
APPROVE_PLACE: Final = (
    "the dashboard's Live tab under Library → Sources, where a namespace admin approves a "
    "live source's spec by its digest"
)
APPROVE_COMMAND: Final = (
    "`loom live source approve --namespace <namespace> --name <name> --digest <digest>`"
)


def _spelled_host(host: str) -> str:
    """`host` as `ascii_host` spells it, the form `live_private_hosts` lists: a change of
    case or a trailing dot is no other target."""
    try:
        spelled = ascii_host(host)
    except ValueError:  # IDNA cannot encode it
        spelled = ""
    if not spelled:
        raise ValueError(f"{host[:64]!r} is not a host name or IP literal")
    return spelled


_Object = Annotated[str, Field(pattern=OBJECT_PATTERN)]
_Digest = Annotated[str, Field(pattern=DIGEST_PATTERN)]
_Host = Annotated[str, Field(min_length=1, max_length=253), AfterValidator(_spelled_host)]


class LiveLimits(ClosedModel):
    """A live source's limits; an approved operation may only narrow them."""

    estimate_max_rows: int = Field(
        default=1_000_000_000, ge=1, description="Most rows an operation may read; default 1e9."
    )
    max_execution_s: float = Field(
        default=60.0, gt=0, description="Longest one statement may run, in seconds; default 60."
    )
    max_range_s: float = Field(
        default=604_800.0,
        gt=0,
        description="Widest time range one call may ask, in seconds; default 7 days.",
    )
    min_step_s: float = Field(
        default=15.0, gt=0, description="Finest step a series may ask, in seconds; default 15."
    )
    max_points_per_series: int = Field(
        default=11_000, ge=1, description="Most points one series may hold; default 11000."
    )
    max_series: int = Field(
        default=500, ge=1, description="Most series one call may answer; default 500."
    )
    max_in_flight: int = Field(
        default=4,
        ge=1,
        description="Legs of the source one server process runs at once, never divided among "
        "processes, and objects one checklist run reads at once; default 4.",
    )
    permission_lag_s: float = Field(
        default=60.0,
        ge=0,
        description="How long a cached answer may outlive a change of who may read it, in "
        "seconds (0 caches nothing, and each identical read calls the source itself); "
        "default 60.",
    )


# The request headers a tenant header may not name: Loom sets each of them itself.
_RESERVED_HEADERS: Final = frozenset(
    {
        "host",
        "authorization",
        "accept",
        "content-type",
        "content-length",
        "transfer-encoding",
        "connection",
        "cookie",
        "traceparent",
        "tracestate",
        "proxy-authorization",
    }
)


# A Prometheus label name; the Live tab's form checks the same pattern.
LABEL_PATTERN: Final = r"^[a-zA-Z_][a-zA-Z0-9_]{0,127}$"


class Matcher(ClosedModel):
    """One label matcher a PromQL live source adds to every selector of every query."""

    label: str = Field(
        pattern=LABEL_PATTERN,
        description="The label name; not __name__.",
    )
    op: Literal["=", "!=", "=~", "!~"] = Field(
        default="=",
        description="How the label is matched: =, !=, =~ or !~ (an RE2 regular expression "
        "matched whole); default =.",
    )
    value: str = Field(max_length=1024, description="The value or regular expression.")

    @model_validator(mode="after")
    def _valid(self) -> Matcher:
        if self.label == "__name__":
            raise ValueError("a matcher cannot name __name__")
        if self.op in ("=~", "!~") and (refused := promql.regex_error(self.value)):
            raise ValueError(f"the value of {self.label}: {refused}")
        return self

    def render(self) -> str:
        """`label op "value"`, the value escaped, as `inject` adds it."""
        return promql.render_matcher(self)


class PromqlOptions(ClosedModel):
    """A PromQL live source's options for its query API.

    Where the API is served, how Loom signs in, the tenant header it sends, and the label
    matchers it adds to every selector."""

    path_prefix: str = Field(
        default="",
        max_length=256,
        pattern=r"^(/[A-Za-z0-9._~-]+)*$",
        description="The path before /api/v1, such as /prometheus; default none.",
    )
    auth: Literal["bearer", "basic", "none"] = Field(
        default="bearer",
        description="bearer: the credential is a token; basic: login and the credential as "
        "password; none: no credential. Default bearer.",
    )
    tenant_header: str = Field(
        default="",
        max_length=64,
        pattern=r"^([A-Za-z][A-Za-z0-9-]{0,63})?$",
        description="A header naming the tenant every request reads, such as "
        "X-Scope-OrgID; default none.",
    )
    tenant_value: str = Field(
        default="",
        max_length=256,
        pattern=r"^([\x21-\x7e]([\x20-\x7e]*[\x21-\x7e])?)?$",
        description="The tenant header's value, printable ASCII; with tenant_header.",
    )
    enforced_matchers: list[Matcher] = Field(
        default_factory=list,
        max_length=16,
        description="Label matchers added to every selector of every query; a returned "
        "series a matcher contradicts is withheld.",
    )

    @model_validator(mode="after")
    def _tenant(self) -> PromqlOptions:
        if self.tenant_header.lower() in _RESERVED_HEADERS:
            raise ValueError(f"tenant_header: Loom sets {self.tenant_header} itself")
        if self.tenant_header and not self.tenant_value:
            raise ValueError("tenant_value: required with tenant_header")
        return self


class LiveSourceAddInput(PerItemInput, AudienceInput):
    """Register a ClickHouse or Postgres database, a Prometheus-compatible API, or a
    mapped source whose operations the source worker runs, for live reads, or re-add one
    to change it. Loom runs the engine's checklist (the host, TLS, the credential, and the
    user's or role's read-only checks or PromQL's matchers and caps; for a mapped source,
    the source worker and its approved profiles) before it stores anything, and seals a
    credential. On a re-add, every field left out keeps its stored value."""

    org: str
    namespace: str
    name: str = Field(pattern=NAME_PATTERN, description="The source's name in the namespace.")
    engine: Literal["clickhouse", "postgres", "promql", "mapped"] = Field(
        default="clickhouse",
        description="The engine: clickhouse or postgres for a database, promql for a "
        "Prometheus-compatible query API, or mapped for operations the source worker runs; "
        "default clickhouse.",
    )
    credential_mode: CredentialMode = Field(
        default="service",
        description="Whose credential the source reads with, default service; a mapped "
        "source's operations each run under the mode they name (service when none), and "
        "`connected` or `obo` here makes the add check the account profile.",
    )
    host: _Host | None = Field(default=None, description="The database's host name or IP literal.")
    # None after a re-add's merge takes the engine's default port.
    port: int | None = Field(
        default=None,
        ge=1,
        le=65535,
        description="The port: ClickHouse's HTTP interface, default 8443, Postgres's, "
        "default 5432, or a PromQL API's, default 443.",
    )
    secure: bool = Field(default=True, description="Whether the connection uses TLS; default true.")
    database: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        description="The database: ClickHouse's default one, default `default`; required "
        "for Postgres.",
    )
    login: str | None = Field(
        default=None, min_length=1, max_length=128, description="The database user Loom logs in as."
    )
    # Sealed at rest and never returned; required on a first add, kept when a re-add leaves
    # it out. The marker keeps the operation off MCP.
    credential: str | None = Field(
        default=None, min_length=1, max_length=4096, repr=False, json_schema_extra=CREDENTIAL
    )
    objects: list[_Object] = Field(
        default_factory=list,
        max_length=OBJECTS_MAX,
        description="The `<db>.<table>` (ClickHouse) or `<schema>.<table>` (Postgres) tables "
        "and views the source may read.",
    )
    replica_hosts: list[_Host] = Field(
        default_factory=list,
        max_length=16,
        description="Other hosts of the same database a cancel may reach, vetted like `host`.",
    )
    cluster_reads: bool = Field(
        default=False,
        description="Whether an operation may read across the cluster; default false.",
    )
    limits: LiveLimits = Field(default_factory=LiveLimits)
    attested_objects: list[_Object] | None = Field(
        default=None,
        max_length=OBJECTS_MAX,
        description="Tables an admin attests no row policy restricts, so their counts and "
        "sampled values may be shown to every reader.",
    )
    value_columns: list[Annotated[str, Field(pattern=VALUE_COLUMN_PATTERN)]] | None = Field(
        default=None,
        max_length=64,
        description="`<db>.<table>.<column>` columns whose values the table's card lists; "
        "the table must be one of `objects`.",
    )
    required_filters: dict[str, Annotated[str, Field(pattern=COLUMN_PATTERN)]] | None = Field(
        default=None,
        max_length=OBJECTS_MAX,
        fail_fast=True,
        description="`{table: column}` every statement over the table must filter on; the "
        "table must be one of `objects`.",
    )
    ad_hoc_sql: bool | None = Field(
        default=None,
        description="Let readers run read-only SQL, or PromQL on a promql source, on the "
        "source; left out keeps the stored value, null turns it off.",
    )
    promql: PromqlOptions | None = Field(
        default=None,
        description="A promql source's options; required on its first add, kept when a "
        "re-add leaves it out.",
    )
    worker_id: UUID | None = Field(
        default=None, description="A mapped source's source worker, by worker id."
    )
    profile_digest: _Digest | None = Field(
        default=None,
        description="The live profile a mapped source's operations run from, by its digest.",
    )
    account_profile_digest: _Digest | None = Field(
        default=None,
        description="The approved profile whose person accounts a mapped source's "
        "`connected` and `obo` operations read with, by its digest.",
    )
    placement_values: list[Annotated[str, Field(min_length=1, max_length=256)]] | None = Field(
        default=None,
        max_length=256,
        description="The values of a mapped operation's placement column whose rows the "
        "source returns; with none declared, an operation with a placement column returns "
        "no rows.",
    )
    tier: Literal["", "production", "staging", "development"] | None = Field(
        default=None,
        description="The source's environment tier: production, staging or development, or "
        "'' to take the deployment's. Left out, a first add takes the deployment's and a "
        "re-add keeps the stored one. A tier other than the deployment's is refused (422 "
        "tier_mismatch) without tier_override_reason.",
    )
    tier_override_reason: str | None = Field(
        default=None,
        min_length=1,
        max_length=REASON_CHARS,
        description="Why a source of another tier than this deployment's belongs here, "
        f"1-{REASON_CHARS} characters, recorded with who gave it and when and shown to "
        "namespace admins; used only when the tiers differ.",
    )
    # Not on the wire: the ad hoc switch the add stored (0, 30 or 40), for its audit row.
    _ad_hoc_stored: int | None = PrivateAttr(default=None)
    # Not on the wire: the tier the add stored, its check and the override it granted
    # (`registration_tiers.audit`), for its audit row.
    _tier_audit: dict[str, Any] = PrivateAttr(default_factory=dict)

    @field_validator("required_filters")
    @classmethod
    def _filter_tables(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        # A key pattern of its own: a typed key would give the wire schema
        # `patternProperties`, which a generated SDK cannot type.
        for table in value or {}:
            if not re.fullmatch(OBJECT_PATTERN, table):
                raise ValueError(f"required_filters: {table[:64]!r} is not a <db>.<table> name")
        return value


class LiveSourceRotateInput(PerItemInput, AudienceInput):
    """Replace a live source's credential. Loom runs the checklist (the host, TLS, the login
    and the user's read-only checks) with the new credential before it stores anything; a
    failed check keeps the old one."""

    org: str
    namespace: str
    name: str = Field(pattern=NAME_PATTERN, description="The source's name in the namespace.")
    credential: str = Field(min_length=1, max_length=4096, repr=False, json_schema_extra=CREDENTIAL)
    login: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        description="Another database user to log in as; default the stored one.",
    )
    # Not on the wire: the ad hoc switch the rotate stored (0, 30 or 40), for its audit row.
    _ad_hoc_stored: int | None = PrivateAttr(default=None)


class LiveSourceRemoveInput(BaseModel):
    """Remove a live source, its stored credential and its schema cards: every document
    under `live-card:<name>:`, whoever wrote it and whether or not a source holds the name,
    except one a legal hold keeps. Without `apply`, say what would be removed."""

    org: str
    namespace: str
    name: str = Field(pattern=NAME_PATTERN, description="The source's name in the namespace.")
    apply: bool = Field(
        default=False,
        description=(
            "Remove it and delete every document under `live-card:<name>:` but one a legal "
            "hold keeps; default false, which only says what would be removed."
        ),
    )


class LiveSourceCheckInput(PerItemInput, AudienceInput):
    """Run a live source's checklist again with its stored credential, and store what it
    found: a passing run keeps the source serving for live_registration_check_max_age_s,
    a failing one refuses it until a run passes."""

    org: str
    namespace: str
    name: str = Field(pattern=NAME_PATTERN, description="The source's name in the namespace.")


class LiveCheckItem(BaseModel):
    """One check a registration ran."""

    # The item's number in its engine's checklist.
    item: int
    code: str
    ok: bool
    # The item's title when it passed, its refusal when it failed.
    sentence: Annotated[str, CONTENT]
    # The statement or setting the owner runs to fix it; "" when none.
    statement: str = ""
    # The approved operation a golden check failed on.
    operation: str = ""
    # What failed, when the item names it.
    subject: str = ""


class LiveOperationCard(BaseModel):
    """One approved operation of a live source, as `live.query` calls it."""

    id: str
    # `<namespace>/<source>/<operation>`: what a call names.
    address: str
    kind: OpKind
    title: str
    description: Annotated[str, CONTENT]
    tags: list[str] = Field(default_factory=list)
    params: list[LiveParamIn] = Field(default_factory=list)
    columns: list[LiveColumnIn] = Field(default_factory=list)
    # What the operation's last golden-parameter probe found.
    probe_state: ProbeState = "unknown"
    # When the last probe ran; null before the first.
    probed_at: datetime | None = None
    # Why the last probe failed; "" when it passed or none ran.
    probe_reason: str = ""
    # Whose credential a call is sent with: the operation's own mode, else the source's.
    credential_mode: CredentialMode = "service"
    # A POST the admin attested only reads.
    attested: bool = False


class LiveOpChange(BaseModel):
    """One operation that approving the spec adds, changes or removes."""

    id: str
    change: Literal["added", "changed", "removed"]
    # The keys that differ: the audience first, then the statement or view, the
    # parameters, the columns and the rest.
    fields: list[str] = Field(default_factory=list)
    # Those keys' approved values; the whole operation when removed, null when added.
    before: dict[str, Any] | None = None
    # Those keys' new values; the whole operation when added, null when removed.
    after: dict[str, Any] | None = None
    # A changed operation whose new audience may admit someone the approved one did not.
    widens_audience: bool = False


class LiveHeaderChange(BaseModel):
    """The card texts approving the spec changes."""

    # "description", "cards"
    fields: list[str] = Field(default_factory=list)
    before: dict[str, Any] = Field(default_factory=dict)
    after: dict[str, Any] = Field(default_factory=dict)


class LiveSpecDiff(BaseModel):
    """What approving a spec changes against the approved one."""

    added: list[str] = Field(default_factory=list)
    changed: list[str] = Field(default_factory=list)
    removed: list[str] = Field(default_factory=list)
    # The same, field by field.
    changes: list[LiveOpChange] = Field(default_factory=list)
    header: LiveHeaderChange | None = None
    # The entity catalogues approving adds, changes or removes.
    catalogue_changes: list[LiveCatalogueChange] = Field(default_factory=list)


class LivePendingSpec(BaseModel):
    """A live source's spec waiting for approval, as a namespace admin's list row shows it."""

    # What `live.source.approve` takes.
    digest: str
    diff: LiveSpecDiff
    # The source's hosts that approving the digest lets the org's live calls reach and the
    # outbound host allowlist does not list, sorted: read for each answer, never stored.
    hosts_added: list[str] = Field(default_factory=list)
    # Who set the spec, as its writer was recorded.
    set_by: str = ""
    # When the spec was set; null for an approved spec that a move to another target left
    # waiting again, since its approval rewrote its rows.
    set_at: datetime | None = None


class LiveSourceRow(ProjectedRow, AudienceEcho):
    name: str
    source_id: str
    engine: str
    credential_mode: str
    # Raised by every re-add, rotate and spec approval.
    generation: int
    check_state: CheckState
    # Whether the source's checks let it answer live calls now: its check state, or stale
    # once its last passing check is older than live_registration_check_max_age_s. A
    # source whose tier_check state is mismatch answers no call, whatever this says.
    serving: ServingState
    checked_at: datetime | None = None
    # When every check last passed; null when none has.
    check_ok_at: datetime | None = None
    # When the last passing check stops standing, so the source stops serving unless a
    # check passes before; null with no passing check.
    check_expires_at: datetime | None = None
    objects: list[str] = Field(default_factory=list)
    cluster_reads: bool = False
    # The approved spec's digest, and one waiting for approval; "" with none.
    active_spec: str = ""
    pending_spec: str = ""
    # The approved spec's operations: in a list, those the caller may call; in the
    # answer to an add, rotate, check or approval, every one.
    operations: list[LiveOperationCard] = Field(default_factory=list)
    # Whether a reader may send the source ad hoc SQL now: the deployment's switch and the
    # source's are both on.
    ad_hoc_sql: bool = False
    # The source's environment tier as stored (production, staging or development); left
    # out when it takes the deployment's.
    tier: str | None = Field(default=None, exclude_if=lambda value: value is None)
    # The source's tier against this deployment's: unchecked (the deployment sets no
    # tier), inherited, match, override (a namespace admin recorded an override for this
    # pair of tiers, its reason shown to namespace admins only) or mismatch (the source
    # serves no call: each reads unavailable with reason tier_mismatch). Left out of a list
    # row with no tier on a deployment with none.
    tier_check: TierCheckView | None = Field(default=None, exclude_if=lambda value: value is None)
    # The rest is shown to namespace admins only, and null for every other reader.
    checks: list[LiveCheckItem] | None = None
    host: str | None = None
    login: str | None = None
    port: int | None = None
    secure: bool | None = None
    database: str | None = None
    replica_hosts: list[str] | None = None
    limits: LiveLimits | None = None
    attested_objects: list[str] | None = None
    value_columns: list[str] | None = None
    required_filters: dict[str, str] | None = None
    # On an `obo` source of an engine that signs each call's grant (any but `mapped`), the
    # Ed25519 public key (PEM) its upstream pins to verify that grant; null on any other
    # source and for readers who are not namespace admins.
    hop_grant_public_key: str | None = None
    # On an `obo` source of an engine that signs each call's grant (any but `mapped`), the
    # issuer (`iss`) of that grant; null on any other source and for readers who are not
    # namespace admins.
    hop_grant_issuer: str | None = None
    # A promql source's options as stored.
    promql: PromqlOptions | None = None
    # The source worker that runs a mapped source's operations, by worker id.
    worker_id: str | None = None
    # The live profile a mapped source's operations run from, by its digest.
    profile_digest: str | None = None
    # The approved profile whose person accounts a mapped source's `connected` and `obo`
    # operations read with, by its digest.
    account_profile_digest: str | None = None
    # The values of a mapped operation's placement column whose rows the source returns.
    placement_values: list[str] | None = None
    # Whether the source's own ad hoc SQL switch is on at the role this deployment asks,
    # whatever live_sql_enabled says.
    ad_hoc_sql_stored: bool | None = None
    # Why the caller cannot turn the switch on: deployment (live_sql_enabled is off) or
    # role (it needs an org admin); null when the caller can.
    ad_hoc_sql_off: Literal["deployment", "role"] | None = None
    # The spec waiting for approval and what approving it changes, filled only in
    # `live.source.list` for a namespace admin; null elsewhere and with none.
    pending: LivePendingSpec | None = None
    # The source's live legs across the deployment, filled only in `live.source.list` for
    # a namespace admin: open when any live process's breaker is open, half_open when any
    # is probing; null elsewhere and when unread.
    breaker: Literal["closed", "open", "half_open"] | None = None
    # When the earliest open breaker opened, filled only in `live.source.list` for a
    # namespace admin; null elsewhere and unless one is open.
    opened_at: datetime | None = None
    # Legs over the last 24 hours by outcome, "<state>" or "<state>:<reason>", filled only
    # in `live.source.list` for a namespace admin; null elsewhere and when unread.
    outcomes_24h: dict[str, int] | None = None
    # Live legs the org may run at once across the deployment (live_legs_in_flight_per_org),
    # filled only in `live.source.list` for a namespace admin; null elsewhere.
    org_cap: int | None = None
    # The upstream budget the source's legs draw on, filled only in `live.source.list` for
    # a namespace admin; null elsewhere and when the budget store did not answer.
    rate: KnowledgeSourceRate | None = None
    # The entity catalogues the source's spec declares, with each one's state, filled only
    # in `live.source.list`: the approved spec's for a reader, the spec waiting for
    # approval, else the approved one, for a namespace admin, who also sees each one's
    # detail; empty elsewhere and when unread.
    catalogues: list[LiveCatalogueState] = Field(default_factory=list)


class LiveSourceListInput(ReplyResume, PerItemInput, AudienceInput):
    """List the namespace's live sources. Connection details and checks are shown to
    namespace admins only, as are each source's breaker, outcomes, rate and the spec
    waiting for approval."""

    fields: list[str] | None = Field(default=None, fail_fast=True)
    org: str
    namespace: str
    limit: int = Field(
        default=50, ge=1, le=1000, description="Sources to return, at most; default 50."
    )


class LiveSourceListOutput(AudienceEcho):
    sources: list[LiveSourceRow] = Field(default_factory=list)


class LiveSourceRemoveOutput(BaseModel):
    removed: bool
    dry_run: bool
    name: str
    # The approved spec's operations the source held.
    operations: int = 0
    # Schema cards an applied remove retired from search, or a dry run says it would
    # retire, for a name no source holds too.
    cards_retired: int = 0
    # Schema cards an applied remove kept in search, or a dry run says it would keep: under
    # a legal hold, or while the legal holds could not be read, as the summary names them.
    cards_kept: int = 0
    # What was, or would be, removed, then what becomes of the source's schema cards.
    summary: str


class LiveSourceSetSpecInput(BaseModel):
    """Set a live source's spec, its named operations, for approval. Loom checks each
    operation and its card text, stores the spec under its digest and answers what
    approving that digest would change; nothing serves until a namespace admin approves
    the digest."""

    org: str
    namespace: str
    name: str = Field(pattern=NAME_PATTERN, description="The source's name in the namespace.")
    spec: dict[str, Any] = Field(
        description="The spec: `operations`, each with its statement or view, typed "
        "parameters, declared columns and golden parameters, and the card texts "
        "`description` and `cards`, at most 256 KiB of JSON; for a mapped source, "
        "`live_ops`, the live profile's operations, at most 64 KiB of JSON as the source "
        "worker spells it (sorted keys, no spaces). Either may add `catalogues`, the entity "
        "catalogues it refreshes from its operations."
    )
    attest_read_posts: list[Annotated[str, Field(pattern=OPERATION_PATTERN)]] = Field(
        default_factory=list,
        max_length=64,
        description="A mapped source's operations sending a POST that the admin attests "
        "only read; an operation sending a POST is refused without it.",
    )

    @field_validator("spec")
    @classmethod
    def _bounded(cls, value: dict[str, Any]) -> dict[str, Any]:
        if len(json.dumps(value, separators=(",", ":")).encode()) > SPEC_MAX_BYTES:
            raise ValueError("spec: at most 256 KiB of JSON")
        return value


class LiveSourceSetSpecOutput(BaseModel):
    name: str
    # What `live.source.approve` takes.
    digest: str
    # unchanged: the digest is already the approved one.
    state: Literal["pending", "unchanged"]
    added: list[str] = Field(default_factory=list)
    changed: list[str] = Field(default_factory=list)
    removed: list[str] = Field(default_factory=list)
    # What approving the digest would change, field by field.
    changes: list[LiveOpChange] = Field(default_factory=list)
    header: LiveHeaderChange | None = None
    # The entity catalogues approving the digest would add, change or remove.
    catalogue_changes: list[LiveCatalogueChange] = Field(default_factory=list)
    # The source's hosts that approving the digest adds to those listed for the org's live
    # calls, sorted (none under `enforce` or while `outbound_hosts_implicit` is false, when
    # an approval lists none): read for each answer, never stored. A host approved while
    # the listing is off is listed for the org once the listing is on, shown by no answer.
    hosts_added: list[str] = Field(default_factory=list)


class LiveSourceApproveInput(PerItemInput, AudienceInput):
    """Approve a live source's pending spec by its digest. Loom runs each operation with
    its golden parameters on the source and checks it returns its declared columns; on a
    pass the spec serves and the source is ready once every other check passes."""

    org: str
    namespace: str
    name: str = Field(pattern=NAME_PATTERN, description="The source's name in the namespace.")
    digest: str = Field(
        pattern=r"^[0-9a-f]{64}$",
        description="The pending spec's digest, as live.source.set_spec answered it.",
    )
