"""One parse of the `Code: <n>.` a ClickHouse server error carries."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import aiohttp
import pytest
from clickhouse_connect.driver.exceptions import DatabaseError, DataError, OperationalError

from server.core.ch_errors import (
    error_code,
    error_name,
    is_throw_if_refusal,
    opened_no_connection,
    own_throw_if_refusal,
    refused_a_row,
    refused_at_admission,
    refused_before_it_ran,
    timed_out,
)
from server.core.errors import BackendTimeoutError
from tests.unit.ch_fake import chdb_error, no_connection, server_error


def test_error_code_reads_the_server_code_or_none() -> None:
    assert error_code(RuntimeError("Code: 60. DB::Exception: Table loom.x does not exist")) == 60
    assert error_code("HTTPDriver received Code: 159. Timeout exceeded") == 159
    assert error_code(RuntimeError("code: 159, no server code")) is None
    assert error_code(ValueError("")) is None


def test_a_statement_timed_out_at_clickhouses_limit_or_at_this_processs() -> None:
    assert timed_out(RuntimeError("Code: 159. DB::Exception: Timeout exceeded (TIMEOUT_EXCEEDED)"))
    assert timed_out(BackendTimeoutError("ClickHouse did not answer in time"))
    assert not timed_out(RuntimeError("Code: 33. DB::Exception: Cannot read all data"))


def test_error_name_reads_the_name_before_the_version_or_none() -> None:
    cloud = "Code: 36. DB::Exception: Invalid password. (BAD_ARGUMENTS) (version 26.10.2.93)"
    assert error_name(RuntimeError(cloud)) == "BAD_ARGUMENTS"
    assert (
        error_name("Code: 60. DB::Exception: Table loom.x does not exist (UNKNOWN_TABLE)") is None
    )
    assert error_name(ValueError("")) is None
    nested = (
        "Code: 279. DB::Exception: All connection tries failed. Log: Code: 210. Refused "
        "(NETWORK_ERROR) (version 26.10.2.93). (ALL_CONNECTION_TRIES_FAILED) (version 26.10.2.93)"
    )
    assert (error_code(nested), error_name(nested)) == (279, "ALL_CONNECTION_TRIES_FAILED")


def test_a_row_refusal_is_a_value_the_driver_or_the_server_refused() -> None:
    assert refused_a_row(DataError("Unable to create native array for column `c`"))
    assert refused_a_row(DatabaseError("Code: 321. DB::Exception: Value out of range"))
    # Refusals every insert meets: a missing grant, a dropped column, a read-only user.
    assert not refused_a_row(DatabaseError("Code: 497. DB::Exception: Not enough privileges"))
    assert not refused_a_row(DatabaseError("Code: 16. DB::Exception: No such column"))
    assert not refused_a_row(DatabaseError("Code: 164. DB::Exception: Cannot execute query"))
    assert not refused_a_row(ValueError("Code: 321. quoted, not ClickHouse's answer"))


# The server's 497 for a statement whose user lacks the grant it names.
_DENIED = (
    "writer: Not enough privileges. To execute this query, it's necessary to have the grant {}. "
    "(ACCESS_DENIED) (version 26.12.4.14)"
)
_OWN_GRANT = _DENIED.format("INSERT ON loom.memory")
# What a server answers before the statement, after its code: to a user that is read-only
# for the statement, to a request whose settings a read-only user may not send, and to a
# sign-in it does not accept.
_VERSION = " (version 26.12.4.14 (official build))"
_READ_ONLY = "writer: Cannot execute query in readonly mode. (READONLY)" + _VERSION
_READ_ONLY_SETTING = (
    "Cannot modify 'cast_string_to_dynamic_use_inference' setting in readonly mode. (READONLY)"
    + _VERSION
)
_SIGN_IN = (
    "writer: Authentication failed: password is incorrect, or there is no user with such name. "
    "(AUTHENTICATION_FAILED)" + _VERSION
)


def _missing_grant(grant: str, **shape: Any) -> DatabaseError:
    """The server's 497 for a statement whose user lacks `grant`, as the driver relays it."""
    return server_error(_DENIED.format(grant), 497, **shape)


