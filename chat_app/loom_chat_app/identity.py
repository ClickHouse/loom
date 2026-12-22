"""Who the app asks Loom for: the person who posted the question.

Loom acts for a person named by their email, so the app names one only when the
platform confirmed the email belongs to that person. A person it cannot name gets a
note and no answer: the app never asks Loom as itself for them.
"""

from __future__ import annotations

from dataclasses import dataclass

from loom_chat_app.adapters.base import Person
from loom_chat_app.loom_client import Asker


@dataclass(frozen=True)
class Refused:
    entry: str  # the inventory entry the person reads
    reason: str


def asker_for(person: Person) -> Asker | Refused:
    """The person as Loom's subject, their verified email lower-cased; refused when the
    platform verified none, or one a request header cannot carry. The email is tested as
    the platform holds it: folding first would turn a non-ASCII address, such as one
    with a long s or a sharp s, into another person's ASCII one."""
    email = person.email.strip()
    if not (person.email_verified and email and email.isascii() and email.isprintable()):
        return Refused("unmapped", "no_verified_email")
    return Asker("person", email.lower())
