"""The person a request's token stands for, folded onto one spelling per person.

Knowledge gaps count askers and knowledge reports name reporters this way, so one
person's tokens count once and a user erasure finds their rows by their spellings.
"""

from __future__ import annotations

import logging

from server.core.errors import AuthInsufficientError, BackendUnavailableError

log = logging.getLogger(__name__)

# Service accounts a creator chain may climb before it is treated as unresolved.
_MAX_CREATOR_HOPS = 8  # not a setting: a bound on a registry walk, not a deployment's capacity


def token_person(org: str) -> tuple[str, str]:
    """(person, end user): the person the token stands for in `org`. The end user of an
    end-user token; else the token's `creator` claim, the person at the root of a delegated
    token or service account, so the tokens a person mints for themselves count once; else
    the token's subject as it is in `org` (`subject_in`: an operator in another org is
    `platform:<subject>` there). ('', '') without a token."""
    from server.auth.context import current_auth
    from server.core.principals import USER, principal_id, subject_in

    auth = current_auth()
    if auth is None:
        return "", ""
    end_user = principal_id(auth.subject, USER)
    if end_user:
        return end_user, end_user
    return auth.creator or subject_in(auth, org), ""


class PersonUnresolved(Exception):
    """The directory could not be read, or ties the subject to two accounts."""

    def __init__(self, message: str, *, tied: bool = False) -> None:
        super().__init__(message)
        self.tied = tied

    def refusal(self, needs: str) -> AuthInsufficientError | BackendUnavailableError:
        """The refusal of a write that `needs` one person (a knowledge report, a
        correction, an answer's label): 403 with no reason when the directory ties the
        token to two accounts, which names none of an access check's causes, and a
        retryable 503 when it could not be read."""
        if self.tied:
            return AuthInsufficientError(
                f"the directory ties the token to two accounts; {needs} needs one person"
            )
        return BackendUnavailableError("the directory could not be read; retry")


async def one_person(org: str, subject: str) -> str:
    """`subject` folded onto one spelling per person: a service account's creator, and a
    human's spelling as the directory ties it (the login handle for a contact email), so
    one person's two spellings count once and a user erasure finds them. '' when either
    cannot be read."""
    try:
        return await folded_person(org, subject)
    except PersonUnresolved:
        return ""


async def folded_person(org: str, subject: str) -> str:
    """`one_person`, raising `PersonUnresolved` where the service-account registry or the
    directory fails, or the directory ties the subject to two accounts. '' only when no
    person stands behind the subject. An operator's `platform:` spelling is read from no
    directory: no account takes it, so it is one person's as it is."""
    from server.auth.aliases import login_handle
    from server.core.principals import is_platform

    if is_platform(subject):
        return subject.lower()
    subject = await _registered_creator(org, subject)
    if not subject:
        return ""
    try:
        folded = await login_handle(org, subject)
    except Exception as e:
        log.warning("token person not resolved: %s", type(e).__name__)
        raise PersonUnresolved("the directory could not be read") from e
    if folded is None:
        raise PersonUnresolved("the directory ties the token to two accounts", tied=True)
    return folded


async def _registered_creator(org: str, subject: str) -> str:
    """The person behind a service account, for a token minted without the `creator`
    claim: the first subject in its creator chain that is not a service account, as the
    registry records it; any other subject as given. '' when the chain has no person in it
    or is longer than `_MAX_CREATOR_HOPS`: an unknown principal is never counted as a
    separate person. A registry that cannot be read raises `PersonUnresolved`, since the
    same token names its person once the registry answers."""
    from server.auth.service_accounts import RegistryUnreadable, read_sa_creator

    for _ in range(_MAX_CREATOR_HOPS):
        if not subject.startswith("sa:"):
            return subject
        try:
            creator = await read_sa_creator(org, subject)
        except RegistryUnreadable as e:
            raise PersonUnresolved("the service-account registry could not be read") from e
        if creator is None or not creator.subject:
            return ""
        if creator.kind == "agent":
            # An agent sign-up: the namespace made its own account, and no person stands
            # behind it.
            return ""
        subject = creator.subject
    return ""
