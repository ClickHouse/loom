"""bench/judge_configs.py: every judge is registered, its pinned fingerprint is current, and
every input it names moves that fingerprint.

A judge input changed without a new pin fails `test_the_pinned_file_is_current`; a bench
module that starts to grade with a model without a registry entry fails
`test_every_module_that_names_a_judge_is_classified`."""

from __future__ import annotations

import dataclasses
import importlib
import json
import re
import symtable
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from bench import judge_configs as jc

BENCH = jc.ROOT / "bench"
# Wide on purpose: a false hit costs one NOT_A_JUDGE line with its reason.
JUDGE_NAME = re.compile(r"(^|_)judge(_|$|d)", re.IGNORECASE)
JUDGE_OPTION = re.compile(r"""["']--judge(-model)?["']""")


def _names_a_judge(path: Path) -> bool:
    """The module binds a module-level name like a judge's, or takes a judge option."""
    source = path.read_text(encoding="utf-8")
    if JUDGE_OPTION.search(source):
        return True
    table = symtable.symtable(source, str(path), "exec")
    return any(
        JUDGE_NAME.search(s.get_name())
        for s in table.get_symbols()
        if s.is_assigned() or s.is_imported() or s.is_namespace()
    )


def test_the_pinned_file_is_current() -> None:
    stored = json.loads(jc.PINNED_PATH.read_text())
    lines = jc.differences(jc.pinned(), stored)
    assert not lines, (
        "a judge input changed without a new fingerprint:\n"
        + "\n".join(lines)
        + f"\nif the change is intended, run {jc.WRITE_COMMAND}"
    )


def test_every_module_that_names_a_judge_is_classified() -> None:
    found = {
        f"bench.{p.stem}"
        for p in BENCH.glob("*.py")
        if not p.name.startswith("test_") and _names_a_judge(p)
    }
    registered = {spec.module for spec in jc.REGISTRY.values()}
    assert not registered & set(jc.NOT_A_JUDGE)
    assert sorted(found - registered - set(jc.NOT_A_JUDGE)) == [], (
        "a bench module names a judge: add its JudgeSpec to REGISTRY, or its reason to "
        "NOT_A_JUDGE, in bench/judge_configs.py"
    )
    for module in sorted(registered | set(jc.NOT_A_JUDGE)):
        assert (BENCH / f"{module.removeprefix('bench.')}.py").is_file(), module
    assert all(jc.NOT_A_JUDGE.values())
    assert jc.ONLINE_JUDGE not in jc.REGISTRY


def test_the_scan_sees_each_way_a_module_names_a_judge(tmp_path: Path) -> None:
    cases = {
        "constant.py": "_JUDGE_PROMPT = 'grade'\n",
        "imported.py": "from bench.longmemeval import _llm_judge\n",
        "function.py": "async def _judge(reply):\n    return reply\n",
        "option.py": "ap.add_argument('--judge-model', default='')\n",
        "fallback.py": "try:\n    from a import JUDGED\nexcept ImportError:\n    JUDGED = ()\n",
        "unrelated.py": "def judgement():\n    local_judge = 1\n    return local_judge\n",
    }
    for name, source in cases.items():
        (tmp_path / name).write_text(source)
    assert {n for n in cases if _names_a_judge(tmp_path / n)} == set(cases) - {"unrelated.py"}


def _constants() -> list[tuple[str, str, type]]:
    return [
        (name, const, kind)
        for name, spec in sorted(jc.REGISTRY.items())
        for const, kind in (
            *((n, str) for n in (*spec.models, *spec.prompts)),
            *((n, int) for _, n in spec.budgets),
        )
    ]


@pytest.mark.parametrize(("name", "const", "kind"), _constants(), ids=lambda x: str(x))
def test_each_named_constant_moves_the_fingerprint(
    monkeypatch: pytest.MonkeyPatch, name: str, const: str, kind: type
) -> None:
    module = importlib.import_module(jc.REGISTRY[name].module)
    before = jc.fingerprint_of(name)
    value = getattr(module, const)
    changed = value + " x" if kind is str else value + 1
    assert type(value) is kind
    monkeypatch.setattr(module, const, changed)
    assert jc.fingerprint_of(name) != before


def _variant_20() -> Callable[..., Any]:
    def judge(reply: str) -> dict[str, Any]:
        return {"reply": reply.strip(), "max_tokens": 20}

    return judge


def _variant_20_commented() -> Callable[..., Any]:
    def judge(reply: str) -> dict[str, Any]:
        # A comment says why; it is not what the judge does.
        return {"reply": reply.strip(), "max_tokens": 20}  # nor is this one

    return judge


