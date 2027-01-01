"""ops.health's `session_search` checks: a warn for each gap in past-session search (the
extraction worker off, the fake embedder or one that cannot embed, old parts without the
text indexes), one ok when there is none, and a fail when the parts cannot be read."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import pytest

from server.embedding import embedder
from server.insights.api.models_ops import OpsHealthInput
from server.insights.app import ops as ops_mod
from server.knowledge.domain.session_refs import GAP_EXTRACTION_OFF
from server.observability.problems import (
    SEALING_ROOT_UNWRAP_FIX,
    HealthState,
    _sealing_problems,
    collect_problems,
)
from server.settings import settings


class _CH:
    """Each table's probe keeps `lacking[index]` parts past its text index."""

    def __init__(self, lacking: dict[str, int] | None = None, fails: bool = False) -> None:
        self.lacking, self.fails = lacking or {}, fails

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        if self.fails:
            raise RuntimeError("EXPLAIN is not allowed")
        index = "content_lc_text" if "memory_evidence" in sql else "content_text"
        skip = {"Type": "Skip", "Name": index, "Selected Parts": self.lacking.get(index, 0)}
        plan = [{"Plan": {"Node Type": "ReadFromMergeTree", "Indexes": [skip]}}]
        return [{"explain": json.dumps(plan)}]


_BY_MEANING = "session search reads recorded and kept turns by words and by meaning"


def _fake_gap(model: str) -> str:
    """The fake's line: `ops.health` reads the settings, so it names the cause, where a
    client that sees only `fake_embedding` cannot (`GAP_NO_EMBEDDER`)."""
    return (
        f"unavailable: session search by meaning — LOOM_EMBEDDING_MODEL={model} is the fake "
        "n-gram stub, which ranks by character overlap"
    )


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deployment with every part of session search: the worker on, a real embedder."""
    monkeypatch.setattr(settings, "extraction_queue_enabled", True)
    monkeypatch.setattr(embedder, "embedder_is_fake", lambda: False)


async def test_a_deployment_with_no_gap_has_one_ok_check(served: None) -> None:
    [check] = await ops_mod.session_search_checks(_CH())
    assert (check.name, check.status) == ("session_search", "ok")


async def test_an_embedder_that_works_is_not_checked_where_which_configuration_serves_is_unread(
    served: None,
) -> None:
    """Fails when the line passes search by meaning while `loom doctor` could not read
    which configuration serves: a saved configuration replaces an embedder that works
    too, so it is not checked, naming what stopped the read, as no problem line names a
    cause."""
    [check] = await ops_mod.session_search_checks(
        _CH(), models_served=None, models_unread="OSError: clickhouse down"
    )
    assert (check.name, check.status, check.repair) == (
        "session_search",
        "warn",
        ops_mod.UNREAD_REPAIR,
    )
    assert check.detail == (
        "not checked: session search by meaning — which model configuration serves could "
        "not be read: OSError: clickhouse down"
    )


@pytest.mark.parametrize(
    "model", ["text-embedding-3-large", "fake-ngram-384", "local"], ids=["no-key", "fake", "embeds"]
)
def test_ops_health_names_the_hold_of_a_refused_configuration_on_the_session_line(
    monkeypatch: pytest.MonkeyPatch, fastembed_installed: Callable[[bool], None], model: str
) -> None:
    """Fails when `ops.health` names the embedder, or passes search by meaning, while the
    gateway check refuses the saved configuration (`provider_runtime.refused_configuration`):
    the server holds model work then, whatever the embedder, so the line names
    `model_configuration_refused` and gives that problem's fix."""
    import server.core.ch as ch_module
    from server.insights.app import provider_runtime

    refusal = "the saved embedding base URL is off the gateway"
    monkeypatch.setattr(settings, "extraction_queue_enabled", True)
    monkeypatch.setattr(settings, "embedding_model", model)
    monkeypatch.setattr(settings, "embedding_provider", "")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr("server.llm.gateway.keyless", lambda: False)
    fastembed_installed(True)
    monkeypatch.setattr(provider_runtime, "refused_configuration", lambda **_: refusal)
    monkeypatch.setattr(ch_module, "get_client", lambda: _OpsCH())

    out = asyncio.run(ops_mod.handle_ops_health(OpsHealthInput(org="o")))

    [check] = [c for c in out.checks if c.name == "session_search"]
    state = HealthState(env={}, saved_keys={}, refused_configuration=refusal)
    [problem] = [
        p for p in collect_problems(settings, state) if p.code == "model_configuration_refused"
    ]
    assert (check.status, check.detail) == (
        "warn",
        "unavailable: session search by meaning — the configuration saved in Settings → "
        "Models & keys is not applied, and model work is held (model_configuration_refused)",
    )
    assert check.repair == problem.fix


