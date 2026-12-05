"""Wire models of `knowledge.suites.publish`, `get` and `list`. Handlers are in
server/knowledge/app/suites.py; the rules between fields in server/knowledge/domain/suites.py."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints

from server.core.naming import NAMESPACE_MAX_LEN

# A suite's name: lower-case letters, digits, `_`, `.` and `-`, at most 64 characters.
_SuiteName = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_.-]{0,63}$")]
_MemoryKey = Annotated[str, StringConstraints(min_length=1, max_length=1024)]
_KeyPrefix = Annotated[str, StringConstraints(min_length=1, max_length=256)]

CaseKind = Literal["expect", "decline", "must_not_state"]


class SuiteOrigin(BaseModel):
    # The namespace that holds the run.
    namespace: str = Field(min_length=1, max_length=NAMESPACE_MAX_LEN)
    # The run the case was written from.
    run_id: str = Field(min_length=1, max_length=128)


class SuiteCase(BaseModel):
    # The case's id inside its suite; it stays the same across revisions.
    case_id: str = Field(pattern=r"^[a-zA-Z0-9_.:-]{1,128}$")
    # `expect`: the answer must show `expectation`. `decline`: the agent must decline.
    # `must_not_state`: the answer must not make the statement in `withdrawn`.
    kind: CaseKind
    # What the evaluation job asks the agent.
    prompt: str = Field(min_length=1, max_length=4000)
    # The expected behaviour or the rubric a grader follows; required for `expect`.
    expectation: str = Field(default="", max_length=4000)
    # The statement the answer must not make; required for `must_not_state`, and empty
    # for the other kinds.
    withdrawn: str = Field(default="", max_length=2000)
    # The runs the case was written from. The server keeps the entries a case was first
    # published with, and a read serves only those whose run the caller can read.
    origin: list[SuiteOrigin] = Field(default_factory=list, max_length=8)


class KnowledgeSuitesPublishInput(BaseModel):
    """Publish one frozen revision of a namespace's regression suite: the memory keys
    and key prefixes it covers, and the cases a change to those keys must not break."""

    org: str
    namespace: str
    # The suite's name: lower-case letters, digits, `_`, `.` and `-`, at most 64
    # characters. The audit log records it, so it must not carry an expectation.
    suite: _SuiteName
    # The revision this document was made from; 0 creates the suite. A suite that has
    # moved past it refuses the write and answers with its current revision.
    expected_revision: int = Field(ge=0, le=2**32 - 1)
    # Exact memory keys the suite covers, at most 200.
    memory_keys: list[_MemoryKey] = Field(max_length=200)
    # Prefixes of memory keys the suite covers, at most 50. Both lists empty retires the
    # suite: it then covers nothing.
    memory_key_prefixes: list[_KeyPrefix] = Field(max_length=50)
    # The whole set of cases of the new revision, at most 200.
    cases: list[SuiteCase] = Field(max_length=200)


class KnowledgeSuitesPublishOutput(BaseModel):
    # True when this call wrote a new revision.
    written: bool
    # True when the suite moved past `expected_revision` and this document differs from
    # its current one: nothing was written.
    conflict: bool = False
    # The suite's current revision after the call, which the next publish passes as
    # `expected_revision`.
    revision: int


class KnowledgeSuitesGetInput(BaseModel):
    org: str
    namespace: str
    # The suite to read, by name.
    suite: _SuiteName
    # A past revision to read; 0 (the default) reads the current one.
    revision: int = Field(default=0, ge=0, le=2**32 - 1)


class KnowledgeSuitesGetOutput(BaseModel):
    # False when the suite or the revision does not exist.
    found: bool
    # The revision read; 0 when it does not exist.
    revision: int = 0
    # The exact memory keys the revision covers.
    memory_keys: list[str] = Field(default_factory=list)
    # The prefixes of memory keys the revision covers.
    memory_key_prefixes: list[str] = Field(default_factory=list)
    # The revision's cases, sorted by id.
    cases: list[SuiteCase] = Field(default_factory=list)
    # The actor (`human:<subject>` or `process:<subject>`) that published the revision.
    written_by: str = ""
    # When the revision was published (UTC); None when it does not exist.
    written_at: datetime | None = None


class KnowledgeSuitesListInput(BaseModel):
    org: str
    namespace: str


class _SuiteHead(BaseModel):
    # The suite's name.
    suite: str
    # The suite's current revision.
    revision: int
    # The exact memory keys the current revision covers.
    memory_keys: list[str]
    # The key prefixes the current revision covers; both lists are empty for a
    # retired suite.
    memory_key_prefixes: list[str]
    # Cases of the current revision by kind.
    case_counts: dict[str, int]
    # The actor that published the current revision, and when (UTC).
    written_by: str
    written_at: datetime


class KnowledgeSuitesListOutput(BaseModel):
    # The current revision of every suite of the namespace, by name; no case text or id.
    suites: list[_SuiteHead] = Field(default_factory=list)
