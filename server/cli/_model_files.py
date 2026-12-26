"""The JSON files a CLI command writes for the operator and reads back, such as a soak
record or a restore drill's report: a model that refuses a field it does not name, and the
read of one file into it."""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


def read_model[M: BaseModel](path: Path, model: type[M], what: str) -> M:
    """The `model` at `path`; ValueError naming why it is not one, `what` naming the file's
    kind (`not a <what>: <field>: <why>`)."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        raise ValueError(f"cannot read it: {e.strerror or e}") from None
    try:
        return model.model_validate_json(text)
    except ValidationError as e:
        first = e.errors()[0]
        where = ".".join(map(str, first["loc"]))
        raise ValueError(f"not a {what}: {where + ': ' if where else ''}{first['msg']}") from None