async def test_each_gap_is_a_warn_naming_who_acts(
    served: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "extraction_queue_enabled", False)
    monkeypatch.setattr(embedder, "embedder_is_fake", lambda: True)
    worker, meaning, parts = await ops_mod.session_search_checks(
        _CH({"content_text": 2, "content_lc_text": 1})
    )
    assert (worker.status, worker.detail) == ("warn", GAP_EXTRACTION_OFF)
    assert (meaning.status, meaning.detail) == ("warn", _fake_gap(settings.embedding_model))
    assert meaning.repair == embedder.FAKE_EMBEDDER_FIX
    assert parts.detail.startswith("partial: session word search — 3 old parts")
    assert parts.data["parts_lacking"] == {
        "conversations": {"content_text": 2},
        "memory_evidence": {"content_lc_text": 1},
    }
    assert all(command in parts.repair for command in ops_mod.SESSION_BUILD_COMMANDS)


class _OpsCH:
    """`ops.health`'s ClickHouse client: the session-search probes find every part
    indexed, and every other read is empty."""

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        if "memory_evidence" in sql or "conversations" in sql:
            return await _CH().query_all(sql, params)
        return []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        return None


@pytest.fixture
def cannot_embed(
    monkeypatch: pytest.MonkeyPatch, fastembed_installed: Callable[[bool], None]
) -> Callable[[str], str]:
    """Serve `model` in an environment without OPENAI_API_KEY or fastembed, the worker on;
    returns the code of the problem that names why it cannot embed."""
    monkeypatch.setattr(settings, "extraction_queue_enabled", True)
    monkeypatch.setattr(settings, "embedding_provider", "")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr("server.llm.gateway.keyless", lambda: False)
    fastembed_installed(False)

    def serve(model: str) -> str:
        monkeypatch.setattr(settings, "embedding_model", model)
        assert embedder.no_semantic_embedder() and not embedder.embedder_is_fake()
        return "local_embedder_extra_missing" if model == "local" else "embedder_key_missing"

    return serve


_CANNOT_EMBED = pytest.mark.parametrize(
    ("model", "cause"),
    [
        (
            "text-embedding-3-large",
            "LOOM_EMBEDDING_MODEL=text-embedding-3-large needs OPENAI_API_KEY, which is not set",
        ),
        (
            "local",
            "LOOM_EMBEDDING_MODEL=local runs on the local embedder's fastembed package, "
            "which this environment lacks",
        ),
    ],
    ids=["no-key", "no-fastembed"],
)


@_CANNOT_EMBED
def test_ops_health_reports_an_embedder_that_cannot_embed_with_its_problems_fix(
    monkeypatch: pytest.MonkeyPatch, cannot_embed: Callable[[str], str], model: str, cause: str
) -> None:
    """Fails when `ops.health` says session search reads by meaning on a server whose
    embedder cannot embed, which a replica serves once it applies a refreshed saved
    configuration or a reset without the key or the package, or when the line gives a
    fix other than its problem's, such as setting LOOM_EMBEDDING_MODEL."""
    import server.core.ch as ch_module

    code = cannot_embed(model)
    monkeypatch.setattr(ch_module, "get_client", lambda: _OpsCH())
    out = asyncio.run(ops_mod.handle_ops_health(OpsHealthInput(org="o")))
    [check] = [c for c in out.checks if c.name == "session_search"]
    [problem] = [
        p for p in collect_problems(settings, HealthState(env={}, saved_keys={})) if p.code == code
    ]
    assert problem.severity == "error"
    assert (check.status, check.detail) == (
        "warn",
        f"unavailable: session search by meaning — {cause}",
    )
    assert check.repair == problem.fix
    assert "sets LOOM_EMBEDDING_MODEL" not in check.detail + check.repair


