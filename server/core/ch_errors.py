"""Which driver errors `CHClient` retries, and how; and how a ClickHouse error reads
to a caller that must tell the server's state from a refusal of its rows.

A transient network failure is retried on a reconnect; an error that is a
property of the replica that answered is retried on a fresh connection so the
load balancer can pick another; a replica that rejects the quantized-codes
setting mid-upgrade is retried without it. Everything else is re-raised.
"""

from __future__ import annotations

import re

import aiohttp
from clickhouse_connect.driver.exceptions import DatabaseError, DataError, OperationalError

from server.core.errors import (
    BACKEND_NOT_NOW,
    BackendTimeoutError,
    BackendUnavailableError,
    OverloadedError,
)
from server.settings import settings

# Transient connection failures worth a reconnect-retry. NOT ClickHouseError:
# semantic errors (syntax/permission/type) won't fix on retry. The aiohttp
# backend wraps every transport failure (a peer close, a reset, its own read timeout) into
# `OperationalError("Network Error: …")`, which `is_transient_network_error`
# recognises. `TimeoutError` is deliberately absent: the only one that reaches
# this layer is loom's own class deadline, and a statement
# that hung once is not re-run for another deadline.
_RECONNECTABLE_EXCEPTIONS = (
    ConnectionError,
    OSError,
)
_NETWORK_ERROR_MARK = "Network Error"
# A coded vector column refuses a vector of another width with this code
# (SIZES_OF_ARRAYS_DONT_MATCH); running the same INSERT again cannot pass.
WIDTH_MISMATCH_CODE = 190
# A CHECK constraint refused an insert: on a cell, a move's fence (`ch.insert`).
VIOLATED_CONSTRAINT_CODE = 469
# A statement names a table or a database that does not exist.
UNKNOWN_TABLE_CODE = 60
UNKNOWN_DATABASE_CODE = 81
# A read past its `max_rows_to_read`, `max_bytes_to_read` or `max_execution_time`.
TOO_MANY_ROWS_CODE = 158
TOO_MANY_BYTES_CODE = 307
TIMEOUT_EXCEEDED_CODE = 159  # not a setting: ClickHouse's error code
# A read past its `max_result_rows` or `max_result_bytes`, with `result_overflow_mode` throw.
TOO_MANY_ROWS_OR_BYTES_CODE = 396  # not a setting: ClickHouse's error code
# The server, the user or the query ran out of memory (MEMORY_LIMIT_EXCEEDED).
MEMORY_LIMIT_EXCEEDED_CODE = 241  # not a setting: ClickHouse's error code
# UNFINISHED, which a mutation awaited with `mutations_sync` (or `lightweight_deletes_sync`)
# raises when it failed on a part or some replicas have not applied it.
UNFINISHED_CODE = 341  # not a setting: ClickHouse's error code
# A function given a type it cannot read (ILLEGAL_TYPE_OF_ARGUMENT).
ILLEGAL_TYPE_OF_ARGUMENT_CODE = 43
# A KILL QUERY that matched no statement, under `kill_throw_if_noop` (NOTHING_TO_KILL).
NOTHING_TO_KILL_CODE = 785  # not a setting: ClickHouse's error code
# The output mode of an ON CLUSTER statement sent through `execute`. It fails as 'throw'
# does for a server that did not finish, whatever a profile sets, but sends no status rows
# first: an error after them comes mid-body over HTTP, which the client takes for a dropped
# connection (`is_transient_network_error`) and sends the statement again.
DDL_FAIL_WITHOUT_ROWS = {"distributed_ddl_output_mode": "none"}


def is_transient_network_error(e: BaseException) -> bool:
    """A dropped, reset or peer-closed connection, before or after the request
    was sent — the driver cannot tell which, and neither can loom."""
    if isinstance(e, _RECONNECTABLE_EXCEPTIONS) and not isinstance(e, TimeoutError):
        return True
    return isinstance(e, OperationalError) and _NETWORK_ERROR_MARK in str(e)


