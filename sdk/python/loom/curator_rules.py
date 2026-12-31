"""A bounded selection of reversible team maintenance actions for curator run."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

Row = dict[str, Any]
ACTIONS = frozenset({"episodic", "preference", "direct", "pin", "rotate", "reject_preferences"})
LIMITS = {
    "pin_sessions": (2, 1000),
    "pin_days": (1, 30),
    "pin_cap": (1, 5),
    "convert_days": (30, 365),
    "expiry_days": (14, 365),
    "gap_count": (2, 1000),
    "max_changes": (1, 100),
}


def rule_prefix(value: Any) -> str:
    if (
        not isinstance(value, str)
        or not 2 <= len(value) <= 256
        or value.strip() != value
        or "*" in value
        or not value.endswith("/")
    ):
        raise ValueError("Give a scoped key_prefix ending in / with at most 256 characters")
    return value


def _unique(fields: list[tuple[str, Any]]) -> Row:
    result: Row = {}
    for name, value in fields:
        if name in result:
            raise ValueError(f"Duplicate rule field {name!r}")
        result[name] = value
    return result


@dataclass(frozen=True)
class Rules:
    org: str
    namespace: str
    key_prefix: str
    actions: frozenset[str]
    pin_sessions: int = 3
    pin_days: int = 7
    pin_cap: int = 5
    convert_days: int = 30
    expiry_days: int = 14
    gap_count: int = 2
    max_changes: int = 10
    conversions: dict[str, Row] = field(default_factory=dict)

    @classmethod
    def read(cls, text: str) -> Rules:
        data = json.loads(text, object_pairs_hook=_unique)
        if not isinstance(data, dict) or data.keys() - cls.__dataclass_fields__.keys():
            raise ValueError("Expected one Curator rules object. Remove unknown fields.")
        for key in ("org", "namespace"):
            word = data.get(key)
            if not isinstance(word, str) or not word.strip() or word != word.strip() or "*" in word:
                raise ValueError(f"Give a specific {key} for this team")
        rule_prefix(data.get("key_prefix"))
        actions = data.get("actions")
        if not isinstance(actions, list) or any(
            not isinstance(a, str) or a not in ACTIONS for a in actions
        ):
            raise ValueError("Choose actions from " + ", ".join(sorted(ACTIONS)))
        data["actions"] = frozenset(actions)
        if "rotate" in actions and "pin" not in actions:
            raise ValueError("Rotation requires pin")
        for name, (low, high) in LIMITS.items():
            if name in data and (type(data[name]) is not int or not low <= data[name] <= high):
                raise ValueError(f"{name} must be a whole number from {low} to {high}")
        conversions = data.get("conversions", {})
        if not isinstance(conversions, dict):
            raise ValueError("Key each conversion by its memory key")
        for key, change in conversions.items():
            if (
                not key.startswith(data["key_prefix"])
                or not isinstance(change, dict)
                or set(change) != {"content_sha256", "destination"}
                or not isinstance(change["content_sha256"], str)
                or not re.fullmatch("[0-9a-f]{64}", change["content_sha256"])
            ):
                raise ValueError(
                    "Each conversion needs an in-scope key, content_sha256 and destination"
                )
        return cls(**data)

    def select(self, item: Row) -> str:
        """Give a reason to hold, or prepare an action from this run's live preview."""
        if not item["memory_key"].startswith(self.key_prefix):
            return "Outside the rule’s key prefix"
        action = item["action"]
        if action == "expire":
            name = "direct" if item["reason"] == "bypassed proposal" else item["reason"]
        elif action == "pin":
            mapping = self.conversions.get(item["memory_key"])
            if mapping and mapping["content_sha256"] == item["content_sha256"]:
                return "Keep this version at its approved destination"
            old = item.get("replace")
            if old and not old["memory_key"].startswith(self.key_prefix):
                return "Rotation would remove a pin outside the rule"
            name = "rotate" if old else "pin"
        elif action == "convert":
            mapping = self.conversions.get(item["memory_key"])
            if not mapping or mapping["content_sha256"] != item["content_sha256"]:
                return "Review a destination for this exact text"
            item["destination"] = mapping["destination"]
            return ""
        elif action == "reject" and item.get("preference"):
            name = "reject_preferences"
        else:
            return "Keep for review"
        return "" if name in self.actions else f"Enable {name} to include this action"

    def choices(self, report: Row) -> list[Row]:
        selected: list[Row] = []
        for item in report["items"]:
            why = self.select(item)
            if not why and len(selected) >= self.max_changes:
                why = "Reached the change limit"
            item["selected"] = not why
            item["rule_reason"] = why or "Selected by team maintenance rules"
            if not why:
                selected.append(item)
        report["selected"] = len(selected)
        report["held"] = len(report["items"]) - len(selected)
        return selected
