"""One parse of the `Code: <n>.` a ClickHouse server error carries."""

from __future__ import annotations

from clickhouse_connect.driver.exceptions import DatabaseError, DataError, OperationalError

from server.core.ch_errors import (
    error_code,
    error_name,
    refused_a_row,
    refused_before_it_ran,
)


def test_error_code_reads_the_server_code_or_none() -> None:
    assert error_code(RuntimeError("Code: 60. DB::Exception: Table loom.x does not exist")) == 60
    assert error_code("HTTPDriver received Code: 159. Timeout exceeded") == 159
    assert error_code(RuntimeError("code: 159, no server code")) is None
    assert error_code(ValueError("")) is None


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


def test_an_access_refusal_is_a_statement_the_server_refused_before_it_ran() -> None:
    """Fails when a code that ClickHouse raises once a statement runs reads as an access
    refusal: a write answered with it may have landed."""
    refusals = (
        "Code: 497. DB::Exception: Not enough privileges. (ACCESS_DENIED)",
        "Code: 164. DB::Exception: Cannot execute query in readonly mode. (READONLY)",
        "Code: 516. DB::Exception: Authentication failed. (AUTHENTICATION_FAILED)",
    )
    for refusal in refusals:
        assert refused_before_it_ran(DatabaseError(refusal))
        # Another error that quotes the text is not ClickHouse's answer.
        assert not refused_before_it_ran(RuntimeError(refusal))
    assert error_code(refusals[0]) == 497
    # A statement that started: a memory limit, a refused row, a table gone read-only.
    for started in (241, 321, 242):
        assert not refused_before_it_ran(DatabaseError(f"Code: {started}. DB::Exception: no"))
    # No answer at all says nothing of the statement.
    assert not refused_before_it_ran(OperationalError("Network Error: Server disconnected"))
