"""Every judge's configuration, and its fingerprint pinned in a fixture.

A judged score is a measurement, and the judge is part of the instrument. This registry
names the inputs of every bench harness that grades with a model (its pinned models, its
prompt text, its rubric files, its budgets and the functions that call it and read its
reply) and of the server's online answer judge (its package data and its budgets). A
change to any of them changes the judge's fingerprint, and the test of the pinned file,
bench/fixtures/judge_fingerprints.json, fails until the file is rewritten, so no judge
changes unnoticed.

    PYTHONPATH=$PWD .venv/bin/python bench/judge_configs.py --check   # the default
    PYTHONPATH=$PWD .venv/bin/python bench/judge_configs.py --write

A function counts by its logic tokens: a comment or a docstring does not change the
fingerprint, an inline literal (a max_tokens, a label word) does. A harness keeps its
prompt text in constants or files, its budgets in int constants, and its pinned judge
model in a literal constant, so the pin never depends on the shell that computes it.
"""

from __future__ import annotations

import argparse
import importlib
import inspect
import json
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from textwrap import dedent
from types import ModuleType
from typing import Any, Final

from server.assistant.app import answer_judge
from server.code.domain.extract.extractor_stamp import logic_tokens
from server.observability.judge_trust import JudgeConfig, file_digest, fingerprint, text_digest
from server.settings.catalog import LLM_MAX_TOKENS, AssistantSettings

ROOT: Final = Path(__file__).resolve().parents[1]
PINNED_PATH: Final = ROOT / "bench" / "fixtures" / "judge_fingerprints.json"
WRITE_COMMAND: Final = "PYTHONPATH=$PWD .venv/bin/python bench/judge_configs.py --write"
PINNED_VERSION: Final = 1
# The server's online answer judge. Its model is a deployment setting, so its pin holds
# this placeholder model and fixes every other input at the catalogue's defaults.
ONLINE_JUDGE: Final = "online_answer_judge"
PLACEHOLDER_MODEL: Final = "-"


@dataclass(frozen=True, slots=True)
class JudgeSpec:
    """Where a harness keeps its judge's inputs: names of module-level objects of
    `module`, except `rubric_files`."""

    module: str  # "bench.locomo_qa"
    models: tuple[str, ...] = ()  # str constants holding the pinned models, in tier order
    prompts: tuple[str, ...] = ()  # str constants holding prompt or template text
    prompt_functions: tuple[str, ...] = ()  # functions that build the prompt text
    rubric_files: tuple[str, ...] = ()  # repo-relative files the judge reads
    budgets: tuple[tuple[str, str], ...] = ()  # (budget name, int constant)
    scoring: tuple[str, ...] = ()  # functions that call the judge and read its reply