@pytest.mark.parametrize(
    "key", [False, True], ids=["environment-lacks-the-key", "environment-embeds"]
)
@pytest.mark.parametrize("held", [False, True], ids=["applied", "held-sealed"])
def test_ops_health_names_the_hold_of_a_configuration_held_sealed(
    monkeypatch: pytest.MonkeyPatch, held: bool, key: bool
) -> None:
    """While the committed configuration is held sealed and the key manager has not
    answered, model work is held, so search by meaning is unavailable whatever the
    environment's embedder, and the line names the hold with the `sealing_root` fix: the
    refresh loop applies the configuration once the key manager answers. Fails with the line
    graded on the environment's embedder, or read as an unread answer whose fix is to run
    the doctor again."""
    import server.core.ch as ch_module
    from server.auth import sealing
    from server.insights.app import provider_runtime

    monkeypatch.setattr(settings, "extraction_queue_enabled", True)
    monkeypatch.setattr(settings, "embedding_model", "text-embedding-3-large")
    monkeypatch.setattr(settings, "embedding_provider", "")
    if key:
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-real")
    else:
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr("server.llm.gateway.keyless", lambda: False)
    monkeypatch.setattr(provider_runtime, "_sealed_held", held)
    monkeypatch.setattr(sealing, "configuration_refusal", lambda: "")
    monkeypatch.setattr(ch_module, "get_client", lambda: _OpsCH())

    out = asyncio.run(ops_mod.handle_ops_health(OpsHealthInput(org="o")))

    [check] = [c for c in out.checks if c.name == "session_search"]
    if held:
        assert (check.status, check.detail, check.repair) == ("warn", *ops_mod.sealed_hold_gap())
        assert check.repair == SEALING_ROOT_UNWRAP_FIX
    elif key:
        assert check.status == "ok"
    else:
        assert check.detail.startswith("unavailable: session search by meaning — ")


@pytest.mark.parametrize("key", [True, False])
def test_the_line_of_a_held_configuration_no_root_opens_names_the_hold(
    monkeypatch: pytest.MonkeyPatch, key: bool
) -> None:
    """A configuration held sealed whose envelope the root the key manager answered does
    not open: model work is held, so search by meaning is unavailable whatever the
    environment's embedder, and the line names the hold and the roots tried, with the fix
    for an envelope sealed under a previous root. Fails with the line graded on the
    environment's embedder, or given the doctor's line for a server that has started."""
    import server.core.ch as ch_module
    from server.insights.app import provider_runtime

    monkeypatch.setattr(settings, "extraction_queue_enabled", True)
    monkeypatch.setattr(settings, "embedding_model", "text-embedding-3-large")
    monkeypatch.setattr(settings, "embedding_provider", "")
    if key:
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-real")
    else:
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr("server.llm.gateway.keyless", lambda: False)
    monkeypatch.setattr(provider_runtime, "_held_unopened", True)
    monkeypatch.setattr(ch_module, "get_client", lambda: _OpsCH())

    out = asyncio.run(ops_mod.handle_ops_health(OpsHealthInput(org="o")))

    [check] = [c for c in out.checks if c.name == "session_search"]
    assert (check.status, check.detail, check.repair) == ("warn", *ops_mod.unopened_hold_gap())
    assert check.detail.startswith("unavailable: session search by meaning — model work is held")
    assert "LOOM_SEALING_SECRET_PREVIOUS" in check.repair
    assert "loom secrets reseal" in check.repair
    assert check.repair.endswith("then restart the replicas")