def _before_it_ran(e: BaseException) -> bool:
    return refused_before_it_ran(e, insert_into="loom.memory")


def test_a_read_only_user_or_a_refused_sign_in_is_refused_before_the_statement_ran() -> None:
    """Fails when a refusal in the sentence a server gives before the statement does not
    read as one, or when a code that ClickHouse raises once a statement runs does: a write
    answered with it may have landed."""
    refusals = ((164, _READ_ONLY), (164, _READ_ONLY_SETTING), (516, _SIGN_IN))
    for code, message in refusals:
        assert _before_it_ran(server_error(message, code))
        assert _before_it_ran(server_error(message, code, detail="scrub"))
    # A statement that started: a memory limit, a refused row, a table gone read-only.
    for started in (241, 321, 242):
        assert not _before_it_ran(server_error("no", started))
    # No answer at all says nothing of the statement.
    assert not _before_it_ran(OperationalError("Network Error: Server disconnected"))
    # The `default` user's refused sign-in is another code, with a hint in its sentence.
    hinted = (
        "default: Authentication failed: password is incorrect, or there is no user with "
        "such name\n\nIf you have installed ClickHouse and forgot password you can reset "
        "it in the configuration file.\n\n. (REQUIRED_PASSWORD)"
    )
    assert not _before_it_ran(server_error(hinted, 194))


_TOO_BUSY = "Too many simultaneous queries. Maximum: 100. (TOO_MANY_SIMULTANEOUS_QUERIES)"


# ClickHouse answers 202 with HTTP 503 (`exceptionCodeToHTTPStatus`), a status the driver
# raises as `OperationalError`.
_BUSY_STATUS = 503


def test_a_server_too_busy_to_admit_the_statement_refused_it_before_it_ran() -> None:
    """Fails when a 202 the connected server answered, under the 503 it is sent with, does
    not read as a refusal at admission, in whatever sentence: a server raises it only as
    its process list takes the statement in. Fails too when one relayed from another
    server, a 503 with no exception code (a proxy's) or an answer with no server text
    reads as one, or when the refusals before the statement take it in."""
    busy = server_error(_TOO_BUSY + _VERSION, 202, status=_BUSY_STATUS)
    assert isinstance(busy, OperationalError) and refused_at_admission(busy)
    assert refused_at_admission(server_error(_TOO_BUSY, 202, status=_BUSY_STATUS, detail="scrub"))
    insert_queries = (
        "Too many simultaneous insert queries. Maximum: 10. (TOO_MANY_SIMULTANEOUS_QUERIES)"
    )
    assert refused_at_admission(server_error(insert_queries, 202, status=_BUSY_STATUS))
    assert refused_at_admission(server_error(_TOO_BUSY, 202))  # under another status
    relayed = f"Received from replica-2:9000. DB::Exception: {_TOO_BUSY}"
    assert not refused_at_admission(server_error(relayed, 202, status=_BUSY_STATUS))
    proxy = server_error(_TOO_BUSY, 202, status=_BUSY_STATUS, with_header=False)
    assert not refused_at_admission(proxy)
    assert not refused_at_admission(server_error(_TOO_BUSY, 202, status=503, detail=False))
    assert not refused_at_admission(server_error("Memory limit exceeded", 241, status=503))
    assert not _before_it_ran(busy) and not _before_it_ran(server_error(_TOO_BUSY, 202))


_FENCE = "rmt carry fence"