# A harness whose judge model is chosen per run pins no model: its run's fingerprint is
# `fingerprint_of(name, models=(<the run's judge model>,))`.
REGISTRY: Final[dict[str, JudgeSpec]] = {
    "agent_work_judge": JudgeSpec(
        "bench.agent_work_judge",
        prompts=("JUDGE_SYSTEM",),
        prompt_functions=("judge_prompt",),
        scoring=("judge_rows", "parse_verdict", "answer_score"),
    ),
    "beam": JudgeSpec(
        "bench.beam",
        models=("_PINNED_JUDGE",),
        prompts=("UNIFIED_JUDGE_PROMPT", "ORDER_ALIGN_PROMPT"),
        budgets=(("attempts", "_JUDGE_ATTEMPTS"),),
        scoring=(
            "score_answer",
            "_judge_chat",
            "parse_json_object",
            "rubric_score",
            "event_ordering_score",
        ),
    ),
    "code_intel_qa": JudgeSpec(
        "bench.code_intel_qa",
        models=("_JUDGE_MODEL",),
        prompts=("_JUDGE_SYSTEM",),
        scoring=("judge_answers", "parse_verdict"),
    ),
    "coding_agent_qa": JudgeSpec(
        "bench.coding_agent_qa",
        models=("_OFFICIAL_JUDGE_MODEL",),
        prompt_functions=("_judge_prompt",),
        scoring=("_llm_judge",),
    ),
    "dialogue_consistency": JudgeSpec(
        "bench.dialogue_consistency",
        models=("_PINNED_JUDGE_MODEL",),
        prompt_functions=("render_premise",),
        rubric_files=("bench/rubrics/entailment.md",),
        scoring=("judge_entailment", "parse_verdict"),
    ),
    "locomo_qa": JudgeSpec(
        "bench.locomo_qa",
        models=("_PINNED_JUDGE_MODEL",),
        prompts=("_JUDGE_TEMPLATE", "_JUDGE_ADVERSARIAL_TEMPLATE"),
        scoring=("answer_question", "parse_judge_label"),
    ),
    "longmemeval": JudgeSpec(
        "bench.longmemeval",
        models=("_OFFICIAL_JUDGE_MODEL",),
        prompt_functions=("_official_anscheck_prompt",),
        budgets=(("attempts", "_JUDGE_ATTEMPTS"),),
        scoring=("_llm_judge",),
    ),
    "memory_integrity": JudgeSpec(
        "bench.memory_integrity",
        prompts=("JUDGE_SYSTEM", "_TURN_CLASS_SYSTEM", "_DIGEST_AUDIT_SYSTEM"),
        scoring=(
            "_judge_text",
            "_judge",
            "parse_judge_label",
            "parse_digest_verdict",
            "audit_namespace",
            "_audit_digests",
        ),
    ),
    "msc_dmr": JudgeSpec(
        "bench.msc_dmr",
        prompts=("JUDGE_PROMPT",),
        scoring=("run_one", "parse_verdict"),
    ),
    "narrativeqa": JudgeSpec(
        "bench.narrativeqa",
        models=("_PINNED_JUDGE_MODEL",),
        prompts=("_JUDGE_PROMPT",),
        scoring=("answer_question", "parse_grade"),
    ),
    "perltqa": JudgeSpec("bench.perltqa", scoring=("_judge",)),
    "route_replay": JudgeSpec(
        "bench.route_replay",
        models=("_PINNED_JUDGE_MODEL",),
        prompts=("_JUDGE_SYSTEM",),
        scoring=("_judge",),
    ),
    "supersession_audit": JudgeSpec(
        "bench.supersession_audit",
        models=("DEFAULT_JUDGE",),
        prompts=("JUDGE_SYSTEM",),
        scoring=("_judge", "parse_label"),
    ),
}

# Bench modules that name a judge without being one, and why. A module that grades
# through a registered judge records that judge's fingerprint with its run's model.
NOT_A_JUDGE: Final[Mapping[str, str]] = {
    "bench._gate": "reads judged labels; calls no model",
    "bench.conflict_resolver_scenario": "JUDGE holds the expected verdicts; calls no model",
    "bench.documents_scale": "judges measured rates against fixed bars; calls no model",
    "bench.judge_calibration": "calibrates the locomo_qa and longmemeval judges with their "
    "own prompts and calls",
    "bench.judge_configs": "this registry; calls no model",
    "bench.lme_full_context": "grades through the longmemeval judge",
    "bench.local_relation_extraction": "checks graph reads against the source; calls no model",
    "bench.matrix": "passes --judge-model to the harnesses it runs",
    "bench.provider_stall": "stalls the server's own model calls",
    "bench.raw_sessions": "grades through its adapters: the longmemeval and beam judges",
    "bench.rejudge": "grades through the longmemeval judge with each --judge model",
    "bench.relevance_gate": "a relevance filter under test, not a grader",
}


def names() -> tuple[str, ...]:
    """Every registered judge, the online one included."""
    return (*sorted(REGISTRY), ONLINE_JUDGE)


def logic_digest(*functions: Callable[..., Any]) -> str:
    """`text_digest` over each function's logic tokens: what it does, without its
    comments and docstrings."""
    return text_digest(*(logic_tokens(dedent(inspect.getsource(f))) for f in functions))


def _constant(module: ModuleType, name: str, kind: type) -> Any:
    value = getattr(module, name, None)
    if type(value) is not kind:  # a bool is not an int budget
        raise ValueError(f"{module.__name__}.{name}: {value!r} is not of type {kind.__name__}")
    return value


