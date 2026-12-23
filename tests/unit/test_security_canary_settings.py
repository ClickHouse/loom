"""security_canary_namespaces: exactly two distinct names of ordinary namespaces, read as a
pair by the canary."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from server.core import naming
from server.insights.app import security_canary as app
from server.settings import settings
from server.settings.catalog import ObservabilitySettings


def test_the_default_is_the_canary_pair() -> None:
    assert (
        ObservabilitySettings().security_canary_namespaces == '["loom-canary-a", "loom-canary-b"]'
    )
    assert app.namespaces() == ("loom-canary-a", "loom-canary-b")


def test_the_pair_is_read_when_the_canary_runs(monkeypatch) -> None:
    monkeypatch.setattr(settings, "security_canary_namespaces", '["probe-x", "probe-y"]')
    assert app.namespaces() == ("probe-x", "probe-y")


@pytest.mark.parametrize(
    "names",
    [
        ["loom-canary-a"],
        ["loom-canary-a", "loom-canary-b", "loom-canary-c"],
        ["loom-canary-a", "loom-canary-a"],
        ["loom-canary-a", naming.new_mirror_name()],
        ["loom-canary-a", "col-probe"],
        ["loom-canary-a", "personal-probe"],
        ["loom-canary-a", f"{naming.SSO_NAMESPACE_PREFIX}ana-0123abcd"],
        ["loom-canary-a", "Not_A_Namespace"],
        ["loom-canary-a", 7],
    ],
)
def test_a_pair_that_is_not_two_ordinary_names_is_refused(names: list[object]) -> None:
    with pytest.raises(ValidationError, match="security_canary_namespaces"):
        ObservabilitySettings(security_canary_namespaces=json.dumps(names))