def _variant_20_documented() -> Callable[..., Any]:
    def judge(reply: str) -> dict[str, Any]:
        """A docstring is not what the judge does either."""
        return {"reply": reply.strip(), "max_tokens": 20}

    return judge


def _variant_21() -> Callable[..., Any]:
    def judge(reply: str) -> dict[str, Any]:
        return {"reply": reply.strip(), "max_tokens": 21}

    return judge


def _functions() -> list[tuple[str, str]]:
    return [
        (name, fn)
        for name, spec in sorted(jc.REGISTRY.items())
        for fn in (*spec.prompt_functions, *spec.scoring)
    ]


@pytest.mark.parametrize(("name", "fn"), _functions(), ids=lambda x: str(x))
def test_each_named_function_counts_by_its_logic(
    monkeypatch: pytest.MonkeyPatch, name: str, fn: str
) -> None:
    module = importlib.import_module(jc.REGISTRY[name].module)
    before = jc.fingerprint_of(name)
    monkeypatch.setattr(module, fn, _variant_20())
    replaced = jc.fingerprint_of(name)
    assert replaced != before
    for same in (_variant_20_commented(), _variant_20_documented()):
        monkeypatch.setattr(module, fn, same)
        assert jc.fingerprint_of(name) == replaced
    monkeypatch.setattr(module, fn, _variant_21())
    assert jc.fingerprint_of(name) != replaced


def test_a_rubric_byte_moves_the_fingerprint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rubric_specs = {n: s for n, s in jc.REGISTRY.items() if s.rubric_files}
    assert rubric_specs
    for name, spec in rubric_specs.items():
        before = jc.fingerprint_of(name)
        copies = []
        for i, rel in enumerate(spec.rubric_files):
            copy = tmp_path / f"{name}-{i}.md"
            copy.write_bytes((jc.ROOT / rel).read_bytes())
            copies.append(copy)
        swapped = dataclasses.replace(spec, rubric_files=tuple(map(str, copies)))
        monkeypatch.setitem(jc.REGISTRY, name, swapped)
        assert jc.fingerprint_of(name) == before
        copies[0].write_bytes(copies[0].read_bytes() + b" ")
        assert jc.fingerprint_of(name) != before


@pytest.mark.parametrize("name", jc.names())
def test_a_run_model_replaces_the_pinned_one(name: str) -> None:
    pinned = jc.config_of(name)
    run = jc.config_of(name, models=("other-model",))
    assert run.models == ("other-model",)
    assert dataclasses.replace(run, models=pinned.models) == pinned
    assert jc.fingerprint_of(name, models=("other-model",)) != jc.fingerprint_of(name)


def test_unknown_judges_and_misnamed_inputs_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="no registered judge"):
        jc.config_of("no_such_judge")
    with pytest.raises(ValueError, match="one model"):
        jc.config_of(jc.ONLINE_JUDGE, models=("a", "b"))
    spec = jc.REGISTRY["longmemeval"]
    monkeypatch.setitem(jc.REGISTRY, "longmemeval", dataclasses.replace(spec, prompts=("nope",)))
    with pytest.raises(ValueError, match="nope"):
        jc.config_of("longmemeval")
    bad_budget = dataclasses.replace(spec, budgets=(("attempts", "_OFFICIAL_JUDGE_MODEL"),))
    monkeypatch.setitem(jc.REGISTRY, "longmemeval", bad_budget)
    with pytest.raises(ValueError, match="not of type int"):
        jc.config_of("longmemeval")
    bad_function = dataclasses.replace(spec, scoring=("_JUDGE_ATTEMPTS",))
    monkeypatch.setitem(jc.REGISTRY, "longmemeval", bad_function)
    with pytest.raises(ValueError, match="not a function"):
        jc.config_of("longmemeval")


def test_check_and_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert jc.main([]) == 0
    assert "judge fingerprints match" in capsys.readouterr().out
    copy = tmp_path / "judge_fingerprints.json"
    monkeypatch.setattr(jc, "PINNED_PATH", copy)
    stale = jc.pinned()
    stale["judges"]["locomo_qa"]["fingerprint"] = "jf1:" + "0" * 32
    del stale["judges"]["perltqa"]
    copy.write_text(json.dumps(stale))
    assert jc.main(["--check"]) == 1
    out = capsys.readouterr().out
    assert f"locomo_qa: pinned jf1:{'0' * 32}" in out
    assert "perltqa: not pinned" in out
    assert jc.WRITE_COMMAND in out
    assert jc.main(["--write"]) == 0
    assert copy.read_text() == json.dumps(jc.pinned(), indent=2, sort_keys=True) + "\n"
    assert jc.main(["--check"]) == 0
