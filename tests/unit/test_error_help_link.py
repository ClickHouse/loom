"""Every coded HTTP error names its entry in the error catalogue in a `Link` header."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from server.core.errors import PreconditionFailedError, error_help_link, register_exception_handler


def _client() -> TestClient:
    app = FastAPI()
    register_exception_handler(app)

    @app.get("/typed")
    def typed() -> None:
        raise PreconditionFailedError("stale")

    @app.get("/coded")
    def coded() -> None:
        raise HTTPException(
            status_code=422, detail={"code": "BLACKLISTED", "message": "m"}, headers={"X-A": "1"}
        )

    @app.get("/plain")
    def plain() -> None:
        raise HTTPException(status_code=404, detail="no such thing")

    return TestClient(app)


def test_a_typed_error_links_its_catalogue_entry() -> None:
    r = _client().get("/typed")
    assert r.status_code == 409
    assert r.headers["link"] == error_help_link("PRECONDITION_FAILED")
    assert r.json()["detail"]["code"] == "PRECONDITION_FAILED"


def test_a_coded_http_exception_keeps_its_headers_and_gains_the_link() -> None:
    r = _client().get("/coded")
    assert r.headers["link"].endswith('errors.md#blacklisted>; rel="help"')
    assert r.headers["x-a"] == "1"


def test_an_error_without_a_code_has_no_link() -> None:
    assert "link" not in _client().get("/plain").headers


def test_every_linked_code_has_a_catalogue_heading() -> None:
    from scripts.codegen import docs_reference as gen

    page = (gen.REFERENCE / "errors.md").read_text(encoding="utf-8")
    for code in ("PRECONDITION_FAILED", "BLACKLISTED", "PINNED_CONFLICT", "RATE_LIMITED"):
        assert f"#### `{code}`" in page, code


def test_a_code_passed_to_a_helper_by_position_is_collected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A handler that raises through `_conflict("X", message)` writes no `"code"` entry
    of its own, and its error links to the catalogue all the same: through a helper its
    module imports, under another name too, or defines, whether the parameter is `code`
    or `error_code` and whatever comes before it, and although the helper's module is
    read after the caller's. A module's own function counts before an import of its
    name, and an import that names no such helper leaves an earlier one in place. A
    string in that position of a call the module cannot name as such a helper is no
    code."""
    from scripts.codegen import docs_reference as gen

    plane = tmp_path / "server" / "plane"
    plane.mkdir(parents=True)
    (plane / "refusals.py").write_text(
        "def _conflict(code, message):\n"
        "    return {'code': code, 'message': message}\n"
        "\n"
        "\n"
        "async def _refuse(status, code, message):\n"
        "    return _conflict(code, message)\n"
        "\n"
        "\n"
        "def _late(row, /, error_code, message):\n"
        "    return _conflict(error_code, message)\n"
        "\n"
        "\n"
        "def held(row):\n"
        "    return _conflict('ROW_HELD', 'another caller holds the row')\n",
        encoding="utf-8",
    )
    (plane / "handlers.py").write_text(
        "from server.plane.refusals import _conflict, _late\n"
        "from server.plane.refusals import _refuse as refuse\n"
        "\n"
        "\n"
        "async def move(row, text):\n"
        "    if row is None:\n"
        "        raise _conflict('ROW_TAKEN', 'another caller holds the row')\n"
        "    if text.find('NOT_A_CODE') < 0:\n"
        "        raise await refuse(409, 'ROW_MOVED', 'the row moved')\n"
        "    if text:\n"
        "        raise _late(row, 'ROW_LATE', 'the row came late')\n"
        "    return _unknown('SOME_WORD', 'ROW_ELSEWHERE')\n"
        "\n"
        "\n"
        "def other():\n"
        "    from elsewhere import _late\n",
        encoding="utf-8",
    )
    (plane / "own.py").write_text(
        "from server.plane.refusals import _conflict\n"
        "\n"
        "\n"
        "def _conflict(message, code):\n"
        "    return {'code': code, 'message': message}\n"
        "\n"
        "\n"
        "def gone(row):\n"
        "    return _conflict('NOT_THIS', 'ROW_GONE')\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(gen, "ROOT", tmp_path)
    assert gen._code_literals() == {
        "ROW_HELD": {"server/plane/refusals.py"},
        "ROW_GONE": {"server/plane/own.py"},
        "ROW_TAKEN": {"server/plane/handlers.py"},
        "ROW_MOVED": {"server/plane/handlers.py"},
        "ROW_LATE": {"server/plane/handlers.py"},
    }


def test_a_code_named_by_a_module_constant_is_collected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A module that answers `"code": UNKNOWN_ROW` names its code through a constant: its
    own or one it imports, under another name too, in a dict entry or a keyword, and
    although the constant's module is read after it. A name bound to a number or to a
    string that is no code, a name bound only inside a function and a parameter name
    none, and neither does the operator CLI, whose codes are printed and not answered."""
    from scripts.codegen import docs_reference as gen

    plane = tmp_path / "server" / "plane"
    plane.mkdir(parents=True)
    (plane / "answers.py").write_text(
        "from server.plane.words import LIMIT, RETRYING, UNKNOWN_ROW\n"
        "from server.plane.words import ROW_SHUT as SHUT\n"
        "\n"
        "ROW_OWN = 'ROW_OWN'\n"
        "\n"
        "\n"
        "def miss(row, emit):\n"
        "    emit(row, error_code=UNKNOWN_ROW)\n"
        "    return {'code': SHUT, 'limit': LIMIT}\n"
        "\n"
        "\n"
        "def own(row, code):\n"
        "    ROW_INNER = 'ROW_INNER'\n"
        "    return [{'code': ROW_OWN}, {'code': ROW_INNER}, {'code': code}, {'code': LIMIT}]\n"
        "\n"
        "\n"
        "def state(row):\n"
        "    return {'code': RETRYING}\n",
        encoding="utf-8",
    )
    (plane / "words.py").write_text(
        "from typing import Final\n"
        "\n"
        "UNKNOWN_ROW = 'UNKNOWN_ROW'\n"
        "ROW_SHUT: Final = 'ROW_SHUT'\n"
        "ROW_UNUSED = 'ROW_UNUSED'\n"
        "RETRYING = 'retrying'\n"
        "LIMIT = 30\n",
        encoding="utf-8",
    )
    (tmp_path / "server" / "cli").mkdir()
    (tmp_path / "server" / "cli" / "each.py").write_text(
        "READ_HALF = 'READ_HALF'\n"
        "\n"
        "\n"
        "def outcome(row):\n"
        "    row.update(code=READ_HALF)\n"
        "    return {'code': 'ROW_PRINTED'}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(gen, "ROOT", tmp_path)
    assert gen._code_literals() == {
        "UNKNOWN_ROW": {"server/plane/answers.py"},
        "ROW_SHUT": {"server/plane/answers.py"},
        "ROW_OWN": {"server/plane/answers.py"},
    }


def test_no_catalogue_line_holds_half_a_code_span() -> None:
    """Fails when an entry's shortened description ends inside a code span: the backtick
    left alone pairs with the next one, and the page after it reads as code."""
    from scripts.codegen import docs_reference as gen

    odd = [line for line in gen.render_errors().splitlines() if line.count("`") % 2]
    assert odd == []
