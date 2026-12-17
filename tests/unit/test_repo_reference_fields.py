"""Where a repository reference is read by the one rule (`without_user_info`): every op
input field that takes one declares the wire type, so what the op stores, matches,
answers and quotes holds no user info of a URL; a bound the field declares is checked
on the value as sent; a reference over the type's cap is refused unread; and every
option of a command the server package adds to the `loom` program that takes one
declares how it is read."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from types import NoneType, UnionType
from typing import Annotated, Any, Union, get_args, get_origin

import annotated_types
import pytest
from loom import _checkout
from loom import cli as sdk_cli
from pydantic import BaseModel, TypeAdapter, ValidationError
from pydantic.fields import FieldInfo

from server.code.api.models_repos import CodeReposInput
from server.code.domain.index import remote
from server.code.domain.index.remote import REFERENCE_CHARS_MAX, without_user_info
from server.identity.api.models_skills import SkillSaveInput
from server.operations.registry import ALL_OPERATIONS
from tests.unit.test_checkout import TYPED, _repository_options
from tests.unit.test_cli_surface_snapshot import _build_parser

PLAIN = "https://ci:made-up@git.example/acme/api.git"
READ = "https://git.example/acme/api.git"
# The names a field that takes a repository reference goes by; one ending in `_repo` too.
_NAMES = {"repo", "repos", "repo_name", "document_repo", "repository", "remote", "git_remote"}

# The fields read by the rule. A new op field that takes a repository reference is
# declared with the wire type (`RepoReference` and its spellings) and added here.
TYPED_FIELDS = {
    "CheckTextIn.repo",
    "CodeCatchUpInput.repo",
    "CodeDraftDocInput.repo",
    "CodeDraftTargetsInput.repo",
    "CodeReposInput.repo",
    "CodeReposInput.repos",
    "CodeWhyInput.repo",
    "CollectionDocumentRulesSetInput.document_repo",
    "DecisionPrBlockInput.repo",
    "InstructionsPlanInput.repo",
    "InstructionsSyncInput.repo",
    "InstructionsSyncInput.repo_name",
    "KnowledgeCoveringInput.repo",
    "KnowledgeListInput.repo",
    "KnowledgeSourceAddInput.repo",
    "KnowledgeSourceUpdateInput.repo",
    "NamespaceRegisterInput.document_repo",
    "RunActiveInput.repos",
    "RunBeginInput.repo",
    "RunIntentInput.repo",
    "RunProgressInput.repo",
    "SessionBriefListInput.repo",
    "SessionBriefSaveInput.repo",
    "SkillSource.repo",
}
# The two that declare no bound of their own: the type's cap is the one they meet.
UNBOUNDED = {"CodeReposInput.repos", "SkillSource.repo"}
# A field with one of these names that is not read by the rule, and why.
_REGISTERS = "registers a remote: `parse_remote` refuses a URL with credentials and quotes none"
EXCEPTIONS = {
    "CodeRepoAddInput.repo": _REGISTERS,
    "CodeRepoRemoteBranchesInput.repo": _REGISTERS,
    "TrackerSourceNamespaceSpec.repos": "an allowlisted Org/repo, refused by pattern",
    "TrackerSourceInspectInput.repos": (
        "an allowlisted Org/repo, not checked: answered to the sender in the proposal"
    ),
    "ConversationSearchInput.repo": (
        "a repository id, compared with the id a turn was stamped with: neither stored nor answered"
    ),
}
# An option of a command the server package adds that is not read by the rule, and why.
_TRACKER = "an allowlisted owner/name, refused without its value"
UNTYPED_OPTIONS = {
    "tracker-feed configure": _TRACKER,
    "tracker-feed sync": _TRACKER,
    "tracker-feed documents": _TRACKER,
}


def _models(annotation: Any) -> Iterator[type[BaseModel]]:
    """The models an annotation holds, through `Annotated`, unions and collections."""
    origin = get_origin(annotation)
    if origin is Annotated:
        yield from _models(get_args(annotation)[0])
    elif origin in (Union, UnionType, list, tuple, set, frozenset, dict):
        for arg in get_args(annotation):
            if arg is not NoneType and arg is not Ellipsis:
                yield from _models(arg)
    elif isinstance(annotation, type) and issubclass(annotation, BaseModel):
        yield annotation


def _reference_fields() -> dict[str, Any]:
    """`Model.field` to its annotation with its metadata, for every field of an op's
    input (nested models and list items included) whose name says it takes a
    repository reference: one of `_NAMES`, or one ending in `_repo`. A field that takes
    one under another name is not seen here. The metadata carries a scalar field's
    validator, which the bare annotation has lost."""
    seen: set[type[BaseModel]] = set()
    found: dict[str, Any] = {}

    def walk(model: type[BaseModel]) -> None:
        if model in seen:
            return
        seen.add(model)
        for name, info in model.model_fields.items():
            if name in _NAMES or name.endswith("_repo"):
                found[f"{model.__name__}.{name}"] = (
                    Annotated[info.annotation, *info.metadata] if info.metadata else info.annotation
                )
            for nested in _models(info.annotation):
                walk(nested)

    for op in ALL_OPERATIONS:
        walk(op.input_model)
    return found


FIELDS = _reference_fields()


def _item(annotation: Any) -> Any:
    """The annotation of one reference: a list field's item, else the field's own."""
    bare = get_args(annotation)[0] if get_origin(annotation) is Annotated else annotation
    return get_args(bare)[0] if get_origin(bare) is list else annotation


def _bounds(annotation: Any) -> tuple[int, int | None]:
    """(min_length, max_length) one reference of the field declares; None for no maximum."""
    item = _item(annotation)
    declared = list(get_args(item)[1:]) if get_origin(item) is Annotated else []
    declared += [m for d in declared if isinstance(d, FieldInfo) for m in d.metadata]
    low = [m.min_length for m in declared if isinstance(m, annotated_types.MinLen)]
    high = [m.max_length for m in declared if isinstance(m, annotated_types.MaxLen)]
    return (low[0] if low else 0), (high[0] if high else None)


def _validate(annotation: Any, value: str) -> Any:
    """`value` as the field reads it; a list field takes it as its one item."""
    is_list = _item(annotation) is not annotation
    read = TypeAdapter(annotation).validate_python([value] if is_list else value)
    return read[0] if is_list else read


def test_every_op_field_that_takes_a_repository_reference_reads_it_by_the_one_rule() -> None:
    """Fails when an op input field named `repo`, `repos`, `repo_name`, `document_repo`,
    `repository`, `remote`, `git_remote` or `*_repo` reads a URL with its user info and
    is not listed in EXCEPTIONS with its reason, when the fields read by the rule are
    not the ones listed in TYPED_FIELDS, or when a listed exception no longer exists."""
    read = {name: _validate(annotation, PLAIN) for name, annotation in FIELDS.items()}
    unread = sorted(name for name, value in read.items() if value != READ)
    assert unread == sorted(EXCEPTIONS)
    assert set(FIELDS) - set(EXCEPTIONS) == TYPED_FIELDS


@pytest.mark.parametrize("name", sorted(TYPED_FIELDS))
def test_a_field_reads_every_form_of_the_table(name: str) -> None:
    """Fails when a typed field reads a form of the table otherwise than the rule does.
    A row the field's own bound refuses (the empty value where one character is the
    minimum) is left out."""
    annotation = FIELDS[name]
    low, high = _bounds(annotation)
    rows = [(typed, read) for typed, read in TYPED if low <= len(typed) <= (high or len(typed))]
    assert len(rows) >= len(TYPED) - 1
    assert [_validate(annotation, typed) for typed, _ in rows] == [read for _, read in rows]


@pytest.mark.parametrize("name", sorted(TYPED_FIELDS - UNBOUNDED))
def test_a_declared_bound_is_checked_on_the_value_as_sent(name: str) -> None:
    """Fails when a URL one character over the bound its field declares is accepted
    because the value read is within it, when the refusal is of another type than a
    string over its bound, or when the refusal as the transport writes it holds a part
    of the value."""
    annotation = FIELDS[name]
    _, high = _bounds(annotation)
    assert high is not None
    head, tail = "https://ci:", "@git.example/acme/api.git"
    url = head + "made-up" * high
    url = url[: high + 1 - len(tail)] + tail
    assert len(url) == high + 1 and len(without_user_info(url)) <= high
    with pytest.raises(ValidationError) as refused:
        _validate(annotation, url)
    assert [e["type"] for e in refused.value.errors()] == ["string_too_long"]
    written = refused.value.json(include_input=False)
    assert f"at most {high} characters" in written
    assert "made-up" not in written and "git.example" not in written


def test_the_two_fields_without_a_bound_are_the_ones_that_declare_none() -> None:
    """Fails when a field listed as declaring no bound declares one, which the bound
    case above would then not hold."""
    assert {name for name in TYPED_FIELDS if _bounds(FIELDS[name])[1] is None} == UNBOUNDED


def test_a_reference_over_the_cap_is_refused_before_it_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a `source.repo` of `skill.save` or a `repos` entry of `code.repos`
    over the cap reaches the rule, is accepted, or is refused with a text that holds a
    part of the value; a reference of exactly the cap is read."""
    calls: list[int] = []

    def counted(value: str) -> str:
        calls.append(len(value))
        return without_user_info(value)

    monkeypatch.setattr(remote, "without_user_info", counted)
    over = "https://ci:" + "made-up" * REFERENCE_CHARS_MAX
    over = over[: REFERENCE_CHARS_MAX + 1 - len("@git.example/a/b")] + "@git.example/a/b"
    assert len(over) == REFERENCE_CHARS_MAX + 1
    sends = [
        (SkillSaveInput, {"org": "o", "namespace": "n", "files": [], "source": {"repo": over}}),
        (CodeReposInput, {"repos": [over]}),
    ]
    for model, body in sends:
        with pytest.raises(ValidationError) as refused:
            model.model_validate(body)
        (error,) = refused.value.errors()
        assert error["type"] == "value_error"
        written = refused.value.json(include_input=False)
        assert f"a repository reference is at most {REFERENCE_CHARS_MAX} characters" in written
        assert "made-up" not in written and "git.example" not in written
    assert calls == []
    at_cap = over.replace("made-up", "made-u", 1)
    assert len(at_cap) == REFERENCE_CHARS_MAX
    assert CodeReposInput.model_validate({"repos": [at_cap]}).repos == ["https://git.example/a/b"]
    assert calls == [REFERENCE_CHARS_MAX]


def test_every_server_command_option_that_takes_a_repository_reference_declares_how_it_is_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when an option named `--repo`, or whose name ends in `-repo`, of a command
    the server package adds to the `loom` program is neither declared with the server's
    `without_user_info` as its `type` nor listed in UNTYPED_OPTIONS with its reason, or
    when an option of a command the SDK package serves is not read by the SDK's rule.
    The SDK's own commands are held by tests/unit/test_checkout.py."""
    sdk = {command for command, _ in _repository_options(sdk_cli.build_parser())}
    options = list(_repository_options(_build_parser(monkeypatch, tmp_path)))
    assert sdk <= {command for command, _ in options}
    read = _checkout.without_user_info
    assert [c for c, o in options if c in sdk and o.type is not read] == []
    added = sorted(((c, o.type) for c, o in options if c not in sdk), key=lambda pair: pair[0])
    expected = [("decisions extract", without_user_info), *((c, None) for c in UNTYPED_OPTIONS)]
    assert added == sorted(expected, key=lambda pair: pair[0])