def opened_no_connection(e: BaseException) -> bool:
    """The driver opened no connection to send a request on: its transport could not
    connect (a refused connection, no route, a failed TLS handshake or proxy connect),
    so no byte of the request left. The driver raises `OperationalError` from the
    transport's `ClientConnectorError`; a connection that dropped or timed out once open
    raises from another class."""
    return isinstance(e, OperationalError) and isinstance(e.__cause__, aiohttp.ClientConnectorError)


# Server-side errors that are a property of the REPLICA that answered, not of
# the query: retried on a fresh connection, `ch_replica_bound_retries` times, so
# the load balancer can hand the request to another replica. During a rolling
# Cloud upgrade an older replica can fail a query (e.g. `NOT_FOUND_COLUMN_IN_BLOCK`
# on the text-index leg of bm25_hybrid search under FINAL) that succeeds on the
# next connection. A code that is usually a genuine SQL bug is retried as many
# times and re-raised if it repeats, so a real bug still surfaces, a few
# round-trips later.
# 10  NOT_FOUND_COLUMN_IN_BLOCK — a 26.6 replica's FINAL+PREWHERE bug
# 242 TABLE_IS_READ_ONLY — one replica lost its Keeper session; the others serve
# 999 KEEPER_EXCEPTION "Session expired" — same event, seen from the query side
_REPLICA_BOUND_ERROR_CODES: tuple[int, ...] = (10, 242, 999)
# Strict-mode KeeperMap answers, the same on every replica.
_KEEPER_ANSWERS: tuple[str, ...] = ("Node exists", "Bad version")
# A strict-mode KeeperMap write on a key another request just dropped (each
# key is a node under <table root>/data/): a lost race, not a replica problem.
_KEEPER_MAP_RACE: tuple[str, ...] = ("Transaction failed (No node)", "/data/")


# Server states that clear on their own; the same insert lands once they do.
# 202 TOO_MANY_SIMULTANEOUS_QUERIES, 225 NO_ZOOKEEPER, 242 TABLE_IS_READ_ONLY,
# 252 TOO_MANY_PARTS (a merge backlog), 319 UNKNOWN_STATUS_OF_INSERT, 999 KEEPER_EXCEPTION
_SERVER_STATE_CODES: tuple[int, ...] = (202, 225, 242, 252, 319, 999)
# Code 252 for an INSERT block spanning more partitions than the server allows: the rows'
# own refusal, which a smaller batch avoids.
_ROWS_SPAN_PARTITIONS = "Too many partitions for single INSERT block"
# 241 MEMORY_LIMIT_EXCEEDED against the server's whole memory or the user's, which other
# queries share, not the query's own limit: "(total)", or the user's as "(for user)" in
# older servers' text and "User memory limit exceeded" in current ones (26.5 and later).
_SHARED_MEMORY = ("(total)", "(for user)", "user memory limit exceeded")
# The code of the error an awaited mutation failed on a part with, as its UNFINISHED
# quotes it: `reason: 'Code: 241. DB::Exception: …'`.
_PART_FAILURE_CODE = re.compile(r"reason: 'Code: (\d+)\.")


def is_shared_memory_limit(e: BaseException) -> bool:
    """ClickHouse ran short of the server's or the user's memory, which other queries
    share: a state that passes, not a refusal of this statement. An awaited mutation's
    UNFINISHED reads as the error it failed on a part with."""
    if not isinstance(e, DatabaseError):
        return False
    text = str(e)
    code = error_code(text)
    if code == UNFINISHED_CODE and (part := _PART_FAILURE_CODE.search(text)):
        code = int(part.group(1))
    if code != MEMORY_LIMIT_EXCEEDED_CODE:
        return False
    lowered = text.lower()
    return any(scope in lowered for scope in _SHARED_MEMORY)


def is_passing_state(e: BaseException) -> bool:
    """ClickHouse answered with a state of its own that clears by itself (a merge
    backlog, Keeper lost, too many queries), or every pooled connection was busy: the
    rows were not refused, and the same insert lands later."""
    if isinstance(e, OverloadedError) or is_shared_memory_limit(e):
        return True
    return (
        isinstance(e, DatabaseError)
        and error_code(e) in _SERVER_STATE_CODES
        and _ROWS_SPAN_PARTITIONS not in str(e)
    )


