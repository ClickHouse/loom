"""File reads for the implementation excerpts in code.ask."""

from __future__ import annotations

from typing import Any, cast

from server.code.app.answers import _expand_mechanism
from server.code.domain.units import CodeUnit
from server.code.store.index import CodeRepo
from server.observability import degradations


class _Files:
    def __init__(self, paths: list[str]) -> None:
        self.reads: list[tuple[str, str, str, str]] = []
        self.symbols: list[dict[str, Any]] = []
        self.rows: dict[str, list[dict[str, Any]]] = {}
        for i, path in enumerate(paths):
            name = f"parse_payload_{i}"
            symbol = dict(
                path=path,
                name=name,
                qualified_name=f"module::{name}",
                start_line=10 * i + 1,
                end_line=10 * i + 3,
            )
            self.symbols.append(symbol)
            self.rows.setdefault(path, []).append(
                dict(
                    scope=symbol["qualified_name"],
                    start_line=symbol["start_line"],
                    end_line=symbol["end_line"],
                    chunk_id=str(i),
                    content=f"body {i}",
                )
            )

    async def functions_for_paths(
        self, org: str, ns: str, paths: list[str]
    ) -> list[dict[str, Any]]:
        assert paths == list(self.rows)
        return self.symbols

    async def live_chunks_for_path(
        self, org: str, ns: str, path: str, model: str
    ) -> list[dict[str, Any]]:
        self.reads.append((org, ns, path, model))
        return self.rows[path]

    async def expand(self) -> list[CodeUnit]:
        return await _expand_mechanism(
            cast(CodeRepo, self),
            "org",
            "code-one",
            "How do we parse payload data?",
            [CodeUnit(path=p, unit_id=p) for p in self.rows],
            "local",
        )


async def test_interleaved_files_are_read_once_in_the_order_first_needed() -> None:
    files = _Files(["a.py", "b.py", "a.py", "b.py", "unused.py"])
    units = await files.expand()
    assert [u.body for u in units] == ["body 0", "body 1", "body 2", "body 3"]
    assert files.reads == [
        ("org", "code-one", "a.py", "local"),
        ("org", "code-one", "b.py", "local"),
    ]


async def test_a_miss_and_a_duplicate_keep_the_first_match_rule() -> None:
    files = _Files(["a.py", "b.py", "a.py", "a.py", "a.py"])
    rows = files.rows["a.py"]
    rows.pop(0)
    # An earlier enclosing row wins even with an exact name later. A second
    # candidate in this row must not emit the same chunk again.
    rows.insert(
        0, dict(scope="module", start_line=21, end_line=33, chunk_id="whole", content="enclosing")
    )
    units = await files.expand()
    assert [u.body for u in units] == ["body 1", "enclosing", "body 4"]
    assert [r[2] for r in files.reads] == ["a.py", "b.py"]


async def test_a_second_request_sees_a_changed_file() -> None:
    files = _Files(["a.py", "a.py"])
    before = await files.expand()
    files.rows["a.py"][1]["content"] = "edited"
    after = await files.expand()
    assert before[1].body == "body 1" and after[1].body == "edited"
    assert len(files.reads) == 2


async def test_a_failed_read_still_marks_the_answer_incomplete() -> None:
    class Unavailable(_Files):
        async def live_chunks_for_path(
            self, org: str, ns: str, path: str, model: str
        ) -> list[dict[str, Any]]:
            if path == "b.py":
                raise ConnectionError("file read failed")
            return await super().live_chunks_for_path(org, ns, path, model)

    with degradations.scoped():
        assert await Unavailable(["a.py", "a.py", "b.py"]).expand() == []
        assert degradations.current()
