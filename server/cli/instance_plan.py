"""The plan of a consolidation import: what each source org, namespace and subject becomes
on the target. Pure: it reads the bundle's identity rows and a snapshot of the target, and
writes nothing.

A plan is refused (`Plan.problems`) rather than guessed whenever a source name could land
on someone else's: a namespace the target already has, an account handle or email the
target already gives to an account, a grant subject the bundle cannot place. Each problem
names the map entry that settles it. The map file (YAML):

    orgs:                                  # source org: target org (default: same name)
      acme: acme
    sso_same_issuer: false                 # the source signed people in with this IdP too
    namespaces:                            # "<org>/<namespace>": rule (default: create)
      acme/notes: {rename: notes-legacy}
      acme/lessons: {merge: lessons}       # add {grants: true} to carry its grants too
      acme/scratch: skip
    subjects:                              # "<org>/<subject>": rule (default: see below)
      acme/alice: u-alice-1a2b3c4d          # the same person's account on the target
      acme/bob: {claim: bob-legacy}         # a claimable account under a new handle
      acme/sa:ci-1a2b3c: drop

An account with no rule lands as a claimable password account under its own handle: the
person's first single sign-on on the target asks for their old Loom password once and
links it (`docs/operations/sso.md#accounts`), and `loom sso adopt` links it too.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from server.core.naming import (
    SSO_NAMESPACE_PREFIX,
    is_reserved_name,
    is_sso_namespace_name,
    validate_namespace_name,
)

NsAction = Literal["create", "merge", "skip"]
SubjectAction = Literal["claim", "map", "keep", "drop"]
# Subjects that name a principal of the org, not a person's account: kept as they are.
KEPT_PREFIXES = ("user:", "agent:", "group:")
KEPT_SUBJECTS = frozenset({"everyone"})
# Service accounts and bots sign with credentials the source issued: their owners make
# new ones on the target, so their grants are not carried.
DROPPED_PREFIXES = ("sa:",)


class MapError(ValueError):
    """The map file is malformed: the message names the entry."""


@dataclass(frozen=True)
class NsRule:
    action: NsAction
    target: str = ""
    grants: bool = False


@dataclass(frozen=True)
class SubjectRule:
    action: SubjectAction
    target: str = ""


@dataclass
class MapFile:
    orgs: dict[str, str] = field(default_factory=dict)
    namespaces: dict[str, NsRule] = field(default_factory=dict)
    subjects: dict[str, SubjectRule] = field(default_factory=dict)
    sso_same_issuer: bool = False


def _ns_rule(key: str, raw: Any) -> NsRule:
    if raw in ("create", "skip"):
        return NsRule(raw)
    if isinstance(raw, dict):
        if set(raw) - {"rename", "merge", "grants"} or ("rename" in raw) == ("merge" in raw):
            raise MapError(f"namespaces.{key}: give one of rename or merge (and grants)")
        if "rename" in raw:
            if raw.get("grants"):
                raise MapError(f"namespaces.{key}: grants applies to merge only")
            return NsRule("create", str(raw["rename"]))
        return NsRule("merge", str(raw["merge"]), bool(raw.get("grants", False)))
    raise MapError(f"namespaces.{key}: expected create, skip, {{rename: …}} or {{merge: …}}")


def _subject_rule(key: str, raw: Any) -> SubjectRule:
    if raw in ("claim", "drop", "keep"):
        return SubjectRule(raw)
    if isinstance(raw, dict) and set(raw) == {"claim"}:
        return SubjectRule("claim", str(raw["claim"]))
    if isinstance(raw, str) and raw:
        return SubjectRule("map", raw)
    raise MapError(f"subjects.{key}: expected a target subject, claim, {{claim: …}}, keep or drop")


def _keyed(section: str, raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise MapError(f"{section}: expected a mapping")
    for k in raw:
        if not isinstance(k, str) or k.count("/") < 1 or not k.split("/", 1)[1]:
            raise MapError(f"{section}.{k}: keys are <source org>/<name>")
    return raw


def parse_map(raw: Any) -> MapFile:
    """The map file's YAML, parsed and checked (no target state needed)."""
    if raw is None:
        return MapFile()
    if not isinstance(raw, dict):
        raise MapError("the map file is a mapping with orgs, namespaces and subjects")
    unknown = set(raw) - {"orgs", "namespaces", "subjects", "sso_same_issuer"}
    if unknown:
        raise MapError(f"unknown map keys: {', '.join(sorted(unknown))}")
    orgs = raw.get("orgs") or {}
    if not isinstance(orgs, dict) or not all(
        isinstance(k, str) and isinstance(v, str) and v for k, v in orgs.items()
    ):
        raise MapError("orgs: expected <source org>: <target org> pairs")
    return MapFile(
        orgs=dict(orgs),
        namespaces={
            k: _ns_rule(k, v) for k, v in _keyed("namespaces", raw.get("namespaces")).items()
        },
        subjects={
            k: _subject_rule(k, v) for k, v in _keyed("subjects", raw.get("subjects")).items()
        },
        sso_same_issuer=bool(raw.get("sso_same_issuer", False)),
    )