def is_connection_failure(e: BaseException) -> bool:
    """No answer from ClickHouse to the request: the client's reconnect gave up
    (`BackendUnavailableError`), or the driver's connection dropped, timed out or met a
    proxy's own status (`OperationalError`). Whether the server or the request is at
    fault only a probe of the server tells."""
    return isinstance(e, BackendUnavailableError | OperationalError)


# A server that did not answer a statement: ClickHouse's own socket timeout or network
# error, or a server a `clusterAllReplicas` read asks that no connection try reached.
# 209 SOCKET_TIMEOUT, 210 NETWORK_ERROR, 279 ALL_CONNECTION_TRIES_FAILED
_NO_ANSWER_CODES = frozenset({209, 210, 279})


def no_answer(e: BaseException) -> bool:
    """No answer from a server, the connected one or one a read through
    `clusterAllReplicas` asks: a wait that retries it may get one once the server is
    back."""
    return (
        is_connection_failure(e)
        or is_transient_network_error(e)
        or error_code(e) in _NO_ANSWER_CODES
    )


def shard_cause(e: BaseException) -> BaseException:
    """What failed under `e`, raised by a content shard's client: a failed connect
    (`ch.ContentShardClient.connect_once`) and a registry endpoint that is not `host:port`
    (`content_directory._host_port`) come wrapped, and the cause tells a shard that does not
    answer (`no_answer`) from any other failure."""
    return e.__cause__ if isinstance(e, BackendUnavailableError) and e.__cause__ else e


def retry_may_pass(e: BaseException) -> bool:
    """Whether a retry of what raised `e` may pass, the store being unable to answer now:
    ClickHouse down, busy or past the statement's deadline (`BACKEND_NOT_NOW`), a socket
    error, no answer from a server (`no_answer`), or a state of ClickHouse's own that
    clears by itself (`is_passing_state`). Any other error, such as a statement ClickHouse
    refuses or a program's own, raises again on a retry."""
    return isinstance(e, (*BACKEND_NOT_NOW, OSError)) or is_passing_state(e) or no_answer(e)


def store_wide(e: BaseException) -> bool:
    """Whether a failure is the store's, which no item causes: it does not answer
    (`no_answer`), or is in a state of its own that clears by itself
    (`is_passing_state`). Any other failure a retry may pass is a statement past its
    deadline, which an item's own size can cause at every pass."""
    return no_answer(e) or is_passing_state(e)


async def clickhouse_answers() -> bool:
    """ClickHouse answers a trivial query now."""
    from server.core.ch import get_client

    try:
        return await get_client().query_one("SELECT 1 AS ok") is not None
    except Exception:  # noqa: BLE001 — a probe that fails is its answer
        return False


async def refused_nothing(error: BaseException, *, probe: bool) -> bool:
    """ClickHouse did not refuse the rows: it answered with a state that clears by
    itself, or it does not answer at all. A connection that failed while ClickHouse
    answers a probe is the request's own: a refusal. Without the probe, no connection
    failure is."""
    if is_passing_state(error):
        return True
    if not is_connection_failure(error):
        return False
    return not probe or not await clickhouse_answers()


# The server's codes for a value of the rows sent that their table cannot hold: text or a
# number it cannot parse, a value out of its type's range, a vector of another width, a
# CHECK constraint. Other rows of the same insert may be stored.
_ROW_REFUSAL_CODES = frozenset(
    {
        6,  # CANNOT_PARSE_TEXT
        27,  # CANNOT_PARSE_INPUT_ASSERTION_FAILED
        38,  # CANNOT_PARSE_DATE
        41,  # CANNOT_PARSE_DATETIME
        69,  # ARGUMENT_OUT_OF_BOUND
        72,  # CANNOT_PARSE_NUMBER
        WIDTH_MISMATCH_CODE,
        321,  # VALUE_IS_OUT_OF_RANGE_OF_DATA_TYPE
        376,  # CANNOT_PARSE_UUID
        407,  # DECIMAL_OVERFLOW
        469,  # VIOLATED_CONSTRAINT
    }
)


