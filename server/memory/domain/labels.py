"""Who writes, for the labels a write carries (docs/architecture/labels.md).

A request is written by a bot or by a person (`writer_of`), and belongs to one run family:
the subject whose runs its reads may join (`principal_of`). A bot that holds a person's
delegation, or a trusted caller acting for a person, reads in the bot's family; a person's
own token and a public client read in the person's. A personal agent writes by the
person's rule but reads in a family of its own, its subject: the person's runs take none
of its reads. The rule reads the token's verified claims only (`Claims`): the app layer
copies them out of the request's authorization, with the person behind the credential, so
this module stays pure.

A run's reads are recorded under its run key (`run_key`), and a bot's also under the key
of the token it read with (`token_run_key`): a write of the bot outside any run is
labelled from what that token read for the same delegator and audience.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from server.core.principals import SERVICE_ACCOUNT

WriterRule = Literal["bot", "person"]
WriterKind = Literal[
    "registered_bot",
    "agent",
    "service_account",
    "minted",
    "workload",
    "person",
    "personal_agent",
    "public_client",
]


@dataclass(frozen=True, slots=True)
class Claims:
    """What the writer rule reads of a request's token. `person` is the person behind the
    credential (a sign-in, a personal token, a root user token; '' for any other);
    `bot_flagged` whether the token carries a registered bot's flags; `public_client`
    whether a delegation's client is a public client."""

    subject: str
    token_id: str = ""
    act: str = ""
    impersonated_by: str = ""
    is_service_account: bool = False
    creator: str = ""
    reads_as_creator: bool = False
    bot_flagged: bool = False
    person: str = ""
    public_client: bool = False


@dataclass(frozen=True, slots=True)
class Principal:
    """The writer of a request: its token's subject, the bot a delegation reads for
    (`act`), the trusted caller acting for the subject (`impersonated_by`), the writer rule
    and kind, the run family, the token's id, and the subject a bot reads for ('' on its
    own token)."""

    subject: str
    act: str
    impersonated_by: str
    rule: WriterRule
    kind: WriterKind
    family: str
    token_id: str
    delegator: str

    @property
    def principal_set(self) -> str:
        """The three principals of the request, as a row stores them."""
        return f"{self.subject}|{self.act}|{self.impersonated_by}"

    @property
    def bot_name(self) -> str:
        """The registered name of the bot whose family this is; '' for none."""
        return bot_name_of(self.family)


def bot_name_of(family: str) -> str:
    """The registered name of the bot a run family is (`x` for `sa:x` and its agents
    `sa:x:<agent>`); '' for a family that is no bot."""
    if not family.startswith(SERVICE_ACCOUNT):
        return ""
    return family.removeprefix(SERVICE_ACCOUNT).partition(":")[0]


def writer_of(claims: Claims | None) -> tuple[WriterRule, WriterKind]:
    """The writer rule and kind of a request; first match wins. With auth off every
    request is the one person's."""
    if claims is None:
        return "person", "person"
    if claims.act:
        # A delegation token: the bot reads as the person, unless the client is a public
        # client, which acts for the person it signed in.
        return ("person", "public_client") if claims.public_client else ("bot", "registered_bot")
    if claims.impersonated_by:
        # A trusted caller acting for a person follows the bot rules.
        return "bot", "registered_bot"
    if claims.is_service_account and claims.creator and claims.reads_as_creator:
        return "person", "personal_agent"
    if claims.is_service_account:
        return "bot", "registered_bot" if claims.bot_flagged else "service_account"
    if claims.person:
        return "person", "person"
    return "bot", "minted"


def principal_of(claims: Claims | None) -> Principal | None:
    """The writer of a request; None with auth off, where no run has a family."""
    if claims is None:
        return None
    rule, kind = writer_of(claims)
    if claims.act and rule == "bot":
        family = claims.act
    elif claims.impersonated_by:
        family = claims.impersonated_by
    else:
        family = claims.subject
    acted_for = bool(claims.act or claims.impersonated_by)
    return Principal(
        subject=claims.subject,
        act=claims.act,
        impersonated_by=claims.impersonated_by,
        rule=rule,
        kind=kind,
        family=family,
        token_id=claims.token_id,
        delegator=claims.subject if acted_for else "",
    )


def run_key(run_id: str) -> str:
    """The run key a run's reads are recorded under."""
    return f"run:{run_id}"


def token_run_key(p: Principal, audience: str) -> str:
    """The run key a bot's reads are recorded under for its token, per delegator and
    audience ('' for none)."""
    return f"tok:{p.token_id}:{p.delegator}:{audience}"
