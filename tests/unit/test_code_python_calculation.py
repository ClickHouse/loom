"""A method can return or store the result of a short same-class call."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from server.code.domain.units import budget_units, estimate_unit_tokens
from server.settings import settings
from tests.unit.test_code_search_called_helpers import _find, _Packets, _row

_QUERY = (
    "I have a Queue q and call q.put(12). What exact value is stored in q.key? "
    "How many times does this call invoke q.log()?"
)
_STORE = "        self.key = self.encode(value)\n"
_PUT = "    def put(self, value):\n" + _STORE + "        self.log()\n"
_ENCODE = "    @staticmethod\n    def encode(value):\n        return str(value).zfill(4)\n"
_LOG = "    def log(self):\n        print(self.key)\n"


@pytest.fixture(autouse=True)
def _signals(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "code_fusion_signals", True)


def _store(body: str = _PUT, helper: str = _ENCODE) -> _Packets:
    repo = _Packets()
    path = "lib/queue.py"
    repo.root = _row("lib.queue::Queue::put", 10, body, path)
    repo.defs = [
        repo.root,
        _row("lib.queue::Queue::encode", 20, helper, path),
        _row("lib.queue::Queue::log", 30, _LOG, path),
    ]
    repo.calls = [(0, 1, 11), (0, 2, 12)]
    repo.leaders = [repo.root, repo.defs[2], *repo.rows]
    repo.symbols_named = AsyncMock(return_value=[])
    return repo


async def test_store_keeps_the_source_of_the_value_and_the_named_side_effect() -> None:
    repo = _store()
    result = await _find(repo, _QUERY)
    assert result.units[0].symbol == repo.root["scope"]
    log = next(i for i, u in enumerate(result.units) if u.symbol == repo.defs[2]["scope"])
    helper = result.units[log + 1]
    assert result.units == result.pool[:5]
    assert len({u.unit_id for u in result.pool}) == len(result.pool) == 7
    assert helper.via == "connectivity"
    assert "zfill" in helper.body
    assert repo.reads == [repo.root["scope"]]
    assert repo.blob_reads == [repo.root["path"]]
    cards, _ = budget_units(result.units, 0, bodies="none")
    group = {0, log, log + 1}
    limit = sum(
        estimate_unit_tokens(result.units[i] if i in group else card)
        for i, card in enumerate(cards)
    )
    limited = await _find(_store(), _QUERY, bodies="auto", token_budget=limit)
    assert all(limited.units[i] == result.units[i] for i in group)
    assert limited.pool == result.pool
    assert limited.tokens_returned <= limit
    shorter = await _find(_store(), _QUERY, top_k=log + 1)
    assert shorter.units == result.pool[: log + 1]


@pytest.mark.parametrize(
    "stmt",
    [
        "return self.encode(value)",
        "key = self.encode(value)\n        return key",
        "row = self.encode(value)\n        self.key = row['id']",
        "row = self.encode(value)\n        return row.identifier",
        "parts = [value]\n        parts[0] = self.encode(parts[0])\n        self.key = ''.join(parts)",
        "value['id'] = self.encode(value)\n        self.key = value['id']",
        "i = 0\n        value[i] = self.encode(value)\n        return value[i]",
        "for i in value.keys():\n            value[i] = self.encode(value[i])\n"
        "        self.key = ''.join(value[i] for i in value.keys())",
        "if value:\n            value[0] = self.encode(value)\n"
        "        else:\n            value[0] = 'x'\n        self.key = value[0]",
    ],
)
async def test_one_short_instance_calculation_can_contribute_a_result(stmt: str) -> None:
    repo = _store(
        _PUT.replace(_STORE.strip(), stmt),
        _ENCODE.replace("    @staticmethod\n", "").replace("encode(value)", "encode(self, value)"),
    )
    line = 11 + stmt.partition("self.encode")[0].count("\n")
    repo.calls = [(0, 1, line), (0, 2, 12 + stmt.count("\n"))]
    result = await _find(repo, "I have a Queue q. What does q.put(12) return?")
    assert result.units[1].symbol == repo.defs[1]["scope"]


@pytest.mark.parametrize(
    "query",
    [
        "What methods call q.put(12) in Queue?",
        "Where is Queue.put(12) defined?",
        "Which callers use Queue.put(12)?",
        "Which tests invoke Queue.put(12)?",
        "What does q.put(12) return?",
        "What does Other.put(12) in Queue return?",
        _QUERY.replace("q.log", "other.log"),
        _QUERY.replace("q.log", "q.close"),
        _QUERY.replace("q.put", "q.other.put"),
        _QUERY.replace("q.put(12)", "q.put(q.make())"),
        _QUERY.replace("Queue q", "Queue x"),
        _QUERY.replace("I have", "Which objects have"),
    ],
)
async def test_unrelated_or_ambiguous_queries_skip_graph_reads(query: str) -> None:
    repo = _store()
    result = await _find(repo, query)
    assert not repo.reads
    assert not any(u.via == "connectivity" for u in result.pool)


@pytest.mark.parametrize(
    "replacement",
    [
        "self.encode(value)",
        "self.key = other.encode(value)",
        "self.key = self.put(value)",
        "self.key = self.encode(value)\n        self.other = self.convert(value)",
        "self.encode = other\n        self.key = self.encode(value)",
        "self = other\n        self.key = self.encode(value)",
        "def inner():\n            return self.encode(value)",
        "value = self.encode(value)\n        self.key = 3",
        "self.key = self.encode(value)\n        self.key = 3",
        "self.key = self.encode(value)\n        self.key = self.backup = 3",
        "self.key = self.encode(value)\n        self.key, self.done = 3, True",
        "self.key = self.encode(value)\n        self.key: int = 3",
        "self.key = self.encode(value)\n        del self.key",
        "self.key = self.encode(value)\n        self.key *= 0",
        "key = self.encode(value)\n        key = 3\n        self.key = key",
        "row = self.encode(value)\n        row['id'] = 'public'\n        self.key = row['id']",
        "row = self.encode(value)\n        row.clear()\n        self.key = row.get('id', 0)",
        "row = self.encode(value)\n        row.clear()\n        self.key = row",
        "row = self.encode(value)\n        row.identifier = 3\n        return row.identifier",
        "row = self.encode(value)\n        normalize(row)\n        return row",
        "row = self.encode(value)\n        hidden = row\n        hidden.clear()\n        return row",
        "row = self.encode(value)\n        self.key = row.clear()",
        "self.key = value[0]\n        value[0] = self.encode(value[0])",
        "obj = {'id': value}\n        obj['debug'] = self.encode(value)\n"
        "        self.key = obj['id']",
        "value[0] = self.encode(value)\n        value[0] = 'x'\n        self.key = ''.join(value)",
        "value[0] = self.encode(value)\n        value.clear()\n        self.key = ''.join(value)",
        "value[0] = self.encode(value)\n        value.reverse()\n        self.key = value[0]",
        "row = {}\n        row['id'] = self.encode(value)\n        self.key = ''.join(row)",
        "row = {}\n        row['id'] = self.encode(value)\n        public = row\n"
        "        public['id'] = 'redacted'\n        self.key = row['id']",
        "row = {}\n        row['id'] = self.encode(value)\n"
        "        rewrite(row)\n        self.key = row['id']",
        "row = {}\n        public = row\n        row['id'] = self.encode(value)\n"
        "        public['id'] = 'redacted'\n        self.key = row['id']",
        "row = {}\n        public = row\n        row['id'] = self.encode(value)\n"
        "        self.key = row['id']",
        "row = {'id': 'public'}\n        if value < 0:\n            row['id'] = self.encode(value)\n"
        "        else:\n            self.key = row['id']",
        "row = {'id': 'public'}\n        if value < 0:\n            row['id'] = self.encode(value)\n"
        "            return\n        self.key = row['id']",
        "if value < 0:\n            row = self.encode(value)\n"
        "            return\n        self.key = row",
        "value[0] = self.encode(value)\n        self.key = len(value)",
        "i = 0\n        value[i] = self.encode(value)\n        i += 1\n        return value[i]",
        "i = 0\n        value[i] = self.encode(value)\n        i = 1\n        self.key = value[i]",
        "i = 0\n        value[i] = self.encode(value)\n"
        "        self.key = ''.join(value[i] for i in other.keys())",
    ],
)
async def test_a_discarded_or_uncertain_result_never_starts_a_walk(replacement: str) -> None:
    repo = _store(_PUT.replace(_STORE.strip(), replacement))
    await _find(repo, _QUERY)
    assert not repo.reads


@pytest.mark.parametrize(
    "case",
    ["replaced", "shadow", "class", "dynamic", "decorated", "line", "tier", "stale", "timeout"],
)
async def test_an_unverified_calculation_preserves_the_page(case: str) -> None:
    repo = _store()
    if case == "replaced":
        repo.suffix = "Queue.encode = other\n"
    elif case == "shadow":
        repo.suffix = "    staticmethod = decorator\n"
    elif case == "class":
        repo = _store(helper=_ENCODE.replace("staticmethod", "classmethod"))
    elif case == "dynamic":
        repo.suffix = "    def __getattribute__(self, name): return other\n"
    elif case == "decorated":
        repo = _store(helper=_ENCODE.replace("staticmethod", "cache"))
    elif case == "line":
        repo.calls = [(0, 1, 12)]
    elif case == "tier":
        repo.calls = [(0, 1, 11), (0, 1, 11)]
    elif case == "stale":
        repo.function_chunk_starts = AsyncMock(return_value={})
    else:
        repo.edges_for_symbols = AsyncMock(side_effect=TimeoutError)
    result = await _find(repo, _QUERY)
    assert result.units[0].symbol == repo.root["scope"]
    assert not any(u.via == "connectivity" for u in result.pool)