def refused_a_row(e: BaseException) -> bool:
    """An insert refused for a value of its rows, by the driver, which cannot encode it
    (`DataError`), or by the server: an insert of other rows may land. A refusal every
    insert meets (a missing grant, a column dropped, a read-only user) is not one."""
    if isinstance(e, DataError):
        return True
    return isinstance(e, DatabaseError) and error_code(e) in _ROW_REFUSAL_CODES


def refused_before_it_ran(e: BaseException, *, insert_into: str) -> bool:
    """ClickHouse refused an insert into `insert_into` (the table as the statement names
    it) before the statement ran, so it wrote nothing and none of it runs on: a read-only
    user, a sign-in it does not accept, or the missing `INSERT` grant on that table. Each
    is read on the sentence a server gives before the statement (`_BEFORE_THE_STATEMENT`),
    never on its code alone: a server raises 164 and 516 while a statement runs too, and a
    497 for another grant or another table, as the read a view makes once the row is in
    the table does. An answer in any other wording is not one. Only the driver's relay of
    the connected server's own answer is read (`_OWN_ANSWER_START`): an error that quotes
    such an answer, a status with no exception code, and an answer the server relays
    from another server are not refusals. It is the answer to one attempt, and says
    nothing of an attempt sent before it."""
    # The driver relays an answer as this class itself. A subclass is an error of its own
    # or, as `OperationalError`, an answer under a status that a proxy gives too.
    if type(e) is not DatabaseError:
        return False
    text = str(e)
    start = _OWN_ANSWER_START.match(text)
    if start is None or e.code != (code := int(start.group(1))):
        return False
    sentence = _BEFORE_THE_STATEMENT.get(code)
    said = sentence.match(text, start.end()) if sentence is not None else None
    if said is None:
        return False
    # The one sentence that names a table names the insert's own.
    return code != 497 or said.group(1).replace("`", "") == insert_into.replace("`", "")


def refused_at_admission(e: BaseException) -> bool:
    """The connected server was too busy to admit the statement (202
    TOO_MANY_SIMULTANEOUS_QUERIES), so none of it ran: a server raises 202 only as its
    process list takes a statement in, before the statement's pipeline is built, whatever
    its sentence. ClickHouse answers it with HTTP 503, a status the driver raises as
    `OperationalError` without sending the request again when the call allows no retry
    (an insert's does not). Only the driver's relay of the server's own answer with its
    exception-code header is read (`_OWN_ANSWER_START`): a 503 a proxy gave, which has
    no exception code, and an answer relayed from another server are not refusals. It is
    the answer to one attempt, and says nothing of an attempt sent before it."""
    if not isinstance(e, DatabaseError) or type(e) not in (DatabaseError, OperationalError):
        return False
    start = _OWN_ANSWER_START.match(str(e))
    return start is not None and e.code == int(start.group(1)) == _TOO_MANY_QUERIES


def own_throw_if_refusal(e: BaseException, message: str) -> bool:
    """The connected server's own `throwIf` refusal with `message`, as the driver relays
    it with the exception-code header (`_OWN_ANSWER_START`). A status with no exception
    code, one the driver raises as `OperationalError` and an answer relayed from another
    server are not: `is_throw_if_refusal` reads those too, for a caller that only needs
    to know the guard's message."""
    if type(e) is not DatabaseError or e.code != _THROW_IF_CODE:
        return False
    text = str(e)
    start = _OWN_ANSWER_START.match(text)
    if start is None or int(start.group(1)) != _THROW_IF_CODE:
        return False
    if not text.startswith(message, start.end()):
        return False
    return _THROW_IF_END.match(text, start.end() + len(message)) is not None


_SERVER_CODE = re.compile(r"Code: (\d+)\.")
_ERROR_NAME = re.compile(r"\(([A-Z][A-Z0-9_]*)\) \(version ")