def test_a_guards_throw_if_counts_only_as_the_servers_own_answer() -> None:
    """Fails when the guard's `throwIf` reads as the connected server's own refusal in a
    form other than the driver's relay with the exception-code header: a status with no
    exception code, one the driver raises as `OperationalError`, or an answer relayed
    from another server. Any of those keeps a write's fences."""
    own = server_error(f"{_FENCE}: while executing 'FUNCTION throwIf'. ")
    assert own_throw_if_refusal(own, _FENCE)
    assert not own_throw_if_refusal(own, "rmt carry deadline")
    bare = server_error(f"{_FENCE}. ", with_header=False)
    assert is_throw_if_refusal(bare, _FENCE) and not own_throw_if_refusal(bare, _FENCE)
    for other in (
        server_error(f"{_FENCE}. ", status=503),
        server_error(f"Received from replica-2:9000. DB::Exception: {_FENCE}. "),
        server_error(f"{_FENCE}. ", detail=False),
    ):
        assert not own_throw_if_refusal(other, _FENCE), other


def _raised_from(cause: BaseException) -> OperationalError:
    try:
        raise OperationalError("Network Error") from cause
    except OperationalError as e:
        return e


def test_only_a_request_no_connection_was_opened_for_reads_as_one_never_sent() -> None:
    """Fails when the driver's error for a request its transport opened no connection
    for does not read as such, or when one whose connection was open does: a request on
    a connection that dropped, was reset or timed out may have reached the server."""
    assert opened_no_connection(no_connection())
    for once_open in (
        aiohttp.ServerDisconnectedError(),
        aiohttp.ServerTimeoutError("Timeout on reading data from socket"),
        aiohttp.ClientOSError(104, "Connection reset by peer"),
    ):
        assert not opened_no_connection(_raised_from(once_open)), once_open
    assert not opened_no_connection(OperationalError("Network Error"))
    assert not opened_no_connection(DatabaseError("Network Error"))


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(lambda: RuntimeError(str(server_error(_SIGN_IN, 516))), id="another type"),
        pytest.param(lambda: DataError(str(server_error(_SIGN_IN, 516))), id="a value's error"),
        pytest.param(
            lambda: DataError(f"Failed to write column 'k': Code: 516. DB::Exception: {_SIGN_IN}"),
            id="a value quoting a sign-in",
        ),
        pytest.param(
            lambda: DataError(
                f"Failed to write column 'k': Code: 497. DB::Exception: {_OWN_GRANT}"
            ),
            id="a value quoting a grant",
        ),
        # With no driver prefix, as Lite's chDB raises an engine error.
        pytest.param(lambda: chdb_error(_SIGN_IN, 516), id="no driver prefix"),
        pytest.param(lambda: chdb_error(_OWN_GRANT, 497), id="no driver prefix, a grant"),
        pytest.param(
            lambda: DatabaseError(str(server_error(_SIGN_IN, 516))), id="no code of the driver's"
        ),
        pytest.param(
            lambda: DatabaseError(str(server_error(_SIGN_IN, 516)), code=164),
            id="another code of the driver's",
        ),
        pytest.param(
            lambda: server_error(_READ_ONLY, 164, with_header=False),
            id="a status with no exception code",
        ),
        pytest.param(lambda: server_error(_SIGN_IN, 516, body_code=241), id="two codes"),
        pytest.param(lambda: server_error(_SIGN_IN, 241, body_code=516), id="two codes, swapped"),
        pytest.param(
            lambda: server_error(f"Received from replica-2:9000. DB::Exception: {_SIGN_IN}", 516),
            id="relayed from another server",
        ),
        pytest.param(
            lambda: server_error(f"Received from replica-2:9000. DB::Exception: {_OWN_GRANT}", 497),
            id="a grant relayed from another server",
        ),
        pytest.param(lambda: server_error(_SIGN_IN, 516, retried=True), id="a retried status"),
        pytest.param(
            lambda: _missing_grant("INSERT ON loom.memory", retried=True),
            id="a grant, a retried status",
        ),
        pytest.param(lambda: server_error(_SIGN_IN, 516, detail=False), id="no server text"),
        pytest.param(
            lambda: _missing_grant(
                f"SELECT(org) ON loom.memory_versions. It followed: {_OWN_GRANT}"
            ),
            id="the grant later in the text",
        ),
        pytest.param(
            lambda: server_error(f"A view failed with {_OWN_GRANT}", 497),
            id="the grant after other words",
        ),
    ],
)
def test_an_error_that_only_resembles_a_refusal_before_the_statement_is_not_one(
    error: Callable[[], BaseException],
) -> None:
    """Fails when an error that is not the driver's relay of this server's own answer
    reads as a refusal before the statement ran, and its write gives up its fences: one
    that quotes such an answer, a status with no exception code, an answer relayed from
    another server, or one under a status the driver retries (`OperationalError`)."""
    assert not _before_it_ran(error())


