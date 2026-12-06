"""The map file of a consolidation import (`loom instance import --map`, `instance.import`):
parsed and checked with no target state, and the orgs it names. Pure."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Literal

from server.core.errors import ValidationError

NsAction = Literal["create", "merge", "skip"]
SubjectAction = Literal["claim", "map", "keep", "drop"]


class MapError(ValidationError):
    """The map file is malformed: the message names the entry, and the caller's own
    map is all it quotes."""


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


def _flag(where: str, v: Any) -> bool:
    if not isinstance(v, bool):
        raise MapError(f"{where}: expected true or false")
    return v


def _name(where: str, v: Any) -> str:
    if not isinstance(v, str) or not v:
        raise MapError(f"{where}: expected a name")
    return v


def _ns_rule(key: str, raw: Any) -> NsRule:
    if raw in ("create", "skip"):
        return NsRule(raw)
    if isinstance(raw, dict):
        if set(raw) - {"rename", "merge", "grants"} or ("rename" in raw) == ("merge" in raw):
            raise MapError(f"namespaces.{key}: give one of rename or merge (and grants)")
        if "rename" in raw:
            if "grants" in raw:
                raise MapError(f"namespaces.{key}: grants applies to merge only")
            return NsRule("create", _name(f"namespaces.{key}.rename", raw["rename"]))
        grants = _flag(f"namespaces.{key}.grants", raw.get("grants", False))
        return NsRule("merge", _name(f"namespaces.{key}.merge", raw["merge"]), grants)
    raise MapError(f"namespaces.{key}: expected create, skip, {{rename: …}} or {{merge: …}}")


def _subject_rule(key: str, raw: Any) -> SubjectRule:
    if raw in ("claim", "drop", "keep"):
        return SubjectRule(raw)
    if isinstance(raw, dict) and set(raw) == {"claim"}:
        return SubjectRule("claim", _name(f"subjects.{key}.claim", raw["claim"]))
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
        sso_same_issuer=_flag("sso_same_issuer", raw.get("sso_same_issuer", False)),
    )


def load_map(text: str) -> MapFile:
    """A map file's text, parsed and checked; a MapError names what is wrong and where,
    quoting no more than the entry's key."""
    import yaml

    try:
        raw = yaml.safe_load(text) if text else None
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        raise MapError(f"the map is not YAML{where}") from None
    return parse_map(raw)


def named_orgs(source_orgs: Iterable[str], rules: MapFile) -> list[str]:
    """The orgs an import of `source_orgs` under `rules` names: each source org and the
    target org it lands in, whose namespaces and subjects the map's entries name. A map
    entry that names no source org is refused, as the plan would refuse it."""
    sources = set(source_orgs)
    outside = [f"orgs.{k}" for k in rules.orgs if k not in sources] + [
        f"{section}.{k}"
        for section, keys in (("namespaces", rules.namespaces), ("subjects", rules.subjects))
        for k in keys
        if not any(k.startswith(f"{o}/") for o in sources)
    ]
    if outside:
        raise MapError(f"{', '.join(sorted(outside))}: names no org of this bundle")
    return sorted(sources | {rules.orgs.get(o, o) for o in sources})