_DRIVER_PREFIX_TEXT = r"Received ClickHouse exception, code: (\d+), server response: "
_DRIVER_PREFIX = re.compile("^" + _DRIVER_PREFIX_TEXT)
# A server's own answer as the HTTP driver relays it with the exception-code header, whose
# code the text repeats; `Received from` starts one the server relays from another server.
# Lite's chDB raises no such text: it has no user, grant or read-only mode to refuse with.
_OWN_ANSWER_START = re.compile(
    _DRIVER_PREFIX_TEXT + r"Code: \1\. DB::Exception: (?!Received from )"
)
# What follows that start in a 497 whose one missing grant is `INSERT`, on all or some
# columns of the table it captures, after the user's name: one word with no colon.
_MISSING_INSERT_GRANT = re.compile(
    r"[^\s:]+: Not enough privileges\. To execute this query, it's necessary to have the "
    r"grant INSERT(?:\([^)]*\))? ON (\S+?)\.(?:\s|$)"
)
# What follows it in the 164 of a user that is read-only for the statement, or of a request
# whose settings a read-only user may not send. The code's name follows the sentence at
# once: a 164 raised while the statement runs carries words between them.
_READ_ONLY_USER = re.compile(
    r"(?:[^\s:]+: Cannot execute query in readonly mode"
    r"|Cannot modify '[^']+' setting in readonly mode)\. \(READONLY\)"
)
# What follows it in the 516 of a sign-in the server does not accept, with the code's
# name at once after the sentence, as in the 164.
_SIGN_IN_REFUSED = re.compile(
    r"[^\s:]+: Authentication failed: password is incorrect, or there is no user with such "
    r"name\. \(AUTHENTICATION_FAILED\)"
)
# The sentence a server was measured to give, by code, when it refuses an insert before
# the statement runs: it checks the `INSERT` grant on the insert's own target before it
# builds the statement's pipeline. The same codes in another sentence can follow rows the
# statement wrote: a view of that table reads the inserted block under the caller's
# grants once the row is in the table, and answers 497 too.
_BEFORE_THE_STATEMENT = {
    164: _READ_ONLY_USER,  # READONLY
    497: _MISSING_INSERT_GRANT,  # ACCESS_DENIED
    516: _SIGN_IN_REFUSED,  # AUTHENTICATION_FAILED
}
_TOO_MANY_QUERIES = 202  # TOO_MANY_SIMULTANEOUS_QUERIES
_THROW_IF_CODE = 395  # FUNCTION_THROW_IF_VALUE_IS_NON_ZERO
# The server's own throwIf refusal (FUNCTION_THROW_IF_VALUE_IS_NON_ZERO), as the HTTP
# driver relays it with or without the exception-code header.
_THROW_IF_START = re.compile(
    rf"(?:{_DRIVER_PREFIX_TEXT}|HTTP driver received HTTP status \d+, server response: )"
    r"Code: 395\. DB::Exception: "
)
# As the chDB backend raises the engine's error (Loom Lite): with no prefix. Only there,
# so on a server a refusal still needs the driver's prefix.
_CHDB_THROW_IF_START = re.compile(r"Code: 395\. DB::Exception: ")
# What follows the thrown message: its `.` or `:`, then the server's suffix or the end.
_THROW_IF_END = re.compile(r"[.:](?:\s|$)")


# A quote can be doubled or escaped with a backslash. A syntax error can
# truncate the statement inside a literal, so the closing quote is optional.
_LITERAL = r"'(?:[^'\\]|\\.|'')*'?"
# The passwords such a quote can carry. In a CREATE or ALTER USER: each `BY '<password>'`
# after its IDENTIFIED, and after each authentication type that takes a password or its
# hash, for a quote that starts past the IDENTIFIED. In a named collection: its `password`
# key.
_IDENTIFIED = re.compile(r"\bIDENTIFIED\b", re.IGNORECASE)
_BY_LITERAL = re.compile(rf"\b(BY\s+){_LITERAL}", re.IGNORECASE)
_SECRET_AUTH_TYPES = (
    "plaintext_password",
    "sha256_password",
    "double_sha1_password",
    "bcrypt_password",
    "scram_sha256_password",
    "sha256_hash",
    "double_sha1_hash",
    "bcrypt_hash",
    "scram_sha256_hash",
)
_AUTH_TYPE_BY_LITERAL = re.compile(
    rf"\b((?:{'|'.join(_SECRET_AUTH_TYPES)})\s+BY\s+){_LITERAL}", re.IGNORECASE
)
_PASSWORD_KEY = re.compile(rf"\b(password\s*=\s*){_LITERAL}", re.IGNORECASE)