@dataclass(frozen=True)
class TargetOrg:
    """What the plan reads of one target org."""

    namespaces: Mapping[str, Mapping[str, Any]]  # name → its row (kind, active, owner_email)
    subjects: frozenset[str]  # every account handle and grant subject the org holds
    groups: frozenset[str]
    # (namespace, "<deployment>/<org>/<namespace>") of each landing an earlier import
    # recorded: a run that stopped part way is resumed, never taken for a collision.
    landed: frozenset[tuple[str, str]] = frozenset()


@dataclass(frozen=True)
class NsDecision:
    source_org: str
    source: str
    target_org: str
    target: str
    action: NsAction
    account: str = ""  # "claim" or "sso" when the namespace is an account the import makes
    grants: bool = True


@dataclass(frozen=True)
class SubjectDecision:
    source_org: str
    subject: str
    action: SubjectAction
    target: str = ""
    note: str = ""


@dataclass
class Plan:
    orgs: dict[str, str]
    namespaces: list[NsDecision]
    subjects: list[SubjectDecision]
    problems: list[str]
    proposals: dict[str, dict[str, Any]]  # map entries that would settle the problems

    def subject_map(self) -> dict[tuple[str, str], str | None]:
        """(source org, subject) → target subject, None for a dropped one."""
        out: dict[tuple[str, str], str | None] = {}
        for s in self.subjects:
            out[(s.source_org, s.subject)] = None if s.action == "drop" else s.target
        return out

    def namespace_map(self) -> dict[tuple[str, str], NsDecision]:
        return {(n.source_org, n.source): n for n in self.namespaces}

    @property
    def digest(self) -> str:
        """Names the decisions: `--expect-plan` refuses to apply a plan that changed."""
        body = json.dumps(
            {
                "orgs": self.orgs,
                "namespaces": [asdict(n) for n in self.namespaces],
                "subjects": [asdict(s) for s in self.subjects],
            },
            sort_keys=True,
        )
        return hashlib.sha256(body.encode()).hexdigest()[:16]


def is_account(row: Mapping[str, Any]) -> bool:
    """A namespace row someone signs in as: its owner is itself, and it holds a password
    or single sign-on made it."""
    name = str(row["namespace"])
    return str(row.get("owner_email") or "") == name and (
        bool(row.get("password_hash")) or is_sso_namespace_name(name)
    )


def _name_problem(name: str) -> str | None:
    try:
        validate_namespace_name(name)
    except ValueError as e:
        return str(e)
    if is_reserved_name(name):
        return f"{name!r} is a reserved name"
    return None


@dataclass
class _Org:
    """The work of planning one source org."""

    source: str  # the source deployment's id
    org: str
    target_org: str
    rules: MapFile
    target: TargetOrg
    # Lower-cased contact email → "<org>/<account>" of every target account it reaches,
    # in any org: single sign-on refuses an email whose accounts are in two orgs.
    signs_in: Mapping[str, list[str]]
    rows: dict[str, Mapping[str, Any]]  # the source org's namespace rows by name
    selected: list[str]
    plan: Plan
    taken: dict[str, str] = field(default_factory=dict)  # target name → source it lands from

    def problem(self, text: str, key: str = "", section: str = "", fix: Any = None) -> None:
        self.plan.problems.append(f"{self.org}: {text}")
        if key and section:
            self.plan.proposals.setdefault(section, {})[key] = fix

    def subject(self, d: SubjectDecision) -> None:
        self.plan.subjects.append(d)

    def occupied(self, target: str, source: str) -> bool:
        """Whether the target holds `target` other than as this source's earlier landing."""
        return (
            target in self.target.namespaces
            and (target, f"{self.source}/{self.org}/{source}") not in self.target.landed
        )

    def claim_name(self, name: str, source: str) -> bool:
        """Reserve `name` on the target for `source`; False (and a problem) when it is taken."""
        if (other := self.taken.get(name)) is not None:
            self.problem(f"{source} and {other} both land on namespace {name!r}")
            return False
        self.taken[name] = source
        return True


