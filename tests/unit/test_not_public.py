"""`not_public` runs its block where diagnostics are not public, and leaves them public
after it."""

from __future__ import annotations

import pytest

from server.core.diagnostics import codes_only, public_diagnostics
from tests.unit.not_public import NOT_PUBLIC, not_public


@pytest.mark.parametrize("kind", NOT_PUBLIC)
def test_each_scope_is_not_public_and_ends_with_its_block(kind: str) -> None:
    assert public_diagnostics()
    with not_public(kind):
        assert not public_diagnostics()
        # Only private work sets the codes-only scope; a marked owner leaves it unset.
        assert codes_only() is (kind == "private_work")
    assert public_diagnostics() and not codes_only()


def test_an_unknown_scope_is_refused() -> None:
    with pytest.raises(ValueError), not_public("private"):
        pass
