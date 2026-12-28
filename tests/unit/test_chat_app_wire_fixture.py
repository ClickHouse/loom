"""The chat app's wire shapes, `chat_app/tests/fixtures/wire.json`, are the server's.

The chat app's own `tests/test_wire_fixture.py` holds the app and its fake Loom to the
file: the `identity.members_in` body the app sends and the answer the fake gives, the
`knowledge.catalog` body of a catalogue view and the most namespaces it names past the
home one, the `loom` object of a question read under a group with more namespaces, and
what the fake echoes of it. This test holds the same file to the server's models, so a
field renamed or bounded on either side fails here rather than in a deployment.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from server.assistant.api.models import AskOptions, AssistantAskOutput
from server.assistant.app.runtime import read_echo
from server.auth.reach import parse_audience
from server.identity.api.models_members_in import (
    MAX_MEMBERS_PER_CHECK,
    IdentityMembersInInput,
    IdentityMembersInOutput,
)
from server.knowledge.api.models_catalog import CATALOG_NAMESPACES_MAX, KnowledgeCatalogInput
from server.operations.arguments import IDENTITY_KEYS, TRANSPORT_KEYS, known_fields

WIRE: dict[str, Any] = json.loads(
    (
        Path(__file__).resolve().parents[2] / "chat_app" / "tests" / "fixtures" / "wire.json"
    ).read_text(encoding="utf-8")
)


def test_the_members_in_body_is_the_op_s_input_with_nothing_ignored() -> None:
    shape = WIRE["members_in"]
    body = shape["request"]
    known = known_fields(IdentityMembersInInput) or frozenset()
    assert set(body) <= known | TRANSPORT_KEYS | IDENTITY_KEYS
    sent = {k: v for k, v in body.items() if k not in TRANSPORT_KEYS}
    assert IdentityMembersInInput.model_validate(sent).model_dump(include=set(sent)) == sent
    assert shape["chunk"] <= MAX_MEMBERS_PER_CHECK


def test_the_catalogue_body_is_the_op_s_input_within_its_namespace_bound() -> None:
    shape = WIRE["catalog"]
    body = shape["request"]
    known = known_fields(KnowledgeCatalogInput) or frozenset()
    assert set(body) <= known | TRANSPORT_KEYS | IDENTITY_KEYS
    sent = {k: v for k, v in body.items() if k not in TRANSPORT_KEYS}
    assert KnowledgeCatalogInput.model_validate(sent).model_dump(include=set(sent)) == sent
    # The app names this many namespaces past the home one in each read.
    assert shape["chunk"] <= CATALOG_NAMESPACES_MAX


def test_the_fake_loom_s_members_in_answer_is_the_op_s_output() -> None:
    reply = WIRE["members_in"]["reply"]
    assert IdentityMembersInOutput.model_validate(reply).model_dump() == reply


def test_a_question_s_loom_object_and_its_echo_are_the_chat_route_s() -> None:
    ask, echo = WIRE["ask"], WIRE["echo"]
    options = AskOptions.model_validate(ask)
    assert options.namespaces == ask["namespaces"]
    # The route echoes the audience as sent, lower-cased: the form the app keeps.
    sent = parse_audience(ask["audience"]).sent
    assert sent == ask["audience"]
    answer = SimpleNamespace(
        answer_set=SimpleNamespace(
            namespaces=tuple(echo["namespaces_read"]),
            unread_count=echo["namespaces_unread_count"],
        ),
        audience=sent,
        # The `live` option as the question sent it, as the stream sets it.
        live=options.live,
    )
    assert read_echo(cast(Any, answer)) == echo
    assert AssistantAskOutput.model_validate(echo).model_dump(include=set(echo)) == echo
