"""Every read a parity check may send is an op the server serves to a viewer and that
writes nothing: the list, not the token, keeps the replay read-only, so a change that
makes a listed op a write fails here."""

from __future__ import annotations

import loom.ops
from loom.parity.signals import CHECK_OPS

from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME


def test_every_check_op_is_a_served_viewer_read() -> None:
    for name in sorted(CHECK_OPS):
        op = OPERATIONS_BY_NAME.get(name)
        assert op is not None, f"{name} is not served"
        assert op.required_role == Role.VIEWER, name
        # `read_only` would also refuse an audited read, such as a live read: still a read.
        assert not op.writes, name
        # A check's arguments are checked against the SDK's own table of the op's fields.
        assert name in loom.ops.OPS, f"the SDK does not know {name}"