def _plan_account(o: _Org, name: str, row: Mapping[str, Any]) -> None:
    """One source account: claimed under its handle (or the map's), the same person's
    target account, or left out with its namespace."""
    key = f"{o.org}/{name}"
    rule = o.rules.subjects.get(key)
    email = str(row.get("contact_email") or "").strip().lower()
    sso = not row.get("password_hash")
    if rule is not None and rule.action == "drop":
        o.subject(SubjectDecision(o.org, name, "drop", note="account and namespace left out"))
        o.plan.namespaces.append(NsDecision(o.org, name, o.target_org, "", "skip"))
        return
    if rule is not None and rule.action == "map":
        if rule.target not in o.target.subjects:
            o.problem(
                f"subjects.{key}: {rule.target!r} is no account or grant subject of "
                f"{o.target_org} on the target"
            )
            return
        o.subject(SubjectDecision(o.org, name, "map", rule.target))
        _plan_namespace(o, name)  # no longer an account: its namespace follows its rule
        return
    if rule is not None and rule.action == "keep":
        o.problem(f"subjects.{key}: an account is claimed, mapped or dropped, not kept")
        return
    handle = rule.target if rule is not None and rule.target else name
    if o.rules.namespaces.get(key) is not None:
        o.problem(f"namespaces.{key}: an account's namespace follows its subjects entry")
    landed = f"{o.source}/{o.org}/{name}"
    holders = [
        h
        for h in (o.signs_in.get(email, []) if email else [])
        if (h.partition("/")[2], landed) not in o.target.landed
        or h.partition("/")[0] != o.target_org
    ]
    if holders:
        org, _, account = holders[0].partition("/")
        fix = account if org == o.target_org else "drop"
        o.problem(
            f"account {name!r}: {email} already signs in to {holders[0]!r} on the target; map "
            "it there if it is the same person (same org only), or drop it",
            key,
            "subjects",
            fix,
        )
        return
    if sso and not o.rules.sso_same_issuer:
        o.problem(
            f"account {name!r} signs in with single sign-on and has no password to prove it "
            "on the target: map it to the person's target account, or set "
            "sso_same_issuer: true when the source used this identity provider",
            key,
            "subjects",
            "drop",
        )
        return
    if handle != name and (bad := _name_problem(handle)):
        o.problem(f"subjects.{key}: {bad}")
        return
    if handle != name and handle.startswith(SSO_NAMESPACE_PREFIX) != sso:
        o.problem(f"subjects.{key}: {handle!r} is not a handle for this kind of account")
        return
    if o.occupied(handle, name):
        o.problem(
            f"account {name!r}: the target already has namespace {handle!r}",
            key,
            "subjects",
            {"claim": f"{handle}-legacy"},
        )
        return
    if not o.claim_name(handle, key):
        return
    o.subject(SubjectDecision(o.org, name, "claim", handle, note=email))
    o.plan.namespaces.append(
        NsDecision(o.org, name, o.target_org, handle, "create", account="sso" if sso else "claim")
    )


def _plan_namespace(o: _Org, name: str) -> None:
    key = f"{o.org}/{name}"
    rule = o.rules.namespaces.get(key) or NsRule("create")
    if rule.action == "skip":
        o.plan.namespaces.append(NsDecision(o.org, name, o.target_org, "", "skip"))
        return
    target = rule.target or name
    if rule.action == "merge":
        row = o.target.namespaces.get(target)
        if row is None or not row.get("active", True) or row.get("kind", "memory") != "memory":
            o.problem(
                f"namespaces.{key}: the target has no memory namespace {target!r} to merge into"
            )
            return
        o.plan.namespaces.append(
            NsDecision(o.org, name, o.target_org, target, "merge", grants=rule.grants)
        )
        return
    if bad := _name_problem(target):
        o.problem(f"namespaces.{key}: {bad}")
        return
    if is_sso_namespace_name(target):
        o.problem(
            f"namespace {target!r} has the form of a single sign-on account's name",
            key,
            "namespaces",
            {"rename": f"{target.removeprefix(SSO_NAMESPACE_PREFIX)}-legacy"},
        )
        return
    if o.occupied(target, name):
        o.problem(
            f"the target already has namespace {target!r}",
            key,
            "namespaces",
            {"rename": f"{target}-legacy"},
        )
        return
    if o.claim_name(target, key):
        o.plan.namespaces.append(NsDecision(o.org, name, o.target_org, target, "create"))


