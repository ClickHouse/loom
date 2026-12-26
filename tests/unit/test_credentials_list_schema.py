"""`credentials.list` answers no field that could hold a value: no property of its output's
JSON schema, at any depth, is named for a secret or a sealed column, and none names a
removal, which each surface words from the row's kind."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from server.identity.api.models_credentials import CredentialsListOutput

FORBIDDEN = {"value", "secret", "password", "token", "sealed", "ciphertext", "private_key"}


def _properties(schema: dict[str, Any]) -> Iterator[str]:
    """Every property name of `schema` and of each definition it holds."""
    for node in (schema, *schema.get("$defs", {}).values()):
        yield from node.get("properties", {})


def _problems(schema: dict[str, Any]) -> list[str]:
    return sorted(
        name
        for name in _properties(schema)
        if name in FORBIDDEN or name.endswith("_enc") or "removal" in name
    )


def test_no_output_property_is_named_for_a_value_or_a_removal() -> None:
    schema = CredentialsListOutput.model_json_schema()
    assert "credential_id" in set(_properties(schema))  # the walk reaches the rows
    assert _problems(schema) == []


def test_the_check_finds_a_value_field() -> None:
    leaked = {"properties": {"ok": {}}, "$defs": {"Row": {"properties": {"secret_enc": {}}}}}
    assert _problems(leaked) == ["secret_enc"]
    assert _problems({"properties": {"removal": {}, "token": {}}}) == ["removal", "token"]
