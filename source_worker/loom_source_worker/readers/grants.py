"""The review that holds a table source's database user to reading: what `SHOW GRANTS`,
`SHOW GRANTS FINAL` and the session's enabled roles say the user holds.

The rules are the server's own read-only review (`server/tracker/app/onboarding.py`),
ported line for line, and `tests/unit/test_grant_review_parity.py` holds the two to one
read set and one enabled-roles statement:

- every access type a `GRANT ... ON` line names is one a reader holds (`SELECT`,
  `SHOW`, `dictGet`, a temporary table), and a type the review does not know is refused;
- no grant carries `WITH GRANT OPTION`, and no role `WITH ADMIN OPTION`;
- every granted role is a default role, so the enabled roles show the whole role chain;
- a `REVOKE` line only narrows a grant, and any other line is refused.

The review answers the first grant it refuses, by its access type and its object, and
never a user's name.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

# The access types a read-only user may hold; any other type is refused.
# Compared upper-case: `SHOW GRANTS` spells some in mixed case.
READ_ACCESS = frozenset(
    {
        "SELECT",
        "SHOW",
        "SHOW DATABASES",
        "SHOW TABLES",
        "SHOW COLUMNS",
        "SHOW DICTIONARIES",
        "DICTGET",
        "CREATE TEMPORARY TABLE",  # a temp table for a JOIN
    }
)
ENABLED_ROLES = "SELECT role_name, with_admin_option FROM system.enabled_roles"
# a quoted name (a column, role or user), which may hold `(`, `,` or ` ON `
_QUOTED = re.compile(r"`(?:[^`\\]|\\.)*`|\"(?:[^\"\\]|\\.)*\"")
_QUOTED_OR_SPACE = re.compile(_QUOTED.pattern + r"|\s+")
# an access type with an optional column list: `SELECT`, `SELECT(a, b)`
_ACCESS_TYPE = re.compile(r"([A-Za-z ]+?)\s*(?:\([^()]*\))?")
_ESCAPES = {"t": "\t", "n": "\n", "r": "\r", "0": "\0", "b": "\b", "f": "\f"}

# What a refusal names besides an access type.
GRANT_OPTION: Final = "WITH GRANT OPTION"
ADMIN_OPTION: Final = "WITH ADMIN OPTION"
# A granted role that is not a default role: what it grants cannot be read.
ROLE_NOT_DEFAULT: Final = "ROLE"
# A line the review cannot read.
UNREADABLE: Final = "GRANT"
_READS: Final = "a table source reads with SELECT only"


@dataclass(frozen=True)
class GrantRefusal:
    """The first grant that makes a user more than a reader. `privilege` is an access
    type (`INSERT`), GRANT_OPTION, ADMIN_OPTION, ROLE_NOT_DEFAULT or UNREADABLE;
    `target` is the grant's object (`db.events`, `*.*` for a global grant), or the
    role's name, '' for an unreadable line."""

    privilege: str
    target: str

    def text(self) -> str:
        """What the user holds, in one sentence that names the grant and no user."""
        if self.privilege == ROLE_NOT_DEFAULT:
            return (
                f"the user holds role {self.target}, which is not a default role, so what "
                "it grants cannot be checked"
            )
        if self.privilege == ADMIN_OPTION:
            return f"the user holds role {self.target} {ADMIN_OPTION}; {_READS}"
        if self.privilege == GRANT_OPTION:
            return f"the user holds a grant on {self.target} {GRANT_OPTION}; {_READS}"
        if self.privilege == UNREADABLE:
            return f"the user holds a grant this check cannot read; {_READS}"
        return f"the user holds {self.privilege} ON {self.target}; {_READS}"


def _split(text: str, masked: str) -> list[str]:
    """Split `text` on the commas outside parentheses, reading the positions
    from `masked` (the same text with every quoted name blanked out)."""
    out, depth, start = [], 0, 0
    for i, ch in enumerate(masked):
        depth += (ch == "(") - (ch == ")")
        if ch == "," and depth == 0:
            out.append(text[start:i].strip())
            start = i + 1
    out.append(text[start:].strip())
    return [t for t in out if t]


def _unquote(name: str) -> str:
    if len(name) > 1 and name[0] == name[-1] and name[0] in '`"':
        return re.sub(r"\\(.)", lambda m: _ESCAPES.get(m[1], m[1]), name[1:-1])
    return name


def review_grants(
    lines: Sequence[str], enabled: Sequence[Mapping[str, object]]
) -> GrantRefusal | None:
    """The first grant of `SHOW GRANTS` output `lines` and of the `system.enabled_roles`
    rows `enabled` that a reader does not hold; None when every one is a reader's.

    `GRANT <types> ON <object> TO <user>` lines name access types; `GRANT <role>[, ...]
    TO <user>` lines name roles; `REVOKE` lines only narrow a grant. Any other line is
    refused. The enabled roles show what the lines cannot: a granted role that is not
    enabled (not a default role, so its chain cannot be checked) and an admin option on
    any role in the chain, nested ones included."""
    roles: list[str] = []
    for raw in lines:
        # whitespace collapses outside quoted names only, which keep theirs
        line = _QUOTED_OR_SPACE.sub(lambda m: " " if m[0].isspace() else m[0], str(raw)).strip()
        masked = _QUOTED.sub(lambda m: "_" * len(m.group()), line)
        upper = masked.upper()
        if not line or upper.startswith("REVOKE "):
            continue
        unparsed = "`" in masked or '"' in masked or upper.count(" ON ") > 1
        if not upper.startswith("GRANT ") or unparsed:
            return GrantRefusal(UNREADABLE, "")
        on, to = upper.find(" ON "), upper.find(" TO ")
        end = on if on >= 0 else to
        names = _split(line[6:end], masked[6:end]) if end >= 0 else []
        if not names:
            return GrantRefusal(UNREADABLE, "")
        if on < 0:
            if " WITH ADMIN OPTION" in upper:
                return GrantRefusal(ADMIN_OPTION, _unquote(names[0]))
            roles.extend(_unquote(r) for r in names)
            continue
        target = line[on + 4 : to if to > on else len(line)].strip()
        if " WITH GRANT OPTION" in upper:
            return GrantRefusal(GRANT_OPTION, target)
        for t in names:
            name = _ACCESS_TYPE.fullmatch(_QUOTED.sub("_", t))
            access = name.group(1).strip().upper() if name is not None else t
            if access not in READ_ACCESS:
                return GrantRefusal(access, target)
    enabled_names = {str(r.get("role_name")) for r in enabled}
    for role in roles:
        if role not in enabled_names:
            return GrantRefusal(ROLE_NOT_DEFAULT, role)
    for r in enabled:
        if r.get("with_admin_option"):
            return GrantRefusal(ADMIN_OPTION, str(r.get("role_name")))
    return None


__all__ = [
    "ADMIN_OPTION",
    "ENABLED_ROLES",
    "GRANT_OPTION",
    "READ_ACCESS",
    "ROLE_NOT_DEFAULT",
    "UNREADABLE",
    "GrantRefusal",
    "review_grants",
]