def _function(module: ModuleType, name: str) -> Callable[..., Any]:
    value = getattr(module, name, None)
    if not inspect.isfunction(value):
        raise ValueError(f"{module.__name__}.{name}: {value!r} is not a function")
    return value


def _online_config(models: Sequence[str] | None) -> JudgeConfig:
    run_models = (PLACEHOLDER_MODEL,) if models is None else tuple(models)
    if len(run_models) != 1:
        raise ValueError(f"{ONLINE_JUDGE} runs one model, not {run_models!r}")
    max_input = AssistantSettings.model_fields["answer_judge_max_input_tokens"].default
    return answer_judge.config_for(run_models[0], max_input, LLM_MAX_TOKENS["answer_judge"])


def config_of(name: str, *, models: Sequence[str] | None = None) -> JudgeConfig:
    """The registered judge's configuration. `models` replaces the pinned models with
    the ones a run used. ValueError for an unknown name or a named object of the wrong
    kind."""
    if name == ONLINE_JUDGE:
        return _online_config(models)
    spec = REGISTRY.get(name)
    if spec is None:
        raise ValueError(f"no registered judge {name!r}: one of {', '.join(names())}")
    module = importlib.import_module(spec.module)
    pinned = tuple(_constant(module, n, str) for n in spec.models)
    prompts = [_constant(module, n, str) for n in spec.prompts]
    prompt_functions = [_function(module, n) for n in spec.prompt_functions]
    return JudgeConfig(
        models=pinned if models is None else tuple(models),
        prompt_sha256=text_digest(*prompts, logic_digest(*prompt_functions)),
        rubric_sha256=text_digest(*(file_digest(ROOT / path) for path in spec.rubric_files)),
        budgets=tuple((budget, _constant(module, n, int)) for budget, n in spec.budgets),
        scoring_sha256=logic_digest(*(_function(module, n) for n in spec.scoring)),
    )


def fingerprint_of(name: str, *, models: Sequence[str] | None = None) -> str:
    return fingerprint(config_of(name, models=models))


def pinned() -> dict[str, Any]:
    """The pinned file's content as this checkout computes it."""
    judges = {}
    for name in names():
        config = config_of(name)
        judges[name] = {"fingerprint": fingerprint(config), "models": list(config.models)}
    return {"version": PINNED_VERSION, "judges": judges}


def differences(computed: Mapping[str, Any], stored: Mapping[str, Any]) -> list[str]:
    """One line per judge whose pinned entry differs from the computed one."""
    want, have = computed["judges"], stored.get("judges", {})
    out = []
    for name in sorted(set(want) | set(have)):
        if name not in have:
            out.append(f"{name}: not pinned, computed {want[name]['fingerprint']}")
        elif name not in want:
            out.append(f"{name}: pinned {have[name]['fingerprint']}, no such judge")
        elif have[name] != want[name]:
            pin, got = have[name], want[name]
            out.append(
                f"{name}: pinned {pin['fingerprint']} {pin['models']} "
                f"computed {got['fingerprint']} {got['models']}"
            )
    if stored.get("version") != computed["version"]:
        out.append(f"version: pinned {stored.get('version')!r}, computed {computed['version']}")
    return out


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument(
        "--check", action="store_true", help="compare with the pinned file (the default)"
    )
    mode.add_argument("--write", action="store_true", help="rewrite the pinned file")
    args = ap.parse_args(argv)
    computed = pinned()
    where = os.path.relpath(PINNED_PATH)
    if args.write:
        PINNED_PATH.write_text(json.dumps(computed, indent=2, sort_keys=True) + "\n")
        print(f"wrote {where}: {len(computed['judges'])} judges")
        return 0
    lines = differences(computed, json.loads(PINNED_PATH.read_text()))
    for line in lines:
        print(line)
    if lines:
        print(f"a judge input changed; if intended, run {WRITE_COMMAND}")
        return 1
    print(f"{len(computed['judges'])} judge fingerprints match {where}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