def _plan_subject(o: _Org, subject: str) -> None:
    """A grant subject or owner that is no account of the bundle."""
    key = f"{o.org}/{subject}"
    rule = o.rules.subjects.get(key)
    if rule is not None:
        if rule.action == "map" and rule.target not in o.target.subjects:
            o.problem(
                f"subjects.{key}: {rule.target!r} is no subject of {o.target_org} on the target"
            )
            return
        if rule.action == "claim":
            o.problem(f"subjects.{key}: only an account of the bundle can be claimed")
            return
        o.subject(
            SubjectDecision(
                o.org, subject, rule.action, rule.target if rule.action == "map" else subject
            )
        )
        return
    if subject.startswith("group:") and subject.removeprefix("group:") in o.target.groups:
        o.problem(
            f"group {subject!r} exists on the target with its own members: map the grants to "
            "a target subject, or drop them",
            key,
            "subjects",
            "drop",
        )
        return
    if subject in KEPT_SUBJECTS or subject.startswith(KEPT_PREFIXES):
        o.subject(SubjectDecision(o.org, subject, "keep", subject))
        return
    if subject.startswith(DROPPED_PREFIXES):
        o.subject(
            SubjectDecision(
                o.org, subject, "drop", note="service account: its owner makes a new one"
            )
        )
        return
    if "@" in subject:
        # An email grant admits whoever proves the address at sign-in, on the target as on
        # the source; it is never tied to an account whose email the source did not verify.
        o.subject(SubjectDecision(o.org, subject, "keep", subject, note="email"))
        return
    o.problem(
        f"subject {subject!r} holds grants or owns a namespace but is no account of the "
        "bundle: map it to its owner's target subject, or drop it",
        key,
        "subjects",
        "drop",
    )


def plan(
    *,
    source: str,
    rules: MapFile,
    namespace_rows: Iterable[Mapping[str, Any]],
    selected: Mapping[str, list[str]],
    grant_subjects: Mapping[str, set[str]],
    revoked: set[str],
    targets: Mapping[str, TargetOrg],
    signs_in: Mapping[str, list[str]],
) -> Plan:
    """The decisions for every source org in `selected` (org → exported namespaces).
    `grant_subjects` is each source org's grant subjects and namespace owners; `targets`
    the target state of each target org; `signs_in` every target account by email; `revoked`
    the source subjects revoked outright."""
    p = Plan(orgs={}, namespaces=[], subjects=[], problems=[], proposals={})
    by_org: dict[str, dict[str, Mapping[str, Any]]] = {}
    for r in namespace_rows:
        by_org.setdefault(str(r["org"]), {})[str(r["namespace"])] = r
    for org in sorted(selected):
        target_org = rules.orgs.get(org, org)
        if bad := _name_problem(target_org):
            p.problems.append(f"orgs.{org}: {bad}")
            continue
        p.orgs[org] = target_org
        o = _Org(
            source,
            org,
            target_org,
            rules,
            targets[target_org],
            signs_in,
            by_org.get(org, {}),
            selected[org],
            p,
        )
        rows = o.rows
        accounts = {n for n in o.selected if is_account(rows[n])}
        for name in sorted(accounts):
            _plan_account(o, name, rows[name])
        for name in sorted(set(o.selected) - accounts):
            _plan_namespace(o, name)
        # An account is planned above, a problem there included.
        decided = accounts | {s.subject for s in p.subjects if s.source_org == org}
        for subject in sorted(grant_subjects.get(org, set()) - decided):
            _plan_subject(o, subject)
        for s in p.subjects:
            if s.source_org == org and s.subject in revoked and s.action == "map":
                o.problem(
                    f"subjects.{org}/{s.subject}: the source revoked {s.subject!r}; mapping it "
                    f"gives its content to {s.target!r}, whose access stays: claim or drop it"
                )
    return p


def proposal_yaml(p: Plan) -> str:
    """The map entries that settle a plan's problems, as YAML to edit and pass back."""
    import yaml

    return str(yaml.safe_dump(p.proposals, sort_keys=True, default_flow_style=False))