@pytest.mark.parametrize(
    "refusal",
    ["", "the root LOOM_SEALING_KMS_KEY unwraps equals LOOM_JWT_SECRET"],
    ids=["not-unwrapped", "root-refused"],
)
def test_the_line_of_a_configuration_held_sealed_gives_the_sealing_root_problems_fix(
    monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    """The session line of a configuration held sealed gives the fix the `sealing_root`
    problem gives in the same state: check the key manager while it has not answered, and
    correct the sealing settings where the root it answered is refused. Fails when the line
    sends an operator whose root equals LOOM_JWT_SECRET to the key manager."""
    import server.core.ch as ch_module
    from server.auth import sealing
    from server.insights.app import provider_runtime

    monkeypatch.setattr(settings, "extraction_queue_enabled", True)
    monkeypatch.setattr(provider_runtime, "_sealed_held", True)
    monkeypatch.setattr(sealing, "configuration_refusal", lambda: refusal)
    monkeypatch.setattr(ch_module, "get_client", lambda: _OpsCH())

    out = asyncio.run(ops_mod.handle_ops_health(OpsHealthInput(org="o")))

    [check] = [c for c in out.checks if c.name == "session_search"]
    [problem] = _sealing_problems(HealthState(sealing_state="unavailable", sealing_refusal=refusal))
    assert (check.status, check.repair) == ("warn", problem.fix)
    assert check.detail.startswith("unavailable: session search by meaning — model work is held ")
    assert refusal in check.detail


@pytest.mark.parametrize("llm", [True, False], ids=["with-llm", "embedding-only"])
def test_ops_health_names_the_saved_configuration_its_server_applied(
    monkeypatch: pytest.MonkeyPatch, apply_saved_configuration: Callable[..., None], llm: bool
) -> None:
    """A server that applied a saved configuration, with an LLM or without one, whose
    embedder cannot embed names that configuration on the line, with the fix of the problem
    `/v1/health` gives it: where it saves the key empty, the environment's key does not
    replace it. Fails when `ops.health` grades the served settings as if the environment
    had set them, and in its embedding-only case with a saved configuration told apart by
    the LLM's source."""
    import server.core.ch as ch_module
    from server.embedding.embedder import applied_saved_embedder

    monkeypatch.setattr(settings, "extraction_queue_enabled", True)
    monkeypatch.setattr("server.llm.gateway.keyless", lambda: False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-not-real")
    apply_saved_configuration(
        {"provider": "openai", "model": "text-embedding-3-large", "dimensions": 3072},
        {"openai": ""},
        llm=llm,
    )
    monkeypatch.setattr(ch_module, "get_client", lambda: _OpsCH())

    out = asyncio.run(ops_mod.handle_ops_health(OpsHealthInput(org="o")))

    [check] = [c for c in out.checks if c.name == "session_search"]
    state = HealthState(env={"OPENAI_API_KEY": "sk"}, saved_embedder=applied_saved_embedder())
    [problem] = [p for p in collect_problems(settings, state) if p.code == "embedder_key_missing"]
    assert (check.status, check.detail) == (
        "warn",
        "unavailable: session search by meaning — the configuration saved in Settings → "
        "Models & keys serves text-embedding-3-large, which needs OPENAI_API_KEY, and that "
        "configuration saves an empty OPENAI_API_KEY, which the environment's does not replace",
    )
    assert check.repair == problem.fix and "keyless inference gateway" in problem.fix


@_CANNOT_EMBED
async def test_where_a_saved_configuration_serves_its_embedder_decides_the_gap(
    cannot_embed: Callable[[str], str], model: str, cause: str
) -> None:
    """`loom doctor` grades the environment's settings; where a committed saved
    configuration serves instead (`models_served` False), the line follows that
    configuration's embedder as the doctor read it, whatever the environment's: no gap
    where it embeds, the gap with its cause and its problem's fix where it lacks its key or
    the fastembed package, and a warn that says search by meaning is not checked where
    the envelope does not open. Where which serves could not be read (None) it is not
    checked either, naming the problem line, never an ok "by meaning"."""
    from server.embedding.embedder import KeysMissing, LocalExtraMissing, SavedEmbedder

    code = cannot_embed(model)
    embeds = SavedEmbedder("text-embedding-3-large", "openai", None)
    [ok] = await ops_mod.session_search_checks(_CH(), models_served=False, saved_embedder=embeds)
    assert (ok.status, ok.detail) == ("ok", _BY_MEANING)
    for saved, saved_code, saved_cause in (
        (
            SavedEmbedder("text-embedding-3-large", "openai", KeysMissing(("OPENAI_API_KEY",))),
            "embedder_key_missing",
            "the configuration saved in Settings → Models & keys serves text-embedding-3-large, "
            "which needs OPENAI_API_KEY, and neither that configuration nor the environment "
            "holds one",
        ),
        (
            SavedEmbedder("local:bge-base", "local", LocalExtraMissing()),
            "local_embedder_extra_missing",
            "the configuration saved in Settings → Models & keys serves local:bge-base, which "
            "runs on the local embedder's fastembed package, which this environment lacks",
        ),
    ):
        [gap] = await ops_mod.session_search_checks(
            _CH(), models_served=False, saved_embedder=saved
        )
        state = HealthState(env={}, saved_keys={}, models_served=False, saved_embedder=saved)
        [problem] = [p for p in collect_problems(settings, state) if p.code == saved_code]
        assert problem.severity == "error"
        assert (gap.status, gap.detail) == (
            "warn",
            f"unavailable: session search by meaning — {saved_cause}",
        )
        assert gap.repair == problem.fix
    [unopened] = await ops_mod.session_search_checks(_CH(), models_served=False)
    assert (unopened.status, unopened.detail, unopened.repair) == ("warn", *ops_mod.unopened_gap())
    [unread] = await ops_mod.session_search_checks(_CH(), models_served=None)
    assert (unread.name, unread.status) == ("session_search", "warn")
    assert unread.detail == (
        "not checked: session search by meaning — which model configuration serves could "
        "not be read"
    )
    assert unread.repair == f"see the problem:{code} line"


async def test_the_fake_embedders_gap_follows_which_configuration_serves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an environment fake is a gap where a committed saved configuration whose
    embedder embeds serves instead: no saved configuration names the fake, so search
    reads by meaning there. Where the environment's settings serve (True) it is the gap
    with the fake's fix; where the saved envelope does not open, or which serves could not
    be read (None), search by meaning is not checked."""
    from server.embedding.embedder import SavedEmbedder

    monkeypatch.setattr(settings, "extraction_queue_enabled", True)
    monkeypatch.setattr(settings, "embedding_model", "fake-ngram-384")
    monkeypatch.setattr(settings, "embedding_provider", "")
    [served] = await ops_mod.session_search_checks(_CH(), models_served=True)
    assert (served.status, served.detail) == ("warn", _fake_gap("fake-ngram-384"))
    assert served.repair == embedder.FAKE_EMBEDDER_FIX
    embeds = SavedEmbedder("text-embedding-3-large", "openai", None)
    [saved] = await ops_mod.session_search_checks(_CH(), models_served=False, saved_embedder=embeds)
    assert (saved.status, saved.detail) == ("ok", _BY_MEANING)
    [unopened] = await ops_mod.session_search_checks(_CH(), models_served=False)
    assert (unopened.status, unopened.detail, unopened.repair) == ("warn", *ops_mod.unopened_gap())
    [unread] = await ops_mod.session_search_checks(_CH(), models_served=None)
    assert (unread.status, unread.detail) == (
        "warn",
        "not checked: session search by meaning — which model configuration serves could "
        "not be read",
    )
    assert unread.repair == "see the problem:fake_embedder line"


async def test_a_probe_that_fails_is_a_fail_check(
    served: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "extraction_queue_enabled", False)
    worker, probe = await ops_mod.session_search_checks(_CH(fails=True))
    assert worker.detail == GAP_EXTRACTION_OFF
    assert (probe.name, probe.status) == ("session_search", "fail")