def redact_sql_error(line: str) -> str:
    """Replace password and hash literals in a quoted statement with `'…'`.
    Redact each `BY` literal after IDENTIFIED or a password authentication type
    and each `password =` literal. Keep other literals intact."""
    if found := _IDENTIFIED.search(line):
        line = line[: found.end()] + _BY_LITERAL.sub(r"\1'…'", line[found.end() :])
    line = _AUTH_TYPE_BY_LITERAL.sub(r"\1'…'", line)
    return _PASSWORD_KEY.sub(r"\1'…'", line)


def error_line(e: BaseException, limit: int | None = 200) -> str:
    """The first line of an error a person can read, at most `limit` characters
    (None: all of it): without the driver's prefix and the URL it appends, and
    with SQL passwords and hashes redacted before the line is shortened.
    An exception with no text gives its type."""
    lines = str(e).splitlines()
    if not lines:
        return type(e).__name__
    line = _DRIVER_PREFIX.sub("", lines[0]).split(" (for url")[0]
    return redact_sql_error(line)[:limit]


def error_code(e: BaseException | str) -> int | None:
    """The ClickHouse server error code an exception (or its text) carries as
    `Code: <n>.`, or None."""
    m = _SERVER_CODE.search(str(e))
    return int(m.group(1)) if m else None


def timed_out(e: BaseException) -> bool:
    """Whether a statement ended at its time limit: ClickHouse's (`max_execution_time`,
    TIMEOUT_EXCEEDED), or this process's (`BackendTimeoutError`)."""
    return isinstance(e, BackendTimeoutError) or error_code(e) == TIMEOUT_EXCEEDED_CODE


def error_name(e: BaseException | str) -> str | None:
    """The error name a ClickHouse server error carries before its version, as
    `(BAD_ARGUMENTS) (version …)`, or None. A nested message ends with the outer
    exception's name, the one `error_code` reads the code of."""
    names = _ERROR_NAME.findall(str(e))
    return names[-1] if names else None


def is_throw_if_refusal(e: BaseException, message: str) -> bool:
    """Whether `e` is the server's throwIf refusal with `message`. Other errors that
    quote the statement, and so its throwIf literal, do not count."""
    if not isinstance(e, DatabaseError) or e.code not in (None, 395):
        return False
    text = str(e)
    start = (_CHDB_THROW_IF_START if settings.storage == "chdb" else _THROW_IF_START).match(text)
    if start is None or not text.startswith(message, start.end()):
        return False
    return _THROW_IF_END.match(text, start.end() + len(message)) is not None


def is_replica_bound_error(e: BaseException) -> bool:
    if not isinstance(e, DatabaseError):
        return False
    msg = str(e)
    if any(answer in msg for answer in _KEEPER_ANSWERS) or all(p in msg for p in _KEEPER_MAP_RACE):
        return False
    return any(f"Code: {code}." in msg for code in _REPLICA_BOUND_ERROR_CODES)


__all__ = [
    "error_code",
    "error_name",
    "is_connection_failure",
    "is_passing_state",
    "is_shared_memory_limit",
    "is_replica_bound_error",
    "is_throw_if_refusal",
    "is_transient_network_error",
    "no_answer",
    "opened_no_connection",
    "own_throw_if_refusal",
    "refused_a_row",
    "refused_at_admission",
    "refused_before_it_ran",
    "shard_cause",
    "store_wide",
]