@pytest.mark.parametrize(
    ("code", "message"),
    [
        pytest.param(164, "Replica is not active right now. (READONLY)", id="a replica not active"),
        pytest.param(
            164,
            "writer: Cannot execute query in readonly mode: while pushing to view "
            "loom.memory_versions_mv (5c2d6a1e-4b7f-4c0a-9d3e-8f1a2b3c4d5e). (READONLY)",
            id="read-only at a view's write",
        ),
        pytest.param(
            164,
            "Could not reserve 1.00 MiB on the disks of the storage policy because all disk "
            "volumes are readonly. (READONLY)",
            id="read-only disk volumes",
        ),
        pytest.param(
            516,
            "The credentials of the object storage were refused. (AUTHENTICATION_FAILED)",
            id="a storage credential",
        ),
        pytest.param(
            516,
            "The connection to the remote table failed with writer: Authentication failed: "
            "password is incorrect, or there is no user with such name. (AUTHENTICATION_FAILED)",
            id="the sign-in later in the text",
        ),
        pytest.param(
            516,
            "writer: Authentication failed: password is incorrect, or there is no user with "
            "such name.: while pushing to view loom.memory_versions_mv "
            "(5c2d6a1e-4b7f-4c0a-9d3e-8f1a2b3c4d5e). (AUTHENTICATION_FAILED)",
            id="a sign-in refused at a view's write",
        ),
    ],
)
def test_a_read_only_or_sign_in_code_raised_while_a_statement_runs_is_not_a_refusal_before_it(
    code: int, message: str
) -> None:
    """Fails when a 164 or a 516 reads as a refusal before the statement on its code alone.
    A server raises both while a statement runs too, in another sentence or with words
    between the sentence and the code's name, and such an answer can follow rows the
    statement wrote."""
    assert not _before_it_ran(server_error(message + _VERSION, code))
    assert not _before_it_ran(server_error(message, code, detail="scrub"))


def test_a_missing_grant_precedes_an_insert_only_as_insert_on_its_own_table() -> None:
    """Fails when a 497 that can follow a write reads as a refusal before the statement
    ran: a view's read of the inserted block is checked once the row is in the table."""
    own = ("INSERT ON loom.memory", "INSERT(org, namespace, key) ON loom.memory")
    for grant in own:
        denied = _missing_grant(grant)
        assert error_code(denied) == 497
        assert _before_it_ran(denied)
        assert _before_it_ran(_missing_grant(grant, detail="scrub"))
        assert not refused_before_it_ran(denied, insert_into="loom.memory_versions")
    # A database name the server quotes, as the statement does.
    quoted = _missing_grant("INSERT(org) ON `acme-loom`.memory")
    assert refused_before_it_ran(quoted, insert_into="`acme-loom`.memory")
    kept = (
        # The read a view makes of the block the insert wrote.
        "SELECT(org, namespace, key) ON loom.memory",
        "SELECT(org) ON loom.memory: while pushing to view loom.memory_versions_mv",
        # The read of the column types the driver makes for an insert handed none.
        "SHOW COLUMNS ON loom.memory",
        # Another table: a view's target, or one whose name the insert's begins.
        "INSERT ON loom.memory_versions",
        "INSERT ON loom.mem",
        "INSERT ON other.memory",
        # More than the one grant on the table.
        "INSERT ON loom.memory, SELECT ON loom.memory",
        "INSERT ON loom.memory WITH GRANT OPTION",
    )
    for grant in kept:
        assert not _before_it_ran(_missing_grant(grant)), grant
    # A wording the pattern does not know.
    assert not _before_it_ran(server_error("Not enough privileges. (ACCESS_DENIED)", 497))
