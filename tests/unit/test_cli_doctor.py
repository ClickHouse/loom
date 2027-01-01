"""Tests for `loom doctor` (server/cli/doctor.py _cmd_doctor).

The doctor's live checks: Python version, settings load, JWT secret,
ClickHouse reachability and LLM provider resolution.
Each check runs independently — a failure on one doesn't abort the
report. Exit code 0 iff every check passed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
from collections.abc import Callable
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError


def test_a_failing_code_tier_is_a_doctor_problem(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.cli import doctor

    row = {
        "org": "o",
        "namespace": "code-x",
        "tier": "clang",
        "kind": "credential",
        "reason": "no credential",
        "repo": "o/x",
        "branch": "main",
        "error": "fatal: could not read Username",
        "restricted": True,  # the host's own view names it all the same
        "since": "2026-01-01T00:00:00+00:00",
        "failed_passes": 4,
        "lag_commits": 12,
        "fix": "Set the token.",
        "severity": "warn",
    }
    monkeypatch.setattr(doctor, "_doctor_tier_failures", lambda: (row,))
    lines = doctor._problem_checks(doctor._doctor_problems())
    name, grade, detail = next(line for line in lines if line[0] == "problem:code_tier_failing")
    assert grade == doctor.WARN
    # the operator's view names the entry and its error
    assert (
        "o/x@main (o/code-x) clang: no credential, 4 failed passes since "
        '2026-01-01T00:00:00+00:00, at least 12 commits behind — "fatal: could not read Username"'
    ) in detail
    assert "Fix: Set the token." in detail


def test_out_of_date_gaps_are_optional_pass_lines_naming_repositories_and_hosts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The doctor grades `info` as PASS; the detail starts `(optional) ` so a line that
    starts `unavailable:` does not read as working, and only the operator runs it, so it
    names the repositories and forge hosts and its fix is `set …`."""
    from server.cli import doctor
    from server.memory.app import event_coverage_gaps

    rows = (
        {
            "cause": "forge_unsupported",
            "word": "unavailable",
            "reason": "{host} remotes have no PR history in Loom",
            "hosts": ("git.example.internal",),
            "setting": "",
            "action": "nothing to do",
            "names": ("git.example.internal/o/u",),
        },
        {
            "cause": "pr_history_off",
            "word": "unavailable",
            "reason": "PR history is off",
            "hosts": (),
            "setting": "LOOM_CODE_PR_HISTORY_ENABLED=true",
            "action": "",
            "names": ("github.com/o/r",),
        },
    )
    monkeypatch.setattr(doctor, "_doctor_tier_failures", lambda: None)
    monkeypatch.setattr(event_coverage_gaps, "gaps", lambda: rows)
    lines = {
        name: (grade, detail)
        for name, grade, detail in doctor._problem_checks(doctor._doctor_problems())
    }
    assert lines["problem:out_of_date_checks_pr_history_off"] == (
        doctor.PASS,
        "(optional) unavailable: out-of-date checks — 1 repository whose memories name a PR or "
        "issue: PR history is off (github.com/o/r) Fix: set LOOM_CODE_PR_HISTORY_ENABLED=true",
    )
    assert lines["problem:out_of_date_checks_forge_unsupported"] == (
        doctor.PASS,
        "(optional) unavailable: out-of-date checks — 1 repository whose memories name a PR or "
        "issue: git.example.internal remotes have no PR history in Loom "
        "(git.example.internal/o/u) Fix: nothing to do",
    )


@pytest.mark.parametrize(
    ("repo", "required", "listed"),
    [
        ("", False, []),  # the default deployment: memory only
        ("acme/widget", False, ["repo_jobs_unsandboxed", "repo_sandbox_layout_refused"]),
        ("", True, ["repo_jobs_unsandboxed", "repo_sandbox_layout_refused"]),
    ],
    ids=["no-repository", "a-repository", "sandbox-required"],
)
def test_the_sandbox_is_a_doctor_problem_only_where_a_repository_job_is_owed(
    monkeypatch: pytest.MonkeyPatch, repo: str, required: bool, listed: list[str]
) -> None:
    from server.cli import doctor
    from server.code.app.index import sandbox
    from server.settings import settings

    monkeypatch.setattr(settings, "code_ingest_enabled", True)
    monkeypatch.setattr(settings, "code_sandbox_required", required)
    monkeypatch.setattr(settings, "code_self_service_enabled", False)
    monkeypatch.setattr(settings, "code_repos_json", "")
    monkeypatch.setattr(settings, "code_repo", repo)
    monkeypatch.setattr(settings, "code_org", "acme")
    monkeypatch.setattr(settings, "code_namespace", "code-widget")
    monkeypatch.setattr(sandbox, "_available", False)  # probed: no sandbox on this host
    monkeypatch.setattr(sandbox, "layout_refusal", lambda: "sandbox: /x is inside")
    monkeypatch.setattr(doctor, "_doctor_tier_failures", lambda: None)

    lines = doctor._problem_checks(doctor._doctor_problems())

    names = sorted(name.removeprefix("problem:") for name, _, _ in lines if "sandbox" in name)
    assert names == listed


_SERVED_KINDS = pytest.mark.parametrize(
    "kind",
    ["environment", "saved-embeds", "saved-cannot-embed", "saved-unopened", "unread"],
)


def _served_as(kind: str, model: str, reason: Any) -> Any:
    """What `_doctor_models_served` answers for `kind`: the environment's settings serve,
    a saved configuration serves an embedder (`model`) that embeds here or cannot
    (`reason`), one serves whose envelope this environment's secret does not open, or
    which serves could not be read."""
    from server.cli.doctor import _Served
    from server.core.embedding_space import inferred_provider
    from server.embedding.embedder import SavedEmbedder

    return {
        "environment": _Served(True),
        "saved-embeds": _Served(False, SavedEmbedder(model, inferred_provider(model), None)),
        "saved-cannot-embed": _Served(
            False, SavedEmbedder(model, inferred_provider(model), reason)
        ),
        "saved-unopened": _Served(False),
        "unread": _Served(None, unread=_UNREAD),
    }[kind]


# Why a test's read of the saved configurations failed, as the doctor prints it.
_UNREAD = "OSError: clickhouse down"


# Where a process refuses to start, so the doctor's exit code fails.
_REFUSES = ("environment", "saved-cannot-embed")


@_SERVED_KINDS
def test_the_doctor_fails_a_missing_embedder_key_where_the_embedder_that_serves_lacks_it(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Fails when the doctor passes a deployment whose server refuses to start for the
    key. Without a saved configuration the environment's embedder serves; with one, its
    embedder serves with the keys saved with it and then the environment's, so the line
    fails where neither holds the key, naming the saved configuration. It warns where the
    saved embedder embeds (a reset to the environment's would be refused), where the
    envelope does not open with this environment's secret, and where the doctor cannot
    read which serves."""
    from server.cli import doctor
    from server.embedding.embedder import KeysMissing
    from server.settings import settings

    model = "text-embedding-3-large"
    monkeypatch.setattr(settings, "embedding_model", model)
    monkeypatch.setattr(settings, "embedding_provider", "")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr("server.llm.gateway.keyless", lambda: False)
    monkeypatch.setattr(doctor, "_doctor_egress", lambda: ((), False))
    served = _served_as(kind, model, KeysMissing(("OPENAI_API_KEY",)))
    monkeypatch.setattr(doctor, "_doctor_models_served", lambda: served)

    lines = doctor._problem_checks(doctor._doctor_problems())

    [(grade, detail)] = [(g, d) for n, g, d in lines if n == "problem:embedder_key_missing"]
    assert grade == (doctor.FAIL if kind in _REFUSES else doctor.WARN)
    named = "The configuration saved in Settings → Models & keys serves text-embedding-3-large"
    assert detail.startswith(named) == (kind == "saved-cannot-embed")
    if kind == "saved-unopened":
        assert "does not open with LOOM_SEALING_SECRET or LOOM_SEALING_SECRET_PREVIOUS" in detail
        assert "not checked" in detail
    assert (f"could not be read ({_UNREAD})" in detail) == (kind == "unread")


@_SERVED_KINDS
def test_the_doctor_fails_a_local_embedder_without_fastembed_where_it_serves(
    monkeypatch: pytest.MonkeyPatch, fastembed_installed: Callable[[bool], None], kind: str
) -> None:
    """The boot refuses the local embedder without fastembed as it refuses a missing key,
    whether the environment or a saved configuration names it, so the doctor grades it
    the same way, with the install step the boot refusal prints for the environment's."""
    from server.cli import doctor
    from server.embedding.embedder import EmbedderExtraMissing, LocalExtraMissing, served_refusal
    from server.settings import settings

    monkeypatch.setattr(settings, "embedding_model", "local")
    monkeypatch.setattr(settings, "embedding_provider", "")
    fastembed_installed(False)
    monkeypatch.setattr(doctor, "_doctor_egress", lambda: ((), False))
    served = _served_as(kind, "local:bge-base", LocalExtraMissing())
    monkeypatch.setattr(doctor, "_doctor_models_served", lambda: served)

    lines = doctor._problem_checks(doctor._doctor_problems())

    [(grade, detail)] = [(g, d) for n, g, d in lines if n == "problem:local_embedder_extra_missing"]
    assert grade == (doctor.FAIL if kind in _REFUSES else doctor.WARN)
    if kind == "saved-cannot-embed":
        assert detail.startswith(
            "The configuration saved in Settings → Models & keys serves local:bge-base, "
            "which runs on the local embedder's fastembed package"
        )
    else:
        refused = served_refusal()
        assert isinstance(refused, EmbedderExtraMissing)
        install = str(refused).split("which this environment lacks. ", 1)[1]
        assert detail.endswith(f"Fix: {install}")

    fastembed_installed(True)
    names = [name for name, _, _ in doctor._problem_checks(doctor._doctor_problems())]
    assert ("problem:local_embedder_extra_missing" in names) == (kind == "saved-cannot-embed")


@_SERVED_KINDS
def test_the_environments_fake_embedder_fails_the_doctor_only_where_it_is_served(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Fails when the doctor fails a deployment that serves a real embedder saved in
    Settings → Models & keys because its environment names the fake: no saved
    configuration names the fake, so the fake serves only without one, as for a missing
    key. With LOOM_REQUIRE_REAL_PROVIDERS=true the served fake fails the exit code. A
    saved embedder without its key fails it on its own line."""
    from server.cli import doctor
    from server.embedding.embedder import KeysMissing
    from server.settings import settings

    monkeypatch.setattr(settings, "embedding_model", "fake-ngram-384")
    monkeypatch.setattr(settings, "embedding_provider", "")
    monkeypatch.setattr(settings, "require_real_providers", True)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr("server.llm.gateway.keyless", lambda: False)
    monkeypatch.setattr(doctor, "_doctor_egress", lambda: ((), False))
    served = _served_as(kind, "text-embedding-3-large", KeysMissing(("OPENAI_API_KEY",)))
    monkeypatch.setattr(doctor, "_doctor_models_served", lambda: served)

    lines = {name: (g, d) for name, g, d in doctor._problem_checks(doctor._doctor_problems())}

    found, detail = lines["problem:fake_embedder"]
    assert found == (doctor.FAIL if kind == "environment" else doctor.WARN)
    assert ("serves" in detail or "could not be read" in detail) == (kind != "environment")
    key = lines.get("problem:embedder_key_missing")
    assert (key[0] if key else None) == (doctor.FAIL if kind == "saved-cannot-embed" else None)


class _ConfigurationCH:
    """The doctor's ClickHouse client: `loom.provider_configuration` holds `rows`, newest
    first, or the connection or the read fails with `connect_error` or `read_error`.
    `loom.storage_authority` holds `authority`, or its read raises it. `sql` lists the
    configuration reads."""

    def __init__(
        self,
        rows: list[dict[str, Any]],
        *,
        connect_error: Exception | None = None,
        read_error: Exception | None = None,
        authority: dict[str, Any] | Exception | None = None,
    ) -> None:
        self.rows, self.connected = rows, False
        self.connect_error, self.read_error = connect_error, read_error
        self.authority = authority
        self.sql: list[str] = []

    async def connect(self) -> None:
        if self.connect_error is not None:
            raise self.connect_error
        self.connected = True

    async def disconnect(self) -> None:
        self.connected = False

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.sql.append(sql)
        if self.read_error is not None:
            raise self.read_error
        return self.rows

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any] | None:
        assert "loom.storage_authority" in sql
        if isinstance(self.authority, Exception):
            raise self.authority
        return self.authority


_POSTGRES_RECORD = {"authority": "postgres", "epoch": 1, "deployment_id": "d1"}
_SEALING_SECRET = "test-sealing-root-at-least-32-chars-long"


def _saved_row(
    monkeypatch: pytest.MonkeyPatch,
    state: str = "active",
    *,
    embedding: dict[str, Any] | None = None,
    keys: dict[str, str] | None = None,
) -> dict[str, Any]:
    """A configuration row whose envelope is sealed under this test's LOOM_SEALING_SECRET, as
    a dashboard save seals it: the embedder (`text-embedding-3-large` unless `embedding`
    names another) and the keys given with it, an OpenAI key unless `keys` says
    otherwise."""
    from server.insights.api.models_provider_setup import ProviderSetupInput
    from server.insights.app.provider_credentials import seal_configuration
    from server.settings import settings

    monkeypatch.setattr(settings, "sealing_secret", _SEALING_SECRET)
    monkeypatch.setattr(settings, "sealing_secret_previous", "")
    setup = ProviderSetupInput.model_validate(
        {
            "llm": {"provider": "anthropic", "model": "claude-test"},
            "embedding": embedding or {"provider": "openai", "model": "text-embedding-3-large"},
            "keys": {"openai": "sk-test-not-real"} if keys is None else keys,
        }
    )
    return {"state": state, "envelope": seal_configuration(setup, {})}


def _keyless_environment(monkeypatch: pytest.MonkeyPatch, client: _ConfigurationCH) -> None:
    """The environment's embedder lacks its key, and the doctor reads `client`."""
    from server.settings import settings

    monkeypatch.setattr(settings, "embedding_model", "text-embedding-3-large")
    monkeypatch.setattr(settings, "embedding_provider", "")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr("server.llm.gateway.keyless", lambda: False)
    monkeypatch.setattr(settings, "ch_host", "localhost")
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)


@pytest.mark.doctor_models_read
@pytest.mark.parametrize(
    ("states", "served"),
    [
        ([], True),
        (["active"], False),
        (["environment", "active"], True),
        (["queued", "active"], False),
    ],
    ids=["none-saved", "saved", "reset-to-the-environment", "pending-over-saved"],
)
def test_the_doctor_reads_whether_a_saved_model_configuration_serves(
    monkeypatch: pytest.MonkeyPatch, states: list[str], served: bool
) -> None:
    """The committed row decides, as at boot: a pending change serves nothing yet, and a
    reset is committed as the environment's. A saved one is opened for its embedder."""
    from server.cli import doctor
    from server.embedding.embedder import SavedEmbedder

    client = _ConfigurationCH([_saved_row(monkeypatch, state) for state in states])
    _keyless_environment(monkeypatch, client)

    answer = doctor._doctor_models_served()
    assert answer.models_served is served
    assert answer.saved_embedder == (
        None if served else SavedEmbedder("text-embedding-3-large", "openai", None)
    )
    assert any("loom.provider_configuration" in sql for sql in client.sql)
    assert not client.connected


@pytest.mark.doctor_models_read
@pytest.mark.parametrize(
    ("keys", "environment", "verdict"),
    [
        ({"openai": "sk-test-not-real"}, "", "embeds"),
        ({}, "sk-env-not-real", "embeds"),
        ({}, "", "lacks-the-key"),
        ({"openai": ""}, "sk-env-not-real", "lacks-the-key"),
    ],
    ids=["saved-with-the-key", "key-in-the-environment", "neither", "saved-empty-key"],
)
def test_the_doctor_opens_the_saved_configuration_for_the_key_its_embedder_needs(
    monkeypatch: pytest.MonkeyPatch, keys: dict[str, str], environment: str, verdict: str
) -> None:
    """Fails when the doctor passes a saved configuration that does not hold its
    embedder's key: a dashboard save seals only the keys given in the form or saved
    before, and a loaded configuration uses its own keys, an empty one too, then the
    environment's. Where neither holds it the server loads that configuration and refuses
    to start, so the line fails and the session line is the gap; whatever the
    environment's embedder is, since the saved one replaces it."""
    from server.cli import doctor
    from server.embedding.embedder import KeysMissing, SavedEmbedder

    client = _ConfigurationCH([_saved_row(monkeypatch, keys=keys)])
    _keyless_environment(monkeypatch, client)
    if environment:
        monkeypatch.setenv("OPENAI_API_KEY", environment)
    monkeypatch.setattr(doctor, "_doctor_egress", lambda: ((), False))

    reason = KeysMissing(("OPENAI_API_KEY",)) if verdict == "lacks-the-key" else None
    empty = "openai" in keys and environment != ""
    assert doctor._doctor_models_served() == doctor._Served(
        False, SavedEmbedder("text-embedding-3-large", "openai", reason, saved_empty=empty)
    )
    lines = doctor._problem_checks(doctor._doctor_problems())
    found = [(g, d) for n, g, d in lines if n == "problem:embedder_key_missing"]
    if verdict == "lacks-the-key":
        [(grade, detail)] = found
        assert grade == doctor.FAIL
        if empty:  # setting the environment's key would change nothing
            assert (
                "that configuration saves an empty OPENAI_API_KEY, which the environment's "
                "does not replace" in detail
            )
            assert "environment of every server" not in detail
            # A process that loads it refuses to start: with none running, a server with
            # the keyless gateway the empty key was saved under starts and saves it; the
            # upgrade guide gives the reset for a gateway that no longer answers.
            assert detail.split(" Fix: ", 1)[1] == (
                "Save OPENAI_API_KEY in Settings → Models & keys on a server that still "
                "runs. Where none runs, start one with the keyless inference gateway that "
                "configuration was saved under (LOOM_INFERENCE_TOKEN_URL, or "
                "LOOM_INFERENCE_WORKLOAD_TOKEN_MODE=bearer), which needs no key, and save it "
                "there. Where that gateway no longer answers, 'Embedding key at boot' in "
                "docs/operations/upgrades.md gives the reset to the environment's configuration."
            )
        else:
            assert "neither that configuration nor the environment holds one" in detail
        assert "sk-" not in detail
    elif environment:
        assert found == []  # the environment's embedder has its key too
    else:
        assert [g for g, _ in found] == [doctor.WARN]  # a reset to it would be refused
    assert len(client.sql) == 1


@pytest.mark.doctor_models_read
def test_the_doctor_does_not_check_a_saved_configuration_its_secret_does_not_open(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A server opens the envelope with LOOM_SEALING_SECRET (or LOOM_SEALING_SECRET_PREVIOUS)
    and refuses to start where neither opens it; the doctor run with another root cannot
    tell whether it holds the key, so the line warns that it is not checked, and the
    session line says so, with how to check it. No log line: the line says it."""
    from server.cli import doctor
    from server.insights.app.ops import unopened_gap
    from server.settings import settings

    client = _ConfigurationCH([_saved_row(monkeypatch, keys={})])
    _keyless_environment(monkeypatch, client)
    monkeypatch.setattr(settings, "sealing_secret", "another-sealing-root-of-32-chars-long")
    monkeypatch.setattr(doctor, "_doctor_egress", lambda: ((), False))

    assert doctor._doctor_models_served() == doctor._Served(False)
    lines = {n: (g, d) for n, g, d in doctor._problem_checks(doctor._doctor_problems())}
    grade, detail = lines["problem:embedder_key_missing"]
    assert grade == doctor.WARN
    assert (
        "does not open with LOOM_SEALING_SECRET or LOOM_SEALING_SECRET_PREVIOUS, so whether its "
        "embedder embeds is not checked"
    ) in detail
    assert not [r for r in caplog.records if "no longer decrypts" in r.getMessage()]
    _session_search_reads(monkeypatch, _SessionPartsCH())
    assert doctor._doctor_session_search_checks() == [
        ("session_search", doctor.WARN, "{} Fix: {}".format(*unopened_gap()))
    ]


@pytest.mark.doctor_models_read
@pytest.mark.parametrize(
    "refusal",
    ["", "the root LOOM_SEALING_KMS_KEY unwraps equals LOOM_JWT_SECRET"],
    ids=["not-unwrapped", "root-refused"],
)
def test_a_saved_configuration_under_a_sealing_root_not_held_leaves_which_serves_unread(
    monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    """A server holds model work while it does not hold the sealing root a saved
    configuration is sealed under, so which embedder serves is not known: the doctor
    grades it as a read of which serves that failed, naming why, on the embedder line and
    the session line, and names the refusal where the root the key manager answered is
    refused. Fails with the 503 stopping the doctor, graded as an envelope no root opens,
    or a refused root blamed on the key manager."""
    from server.auth import sealing
    from server.cli import doctor
    from server.core.secrets_at_rest import SealingUnavailable
    from server.insights.app import provider_credentials

    client = _ConfigurationCH([_saved_row(monkeypatch, keys={})])
    _keyless_environment(monkeypatch, client)
    monkeypatch.setattr(doctor, "_doctor_egress", lambda: ((), False))

    def sealed(envelope: str, *, warn: bool = True) -> Any:
        raise SealingUnavailable()

    monkeypatch.setattr(provider_credentials, "open_configuration", sealed)
    monkeypatch.setattr(sealing, "configuration_refusal", lambda: refusal)
    why = refusal or str(SealingUnavailable())
    assert doctor._doctor_models_served() == doctor._Served(None, unread=why)
    lines = {n: (g, d) for n, g, d in doctor._problem_checks(doctor._doctor_problems())}
    grade, detail = lines["problem:embedder_key_missing"]
    assert grade == doctor.WARN and f"could not be read ({why})" in detail
    _session_search_reads(monkeypatch, _SessionPartsCH())
    assert doctor._doctor_session_search_checks() == [
        (
            "session_search",
            doctor.WARN,
            "not checked: session search by meaning — which model configuration serves "
            f"could not be read: {why} Fix: see the problem:embedder_key_missing line",
        )
    ]


@pytest.mark.doctor_models_read
@pytest.mark.parametrize("installed", [False, True], ids=["without-fastembed", "with-fastembed"])
def test_the_doctor_grades_a_saved_local_embedder_by_this_environments_fastembed(
    monkeypatch: pytest.MonkeyPatch, fastembed_installed: Callable[[bool], None], installed: bool
) -> None:
    """The package is the environment's: a saved configuration that serves a local model
    refuses to start without it, as the environment's local model does."""
    from server.cli import doctor
    from server.embedding.embedder import LocalExtraMissing, SavedEmbedder

    local = {"provider": "local", "model": "local:bge-base"}
    client = _ConfigurationCH([_saved_row(monkeypatch, embedding=local, keys={})])
    _keyless_environment(monkeypatch, client)
    fastembed_installed(installed)
    monkeypatch.setattr(doctor, "_doctor_egress", lambda: ((), False))

    reason = None if installed else LocalExtraMissing()
    assert doctor._doctor_models_served() == doctor._Served(
        False, SavedEmbedder("local:bge-base", "local", reason)
    )
    lines = {n: g for n, g, _ in doctor._problem_checks(doctor._doctor_problems())}
    assert lines.get("problem:local_embedder_extra_missing") == (None if installed else doctor.FAIL)
    assert lines["problem:embedder_key_missing"] == doctor.WARN  # the environment's
    assert not client.connected


@pytest.mark.doctor_models_read
def test_a_saved_configuration_the_gateway_refuses_is_graded_as_the_server_holds_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The server does not apply a saved configuration the gateway check refuses: it keeps
    the environment's settings, holds model work and starts without the embedder check.
    The doctor grades it so: `model_configuration_refused` fails, and the saved
    embedder's missing key does not, as no boot refuses it."""
    from server.cli import doctor
    from server.settings import settings

    client = _ConfigurationCH([_saved_row(monkeypatch, keys={})])
    _keyless_environment(monkeypatch, client)
    monkeypatch.setattr(doctor, "_doctor_egress", lambda: ((), False))
    monkeypatch.setattr(
        type(settings),
        "gateway_refusal",
        lambda self, values, **_: "the embedder is off the gateway",
    )

    assert doctor._doctor_models_served() == doctor._Served(
        True, refused="the embedder is off the gateway"
    )
    lines = {n: (g, d) for n, g, d in doctor._problem_checks(doctor._doctor_problems())}
    grade, detail = lines["problem:model_configuration_refused"]
    assert grade == doctor.FAIL
    assert "A server that reads it refuses every data-plane request" in detail
    assert "on this server" not in detail  # the doctor is not a server
    grade, detail = lines["problem:embedder_key_missing"]
    assert grade == doctor.WARN and "(model_configuration_refused)" in detail


@pytest.mark.doctor_models_read
@pytest.mark.doctor_overrides_read
@pytest.mark.parametrize(
    ("stored", "refused"),
    [
        (
            {},
            "Use a loopback host or list the local LLM host in "
            "LOOM_MODEL_ENDPOINT_INSECURE_ALLOWED",
        ),
        ({("model_endpoint_insecure_allowed",): '{"192.0.2.5": "lab model server"}'}, ""),
    ],
    ids=["not-listed", "listed-by-an-override"],
)
def test_a_saved_configuration_a_runtime_override_lets_through_is_graded_as_served(
    monkeypatch: pytest.MonkeyPatch, stored: dict[tuple[str, ...], str], refused: str
) -> None:
    """A saved local LLM on a host outside loopback passes the gateway check only where
    `model_endpoint_insecure_allowed` lists it, a LIVE setting a running server reads with
    the deployment's runtime overrides. With code intelligence off, so no code-index read
    adopts them, fails when the doctor grades the saved configuration before it reads the
    stored override back: the configuration a server applies would read as refused."""
    from server.cli import doctor
    from server.core import runtime_overrides, settings_overrides
    from server.insights.api.models_provider_setup import ProviderSetupInput
    from server.insights.app.provider_credentials import seal_configuration
    from server.settings import settings

    row = _saved_row(monkeypatch)  # seals under this test's secret
    setup = ProviderSetupInput.model_validate(
        {
            "llm": {
                "provider": "local",
                "model": "qwen3:4b",
                "base_url": "http://192.0.2.5:11434/v1",
            },
            "embedding": {"provider": "openai", "model": "text-embedding-3-large"},
            "keys": {"openai": "sk-test-not-real"},
        }
    )
    row["envelope"] = seal_configuration(setup, {})
    client = _ConfigurationCH([row])
    _keyless_environment(monkeypatch, client)
    monkeypatch.setattr(settings, "code_intel_enabled", False)
    monkeypatch.setattr(settings, "model_endpoint_insecure_allowed", "")

    async def load(*, ch: Any = None) -> runtime_overrides.Snapshot:
        return {settings_overrides.KIND: dict(stored)}

    monkeypatch.setattr(runtime_overrides, "load", load)
    try:
        served = doctor._doctor_models_served()
    finally:
        settings_overrides.reset()
    assert (served.models_served, served.refused) == (bool(refused), refused)
    assert not client.connected


@pytest.mark.doctor_overrides_read
@pytest.mark.parametrize(
    ("authority", "read"),
    [(None, True), (_POSTGRES_RECORD, False)],
    ids=["this-deployment", "another-authority"],
)
def test_the_doctor_reads_overrides_only_from_the_deployment_it_is_configured_for(
    monkeypatch: pytest.MonkeyPatch, authority: dict[str, Any] | None, read: bool
) -> None:
    """The override read runs the deployment check first: a doctor configured for
    ClickHouse reads no override where ClickHouse records the Postgres authority, whose
    overrides live in Postgres, and the environment's values stand."""
    from server.cli import doctor
    from server.core import runtime_overrides, settings_overrides
    from server.settings import settings

    client = _ConfigurationCH([], authority=authority)
    monkeypatch.setattr(settings, "ch_host", "localhost")
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    loads: list[Any] = []

    async def load(*, ch: Any = None) -> runtime_overrides.Snapshot:
        loads.append(ch)
        return {}

    monkeypatch.setattr(runtime_overrides, "load", load)
    try:
        doctor._doctor_overrides()
    finally:
        settings_overrides.reset()
    assert len(loads) == int(read) and not client.connected


@pytest.mark.doctor_models_read
@pytest.mark.parametrize(
    ("model", "key"),
    [
        ("text-embedding-3-large", ""),
        ("fake-ngram-384", ""),
        ("text-embedding-3-large", "sk-env-not-real"),
    ],
    ids=["no-key", "fake", "embeds"],
)
def test_the_session_line_names_the_hold_of_a_configuration_the_gateway_refuses(
    monkeypatch: pytest.MonkeyPatch, model: str, key: str
) -> None:
    """Fails when the doctor's session line names the environment's embedder, or passes
    search by meaning, while the gateway check refuses the saved configuration: a server
    then holds model work whatever that embedder is, so the line names
    `model_configuration_refused` and gives that problem's fix."""
    from server.cli import doctor
    from server.embedding import embedder
    from server.settings import settings

    client = _ConfigurationCH([_saved_row(monkeypatch, keys={})])
    _keyless_environment(monkeypatch, client)
    monkeypatch.setattr(settings, "embedding_model", model)
    if key:
        monkeypatch.setenv("OPENAI_API_KEY", key)
    monkeypatch.setattr(doctor, "_doctor_egress", lambda: ((), False))
    monkeypatch.setattr(
        type(settings),
        "gateway_refusal",
        lambda self, values, **_: "the embedder is off the gateway",
    )

    assert doctor._doctor_models_served().refused == "the embedder is off the gateway"
    problems = {n: (g, d) for n, g, d in doctor._problem_checks(doctor._doctor_problems())}
    is_fake = embedder.embedder_is_fake  # the real one, which the reads replace
    _session_search_reads(monkeypatch, _SessionPartsCH())
    monkeypatch.setattr(embedder, "embedder_is_fake", is_fake)

    [(name, grade, line)] = doctor._doctor_session_search_checks()
    assert (name, grade) == ("session_search", doctor.WARN)
    detail, fix = line.split(" Fix: ", 1)
    assert detail == (
        "unavailable: session search by meaning — the configuration saved in Settings → "
        "Models & keys is not applied, and model work is held (model_configuration_refused)"
    )
    refused_grade, refused = problems["problem:model_configuration_refused"]
    assert refused_grade == doctor.FAIL
    assert fix == refused.split(" Fix: ", 1)[1]


@pytest.mark.doctor_models_read
@pytest.mark.parametrize(
    ("connect_error", "read_error"),
    [
        (
            Exception("Code: 81. DB::Exception: Database loom does not exist. (UNKNOWN_DATABASE)"),
            None,
        ),
        (
            None,
            Exception(
                "Code: 60. DB::Exception: Unknown table expression identifier "
                "'loom.provider_configuration'. (UNKNOWN_TABLE)"
            ),
        ),
    ],
    ids=["no-database", "no-table"],
)
def test_before_the_migrations_nothing_is_saved_so_the_missing_key_fails_the_doctor(
    monkeypatch: pytest.MonkeyPatch,
    connect_error: Exception | None,
    read_error: Exception | None,
) -> None:
    """A ClickHouse no server has migrated holds no saved configuration: the first boot
    migrates, finds none and refuses to start without the key, so the line fails."""
    from server.cli import doctor

    client = _ConfigurationCH([], connect_error=connect_error, read_error=read_error)
    _keyless_environment(monkeypatch, client)
    monkeypatch.setattr(doctor, "_doctor_egress", lambda: ((), False))

    assert doctor._doctor_models_served() == doctor._Served(True)
    lines = {name: g for name, g, _ in doctor._problem_checks(doctor._doctor_problems())}
    assert lines["problem:embedder_key_missing"] == doctor.FAIL
    assert not client.connected


@pytest.mark.parametrize(
    ("model", "key"),
    [
        ("fake-ngram-384", ""),
        ("text-embedding-3-large", ""),
        ("local", ""),
        ("text-embedding-3-large", "sk-test-not-real"),
    ],
    ids=["fake", "no-key", "no-fastembed", "embeds"],
)
def test_unmarked_tests_stub_only_the_saved_configuration_read(
    monkeypatch: pytest.MonkeyPatch,
    fastembed_installed: Callable[[bool], None],
    model: str,
    key: str,
) -> None:
    """Without `doctor_models_read`, `_doctor_models_served` runs as in production and only
    the read it asks for answers "not read", whatever the environment's embedder is.
    Fails when the stub is gone: the real read would take a client."""
    from server.cli import doctor
    from server.settings import settings
    from tests.unit.conftest import DOCTOR_MODELS_UNREAD

    taken: list[bool] = []
    monkeypatch.setattr(settings, "ch_host", "clickhouse.invalid")
    monkeypatch.setattr("server.core.ch.get_client", lambda: taken.append(True))
    monkeypatch.setattr(settings, "embedding_model", model)
    monkeypatch.setattr(settings, "embedding_provider", "")
    monkeypatch.setenv("OPENAI_API_KEY", key)
    monkeypatch.setattr("server.llm.gateway.keyless", lambda: False)
    fastembed_installed(False)

    assert hasattr(doctor._doctor_models_served, "cache_clear")  # the real, cached function
    assert doctor._doctor_saved_configurations() == DOCTOR_MODELS_UNREAD
    assert doctor._doctor_models_served() == doctor._Served(None, unread=DOCTOR_MODELS_UNREAD)
    assert taken == []


_READ_REFUSED = DatabaseError(
    "HTTPDriver received ClickHouse error code 497\n"
    "Code: 497. DB::Exception: default: Not enough privileges. (ACCESS_DENIED)"
)


@pytest.mark.doctor_models_read
@pytest.mark.parametrize(
    ("ch_host", "read_error", "unread"),
    [
        ("", None, "LOOM_CH_HOST is not set"),
        ("localhost", None, _UNREAD),
        (
            "localhost",
            _READ_REFUSED,
            "DatabaseError: HTTPDriver received ClickHouse error code 497 Code: 497. "
            "DB::Exception: default: Not enough privileges. (ACCESS_DENIED)",
        ),
        # A malformed LOOM_PG_DSN: the driver quotes part of the password.
        ("localhost", ValueError("invalid literal for int() with base 10: 'se'"), "ValueError"),
        ("localhost", ConnectionResetError(), "ConnectionResetError"),
    ],
    ids=["no-clickhouse", "clickhouse-down", "read-refused", "driver-text", "no-message"],
)
def test_the_doctor_says_why_it_cannot_tell_whether_a_saved_configuration_serves(
    monkeypatch: pytest.MonkeyPatch, ch_host: str, read_error: Exception | None, unread: str
) -> None:
    """Fails when the doctor drops why it could not read the saved configurations, which
    the problem line and the session line print: no ClickHouse host, a connection that
    fails, or a configuration read the store refuses, on one line. Another error prints
    its type alone, as its text may quote a setting's value, and an error with no message
    never prints the read's bound, which only a read that does not answer reaches."""
    from server.cli import doctor
    from server.settings import settings

    connect_error = None if read_error else OSError("clickhouse down")
    client = _ConfigurationCH([], connect_error=connect_error, read_error=read_error)
    _keyless_environment(monkeypatch, client)
    monkeypatch.setattr(settings, "ch_host", ch_host)

    assert doctor._doctor_models_served() == doctor._Served(None, unread=unread)
    assert len(client.sql) == (1 if read_error else 0)
    assert not client.connected


@pytest.mark.doctor_models_read
def test_the_doctor_reads_no_saved_configuration_where_clickhouse_records_another_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a doctor configured for ClickHouse reads `loom.provider_configuration`
    from a ClickHouse that records the Postgres authority: its rows are a copy no server
    reads, so the problem lines would grade a configuration nothing serves."""
    from server.cli import doctor

    client = _ConfigurationCH([_saved_row(monkeypatch)], authority=_POSTGRES_RECORD)
    _keyless_environment(monkeypatch, client)

    assert doctor._doctor_models_served() == doctor._Served(
        None,
        unread="AuthorityMismatch: this deployment's memory authority is postgres (epoch 1); "
        "set LOOM_STORAGE_AUTHORITY to match",
    )
    assert client.sql == [] and not client.connected


@pytest.mark.doctor_models_read
def test_a_read_of_the_saved_configurations_that_does_not_answer_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read past the bound prints the bound, the only place the doctor states it."""
    from server.cli import doctor

    client = _ConfigurationCH([])
    _keyless_environment(monkeypatch, client)

    async def query_all(sql: str, params: Any = None) -> list[dict[str, Any]]:
        await asyncio.sleep(1)
        return []

    monkeypatch.setattr(client, "query_all", query_all)
    monkeypatch.setattr(doctor, "_SAVED_CONFIGURATIONS_READ_S", 0.01)

    assert doctor._doctor_models_served() == doctor._Served(
        None, unread="TimeoutError: no answer within 0.01 s"
    )
    assert not client.connected


@pytest.mark.doctor_models_read
@pytest.mark.parametrize("model", ["text-embedding-3-large", "fake-ngram-384", "local"])
def test_the_doctor_reads_the_saved_configurations_once_whatever_the_environments_embedder(
    monkeypatch: pytest.MonkeyPatch, fastembed_installed: Callable[[bool], None], model: str
) -> None:
    """`--json` builds the problem list twice, and the saved embedder replaces the
    environment's whatever that is, one that embeds included: a saved configuration
    without its key refuses the boot there too."""
    from server.cli import doctor
    from server.settings import settings

    client = _ConfigurationCH([_saved_row(monkeypatch)])
    _keyless_environment(monkeypatch, client)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-real")
    monkeypatch.setattr(settings, "embedding_model", model)
    fastembed_installed(True)

    assert [doctor._doctor_models_served().models_served for _ in range(2)] == [False, False]
    assert len(client.sql) == 1
    assert not client.connected


@pytest.mark.doctor_models_read
@pytest.mark.parametrize(
    ("copied", "served", "read"),
    [(False, False, "clickhouse"), (True, True, "postgres")],
    ids=["before-the-copy", "copied"],
)
def test_under_postgres_the_doctor_reads_where_the_boot_reads(
    monkeypatch: pytest.MonkeyPatch, copied: bool, served: bool, read: str
) -> None:
    """ClickHouse's rows until the upgrade's copy has passed, Postgres's after it, and the
    deployment is checked before either: here ClickHouse holds a saved configuration and
    Postgres none, so the grade follows the store read."""
    from server.cli import doctor
    from server.core import mode_steps, pg, pg_profile
    from server.insights.store import pg_provider_configuration

    client = _ConfigurationCH([_saved_row(monkeypatch)], authority=_POSTGRES_RECORD)
    _keyless_environment(monkeypatch, client)
    checked: list[Any] = []

    async def check_configured(ch: Any) -> None:
        checked.append(ch)

    async def open_steps(steps: list[str]) -> list[str]:
        return [] if copied else list(steps)

    async def postgres_rows() -> list[dict[str, Any]]:
        client.sql.append("postgres")
        return []

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_profile, "check_configured", check_configured)
    monkeypatch.setattr(mode_steps, "open_steps", open_steps)
    monkeypatch.setattr(pg_provider_configuration, "rows", postgres_rows)

    assert doctor._doctor_models_served().models_served is served
    assert checked == [client]
    assert [s if s == "postgres" else "clickhouse" for s in client.sql] == [read]
    assert not client.connected


@pytest.mark.doctor_models_read
@pytest.mark.parametrize(
    ("failure", "unread"),
    [
        ("unavailable", "PostgresUnavailableError: Postgres did not answer"),
        ("malformed-dsn", "ValueError"),
    ],
    ids=["postgres-down", "malformed-dsn"],
)
def test_under_postgres_a_read_that_fails_there_says_why_without_the_dsn(
    monkeypatch: pytest.MonkeyPatch, failure: str, unread: str
) -> None:
    """The operator sees why the Postgres read of the saved configurations failed: Loom's
    own text for a Postgres that does not answer, and the type alone for the driver's
    error on a malformed LOOM_PG_DSN, whose text quotes part of the password."""
    from server.cli import doctor
    from server.core import mode_steps, pg, pg_profile

    client = _ConfigurationCH([_saved_row(monkeypatch)], authority=_POSTGRES_RECORD)
    _keyless_environment(monkeypatch, client)

    async def check_configured(ch: Any) -> None:
        return None

    async def open_steps(steps: list[str]) -> list[str]:
        if failure == "unavailable":
            raise pg.PostgresUnavailableError("Postgres did not answer")
        raise ValueError("invalid literal for int() with base 10: 'se'")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_profile, "check_configured", check_configured)
    monkeypatch.setattr(mode_steps, "open_steps", open_steps)

    assert doctor._doctor_models_served() == doctor._Served(None, unread=unread)
    assert not client.connected


@pytest.mark.doctor_models_read
@pytest.mark.parametrize(
    "authority",
    [
        None,
        DatabaseError(
            "Code: 60. DB::Exception: Unknown table expression identifier "
            "'loom.storage_authority'. (UNKNOWN_TABLE)"
        ),
    ],
    ids=["no-record", "no-authority-table"],
)
def test_under_postgres_a_clickhouse_no_server_booted_fails_the_missing_key(
    monkeypatch: pytest.MonkeyPatch, authority: Exception | None
) -> None:
    """`loom migrate` ran and no boot recorded the Postgres authority, which a boot does
    before it serves, so nothing saved a configuration: the first boot finds none and
    refuses without the key. The deployment check, which refuses a ClickHouse that records
    no authority, and the configuration read are skipped."""
    from server.cli import doctor
    from server.core import mode_steps, pg, pg_profile

    client = _ConfigurationCH([_saved_row(monkeypatch)], authority=authority)
    _keyless_environment(monkeypatch, client)
    checked: list[Any] = []

    async def check_configured(ch: Any) -> None:
        checked.append(ch)

    async def open_steps(steps: list[str]) -> list[str]:
        checked.append(steps)
        return list(steps)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_profile, "check_configured", check_configured)
    monkeypatch.setattr(mode_steps, "open_steps", open_steps)

    assert doctor._doctor_models_served() == doctor._Served(True)
    assert checked == []
    assert client.sql == []
    assert not client.connected


@pytest.mark.doctor_models_read
@pytest.mark.parametrize(
    ("authority", "unread"),
    [
        (
            DatabaseError("Code: 210. DB::NetException: Connection reset by peer. (NETWORK_ERROR)"),
            "DatabaseError: Code: 210. DB::NetException: Connection reset by peer. (NETWORK_ERROR)",
        ),
        (
            {"authority": "clickhouse", "epoch": 1, "deployment_id": "d1"},
            "AuthorityMismatch: this deployment's memory authority is clickhouse (epoch 1)",
        ),
        (
            {"authority": "migrating", "epoch": 2, "deployment_id": "d1"},
            "AuthorityMismatch: ",
        ),
    ],
    ids=["record-unread", "clickhouse-record", "migrating-record"],
)
def test_under_postgres_an_authority_record_the_doctor_cannot_use_is_not_read_as_none(
    monkeypatch: pytest.MonkeyPatch, authority: Exception | dict[str, Any], unread: str
) -> None:
    """Only a missing record or table means no boot saved anything. A record read that
    fails, or one naming another authority, cannot say whether a configuration serves:
    the line warns, naming why, and no configuration is read."""
    from server.cli import doctor
    from server.core import pg

    client = _ConfigurationCH([_saved_row(monkeypatch)], authority=authority)
    _keyless_environment(monkeypatch, client)
    monkeypatch.setattr(pg, "enabled", lambda: True)

    served = doctor._doctor_models_served()
    assert served.models_served is None and served.unread.startswith(unread)
    assert client.sql == []
    assert not client.connected


def test_doctor_reports_jwt_secret_status(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """jwt_secret PASS when settings.jwt_secret is non-empty; FAIL when
    empty. The user-facing message is actionable."""
    from server.settings import settings

    monkeypatch.setattr(settings, "jwt_secret", "")
    monkeypatch.setattr("httpx.Client", _failing_httpx_client)

    from server.cli.doctor import _cmd_doctor

    _cmd_doctor(argparse.Namespace())
    out = capsys.readouterr().out
    assert "[FAIL]  jwt_secret" in out
    assert "LOOM_JWT_SECRET" in out
    assert "mint-token" in out  # the actionable hint


def test_doctor_skips_ch_when_host_unset(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """settings_load FAILs if ch_host is empty; the CH probe must NOT
    fire (no point hitting localhost when the operator didn't tell us
    where CH is)."""
    from server.settings import settings

    monkeypatch.setattr(settings, "ch_host", "")
    monkeypatch.setattr("httpx.Client", _failing_httpx_client)

    from server.cli.doctor import _cmd_doctor

    rc = _cmd_doctor(argparse.Namespace())
    out = capsys.readouterr().out
    assert "[FAIL]  settings_load" in out
    assert "LOOM_CH_HOST is empty" in out
    # CH check should report "skipped" rather than spuriously failing
    assert "skipped" in out
    assert rc == 1


def test_doctor_exit_code_0_when_all_pass(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every check passes → exit code 0."""
    from server.settings import settings

    monkeypatch.setattr(settings, "ch_host", "ch.example.com")
    monkeypatch.setattr(settings, "ch_port", 8443)
    monkeypatch.setattr(settings, "jwt_secret", "test-secret")
    monkeypatch.setattr("httpx.Client", _passing_httpx_client)
    _session_search_reads(monkeypatch, _SessionPartsCH())

    from server.cli.doctor import _cmd_doctor

    rc = _cmd_doctor(argparse.Namespace())
    out = capsys.readouterr().out
    assert "[PASS]  clickhouse_preflight" in out
    assert "[PASS]  clickhouse_version" in out
    assert rc == 0
    assert re.search(r"All \d+ checks passed\.", out), out


def test_the_clickhouse_version_line_compares_the_oldest_replica_with_the_floor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PASS names the version and the floor; FAIL below the floor carries the refusal boot
    gives; an unreadable version fails the line without crashing the doctor."""
    from server.cli import doctor
    from server.core.schema import preflight

    def answers(value: str | Exception) -> None:
        def read() -> str:
            if isinstance(value, Exception):
                raise value
            return value

        monkeypatch.setattr(preflight, "read_oldest_version", read)

    answers("26.9.1.882")
    assert doctor._doctor_clickhouse_version() == (
        "clickhouse_version",
        doctor.PASS,
        "ClickHouse 26.9.1.882 on every replica; floor 26.8.66.20",
    )
    answers("26.8.12.3")
    assert doctor._doctor_clickhouse_version() == (
        "clickhouse_version",
        doctor.FAIL,
        "ClickHouse 26.8.12.3 is older than 26.8.66.20, the oldest release Loom runs on: "
        "upgrade ClickHouse",
    )
    answers(preflight.PreflightError("cannot read every replica's version: down"))
    assert doctor._doctor_clickhouse_version() == (
        "clickhouse_version",
        doctor.FAIL,
        "cannot read every replica's version: down",
    )
    answers(TimeoutError("read timed out"))
    assert doctor._doctor_clickhouse_version() == (
        "clickhouse_version",
        doctor.FAIL,
        "TimeoutError: read timed out",
    )


def test_doctor_exit_code_1_when_any_fail(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Any check fails → exit code 1, with a 'N check(s) failed' summary."""
    from server.cli import doctor
    from server.settings import settings

    monkeypatch.setattr(settings, "ch_host", "ch.example.com")
    monkeypatch.setattr(settings, "jwt_secret", "test-secret")
    monkeypatch.setattr("httpx.Client", _failing_httpx_client)
    monkeypatch.setattr(doctor, "_doctor_egress", lambda: ((), False))

    from server.cli.doctor import _cmd_doctor

    rc = _cmd_doctor(argparse.Namespace())
    out = capsys.readouterr().out
    assert rc == 1
    assert "check(s) failed" in out


class _SessionPartsCH:
    """The doctor's ClickHouse client: each session-search probe keeps `lacking` parts
    past its text index, or fails."""

    def __init__(self, lacking: int = 0, *, fails: bool = False) -> None:
        self.lacking, self.fails = lacking, fails

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        if self.fails:
            raise RuntimeError("EXPLAIN is not allowed")
        index = "content_lc_text" if "memory_evidence" in sql else "content_text"
        skip = {"Type": "Skip", "Name": index, "Selected Parts": self.lacking}
        plan = [{"Plan": {"Node Type": "ReadFromMergeTree", "Indexes": [skip]}}]
        return [{"explain": json.dumps(plan)}]


def _session_search_reads(
    monkeypatch: pytest.MonkeyPatch, ch: _SessionPartsCH, *, refused: bool = False
) -> None:
    """The doctor's session-search read goes to `ch`, connected without a server, or is
    refused at connect; the extraction worker is on and the embedder is real."""
    from server.cli import doctor
    from server.core import ch as ch_module
    from server.embedding import embedder
    from server.settings import settings

    async def connect(*_a: Any, **_k: Any) -> None:
        if refused:
            raise ConnectionRefusedError("refused")

    async def disconnect(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(doctor, "connect_declared", connect)
    monkeypatch.setattr(doctor, "disconnect", disconnect)
    monkeypatch.setattr(ch_module, "get_client", lambda: ch)
    monkeypatch.setattr(settings, "extraction_queue_enabled", True)
    monkeypatch.setattr(embedder, "embedder_is_fake", lambda: False)


@pytest.mark.doctor_models_read
def test_the_doctor_prints_each_session_search_gap_with_its_fix(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `loom doctor` leaves out a gap in past-session search that `ops.health`
    reports (the extraction worker off, old parts without the text indexes), prints one
    without its fix, or grades one other than WARN. No configuration is saved."""
    from server.cli import doctor
    from server.cli.doctor import _cmd_doctor
    from server.insights.app.ops import SESSION_BUILD_COMMANDS
    from server.knowledge.domain.session_refs import GAP_EXTRACTION_OFF
    from server.settings import settings

    monkeypatch.setattr(doctor, "_doctor_saved_configurations", lambda: [])
    monkeypatch.setattr(settings, "ch_host", "ch.example.com")
    monkeypatch.setattr(settings, "jwt_secret", "test-secret")
    monkeypatch.setattr("httpx.Client", _passing_httpx_client)
    _session_search_reads(monkeypatch, _SessionPartsCH(lacking=2))
    monkeypatch.setattr(settings, "extraction_queue_enabled", False)

    _cmd_doctor(argparse.Namespace(json=True))
    checks = json.loads(capsys.readouterr().out)["checks"]
    worker, parts = (c for c in checks if c["name"] == "session_search")
    assert worker == {
        "name": "session_search",
        "grade": "WARN",
        "detail": f"{GAP_EXTRACTION_OFF} Fix: set LOOM_EXTRACTION_QUEUE_ENABLED=true",
    }
    assert parts["grade"] == "WARN"
    assert parts["detail"].startswith("partial: session word search — 4 old parts not indexed")
    assert all(f"{command}" in parts["detail"] for command in SESSION_BUILD_COMMANDS)


_BY_MEANING = "session search reads recorded and kept turns by words and by meaning"


def _configurations(monkeypatch: pytest.MonkeyPatch, kind: str) -> list[dict[str, Any]] | str:
    """What the doctor's read of the saved configurations answers for `kind`: none saved;
    a saved OpenAI embedder with its key, or without it; one sealed under another
    LOOM_SEALING_SECRET than this environment's; or not read."""
    from server.settings import settings

    if kind == "unread":
        return _UNREAD
    if kind == "none":
        return []
    rows = [_saved_row(monkeypatch, keys={} if kind == "lacks-the-key" else None)]
    if kind == "unopened":
        monkeypatch.setattr(settings, "sealing_secret", "another-sealing-root-of-32-chars-long")
    return rows


@pytest.mark.parametrize(
    ("model", "configuration", "problem", "grade", "session"),
    [
        ("fake-ngram-384", "none", "fake_embedder", "WARN", "gap"),
        ("fake-ngram-384", "holds-the-key", "fake_embedder", "WARN", "by-meaning"),
        ("fake-ngram-384", "lacks-the-key", "embedder_key_missing", "FAIL", "saved-gap"),
        ("fake-ngram-384", "unread", "fake_embedder", "WARN", "not-checked"),
        ("text-embedding-3-large", "none", "embedder_key_missing", "FAIL", "gap"),
        ("local", "none", "local_embedder_extra_missing", "FAIL", "gap"),
        ("text-embedding-3-large", "holds-the-key", "embedder_key_missing", "WARN", "by-meaning"),
        ("text-embedding-3-large", "lacks-the-key", "embedder_key_missing", "FAIL", "saved-gap"),
        ("text-embedding-3-large", "unopened", "embedder_key_missing", "WARN", "unopened"),
        ("text-embedding-3-large", "unread", "embedder_key_missing", "WARN", "not-checked"),
    ],
    ids=[
        "fake-served",
        "fake-saved",
        "fake-saved-without-its-key",
        "fake-unread",
        "no-key-served",
        "no-fastembed-served",
        "no-key-saved",
        "no-key-saved-without-its-key",
        "no-key-saved-unopened",
        "no-key-unread",
    ],
)
def test_the_doctors_session_line_for_the_embedder_follows_which_configuration_serves(
    monkeypatch: pytest.MonkeyPatch,
    fastembed_installed: Callable[[bool], None],
    model: str,
    configuration: str,
    problem: str,
    grade: str,
    session: str,
) -> None:
    """Fails when the doctor's session line says "by meaning" beside an embedder problem
    for the same cause, when a gap gives a fix other than its problem line's, when the
    fake's line is a gap where a saved configuration serves instead, or when a saved
    configuration that holds no key for its embedder passes. `configuration` is what the
    read of the saved configurations answers."""
    from server.cli import doctor
    from server.embedding import embedder
    from server.insights.app.ops import unopened_gap
    from server.settings import settings

    is_fake = embedder.embedder_is_fake  # the real one, which the reads replace
    _session_search_reads(monkeypatch, _SessionPartsCH())
    monkeypatch.setattr(embedder, "embedder_is_fake", is_fake)
    monkeypatch.setattr(settings, "embedding_model", model)
    monkeypatch.setattr(settings, "embedding_provider", "")
    monkeypatch.setattr(settings, "ch_reader_user", "")
    monkeypatch.setattr(settings, "require_real_providers", False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr("server.llm.gateway.keyless", lambda: False)
    fastembed_installed(False)
    monkeypatch.setattr(doctor, "_doctor_egress", lambda: ((), False))
    rows = _configurations(monkeypatch, configuration)
    asked: list[bool] = []

    def read() -> list[dict[str, Any]] | str:
        asked.append(True)
        return rows

    monkeypatch.setattr(doctor, "_doctor_saved_configurations", read)

    lines = doctor._doctor_session_search_checks()
    problems = {n: (g, d) for n, g, d in doctor._problem_checks(doctor._doctor_problems())}

    assert len(asked) == 1  # once: the answer is cached
    found, detail = problems[f"problem:{problem}"]
    assert found == getattr(doctor, grade)
    fix = detail.split(" Fix: ", 1)[1]
    expected = {
        "by-meaning": (doctor.PASS, _BY_MEANING),
        "not-checked": (
            doctor.WARN,
            "not checked: session search by meaning — which model configuration serves "
            f"could not be read: {_UNREAD} Fix: see the problem:{problem} line",
        ),
        "unopened": (doctor.WARN, "{} Fix: {}".format(*unopened_gap())),
    }
    if session in ("gap", "saved-gap"):
        [(name, line_grade, line)] = lines
        assert (name, line_grade) == ("session_search", doctor.WARN)
        assert line.startswith("unavailable: session search by meaning — ")
        assert line.endswith(f" Fix: {fix}")
        assert "sets LOOM_EMBEDDING_MODEL" not in line
        saved = "the configuration saved in Settings → Models & keys serves text-embedding-3-large"
        assert (saved in line) == (session == "saved-gap")
    else:
        assert lines == [("session_search", *expected[session])]
    if problem == "fake_embedder" and configuration == "none":
        assert fix == embedder.FAKE_EMBEDDER_FIX


@pytest.mark.doctor_models_read
def test_session_search_with_no_gap_is_one_pass_line_and_an_unread_one_a_warn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a deployment with every part of session search and no saved
    configuration prints anything but one PASS line, when one whose saved configurations
    the doctor cannot read passes search by meaning, or when parts the doctor cannot read,
    or a ClickHouse that refuses the connection, fail the doctor's exit code or crash it."""
    from server.cli import doctor
    from server.insights.app.ops import UNREAD_REPAIR

    monkeypatch.setattr(doctor, "_doctor_saved_configurations", lambda: [])
    _session_search_reads(monkeypatch, _SessionPartsCH())
    assert doctor._doctor_session_search_checks() == [
        (
            "session_search",
            doctor.PASS,
            "session search reads recorded and kept turns by words and by meaning",
        )
    ]
    doctor._doctor_models_served.cache_clear()
    monkeypatch.setattr(doctor, "_doctor_saved_configurations", lambda: _UNREAD)
    assert doctor._doctor_session_search_checks() == [
        (
            "session_search",
            doctor.WARN,
            "not checked: session search by meaning — which model configuration serves "
            f"could not be read: {_UNREAD} Fix: {UNREAD_REPAIR}",
        )
    ]
    doctor._doctor_models_served.cache_clear()
    monkeypatch.setattr(doctor, "_doctor_saved_configurations", lambda: [])
    _session_search_reads(monkeypatch, _SessionPartsCH(fails=True))
    [(name, grade, detail)] = doctor._doctor_session_search_checks()
    assert (name, grade) == ("session_search", doctor.WARN)
    assert "Fix: check SELECT on loom.conversations, loom.memory_evidence" in detail
    _session_search_reads(monkeypatch, _SessionPartsCH(), refused=True)
    assert doctor._doctor_session_search_checks() == [
        ("session_search", doctor.WARN, "not checked: ConnectionRefusedError: refused")
    ]

    async def reset(*_a: Any, **_k: Any) -> None:
        raise ConnectionResetError()

    monkeypatch.setattr(doctor, "connect_declared", reset)  # no message: no bound either
    assert doctor._doctor_session_search_checks() == [
        ("session_search", doctor.WARN, "not checked: ConnectionResetError")
    ]

    async def driver(*_a: Any, **_k: Any) -> None:
        raise ValueError("invalid literal for int() with base 10: 'se'")

    monkeypatch.setattr(doctor, "connect_declared", driver)  # as the configuration read
    assert doctor._doctor_session_search_checks() == [
        ("session_search", doctor.WARN, "not checked: ValueError")
    ]


CAP = "knowledge_source_permission_lag_max_seconds"


@pytest.fixture
def capped_count(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The reads `sources_capped` makes, stubbed: the stored overrides it loads
    (`stored`), the count it answers (`count`, or an exception to raise) and what it was
    asked (`asked`, the caps counted against; `connected`, the connect's keywords)."""
    from server.cli import doctor
    from server.core import ch as ch_module
    from server.core import runtime_overrides
    from server.knowledge.store import sources as source_store
    from server.settings import settings

    world: dict[str, Any] = {"stored": {}, "count": 0, "asked": [], "connected": []}

    async def connect(*_a: Any, **kw: Any) -> None:
        world["connected"].append(kw)

    async def disconnect(*_a: Any) -> None:
        return None

    async def load(**_k: Any) -> dict[str, Any]:
        return {runtime_overrides.SETTING: world["stored"]}

    async def count(cap: int, **_k: Any) -> int:
        world["asked"].append(cap)
        if isinstance(world["count"], BaseException):
            raise world["count"]
        return int(world["count"])

    monkeypatch.setattr(doctor, "connect_declared", connect)
    monkeypatch.setattr(doctor, "disconnect", disconnect)
    monkeypatch.setattr(ch_module, "get_client", lambda: object())
    monkeypatch.setattr(runtime_overrides, "load", load)
    monkeypatch.setattr(source_store, "count_bound_above", count)
    monkeypatch.setattr(settings, CAP, 21_600)
    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", 900)
    return world


def test_sources_read_at_the_permission_bound_cap_are_counted_against_the_stored_cap(
    capped_count: dict[str, Any],
) -> None:
    """Fails when the doctor counts against the environment's cap rather than the stored
    override the server applies, applies that override to this process's settings (every
    later line would grade with it), takes an override the server ignores, grades a
    capped source as a failure, or reads without checking the deployment it reads."""
    from server.cli import doctor
    from server.settings import settings

    capped_count["stored"] = {(CAP,): 7200}
    assert doctor._doctor_sources_capped_check() == (
        "sources_capped",
        doctor.PASS,
        "no mirrored source's bound is above the cap (7200 s)",
    )
    assert settings.knowledge_source_permission_lag_max_seconds == 21_600
    assert capped_count["connected"][0]["check_authority"] is True
    capped_count["count"] = 1
    name, grade, detail = doctor._doctor_sources_capped_check()
    assert (name, grade, capped_count["asked"]) == ("sources_capped", doctor.WARN, [7200, 7200])
    assert detail.startswith(
        f"1 mirrored source(s) store a permission_lag_bound_s above {CAP} (7200 s) and are "
        "read at the cap. Fix: none to keep the cap;"
    )
    assert f"`loom settings set {CAP} <seconds>`" in detail
    # Below the setting's least value: the server ignores it and applies the environment's.
    capped_count["stored"] = {(CAP,): 10}
    assert doctor._doctor_sources_capped_check()[2].startswith(
        f"1 mirrored source(s) store a permission_lag_bound_s above {CAP} (21600 s)"
    )


def test_a_cap_below_the_least_bound_is_a_warning_naming_the_cap_to_set(
    capped_count: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a cap below twice the sync interval, which refuses every bound an
    assignment sends, passes unnoticed."""
    from server.cli import doctor
    from server.settings import settings

    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", 14_400)
    name, grade, detail = doctor._doctor_sources_capped_check()
    assert (name, grade) == ("sources_capped", doctor.WARN)
    assert detail == (
        f"{CAP} (21600 s) is below the least permission_lag_bound_s, twice "
        "knowledge_source_sync_interval_seconds (28800 s): every bound an assignment sends "
        "is refused, and an access list can expire before the turn that reads it again. "
        f"Fix: raise the cap to at least 28800 s (`loom settings set {CAP} 28800`), or "
        "lower LOOM_KNOWLEDGE_SOURCE_SYNC_INTERVAL_SECONDS."
    )
    capped_count["count"] = 2
    assert "again. 2 mirrored source(s) store" in doctor._doctor_sources_capped_check()[2]


@pytest.mark.parametrize(
    ("error", "detail"),
    [
        (ConnectionRefusedError("refused"), "not checked: ConnectionRefusedError: refused"),
        (TimeoutError(), "not checked: TimeoutError: no answer within 5 s"),
        # a malformed LOOM_PG_DSN: the text quotes part of its password
        (ValueError("invalid literal for int() with base 10: 'se'"), "not checked: ValueError"),
    ],
)
def test_an_unread_count_is_a_warning_naming_why(
    capped_count: dict[str, Any], error: BaseException, detail: str
) -> None:
    from server.cli import doctor

    capped_count["count"] = error
    assert doctor._doctor_sources_capped_check() == ("sources_capped", doctor.WARN, detail)


@pytest.mark.parametrize("line", ["signing_keyring", "trusted_proxies", "sql_surface"])
def test_a_read_that_fails_with_a_driver_error_names_its_type_alone(
    monkeypatch: pytest.MonkeyPatch, line: str
) -> None:
    """A malformed LOOM_PG_DSN raises a ValueError that quotes part of its password: each
    of these lines names its type alone, as `_read_failure` words it. Fails with the
    error's text on the line."""
    from types import SimpleNamespace

    from server.cli import doctor
    from server.core import ch as ch_module
    from server.core import pg

    def refuse(*_a: Any, **_k: Any) -> Any:
        raise ValueError("invalid literal for int() with base 10: 'se'")

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(doctor, "_doctor_pg_read", refuse)
    monkeypatch.setattr(doctor, "connect_declared", refuse)
    monkeypatch.setattr(doctor, "disconnect", nothing)
    monkeypatch.setattr(ch_module, "get_client", lambda: object())
    checks: dict[str, Callable[[], list[tuple[str, str, str]]]] = {
        "signing_keyring": lambda: [doctor._doctor_keyring_check(SimpleNamespace())],
        "trusted_proxies": lambda: [doctor._doctor_pg_trusted_proxies_check()],
        "sql_surface": doctor._sql_surface_checks,
    }
    [(name, grade, detail)] = checks[line]()
    assert (name, grade) == (line, doctor.WARN)
    assert detail.endswith(": ValueError") and "'se'" not in detail


def test_a_probe_statement_quoted_in_the_doctors_line_shows_no_password(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The SQL surface's probe sets a drawn password on its user: a syntax error that quotes
    the statement reaches the doctor's line with the password cut out."""
    from server.cli import doctor
    from server.core import ch as ch_module
    from server.core import pg
    from server.insights.app import sql_surface_pg
    from tests.unit.ch_fake import server_error

    statement = "CREATE USER `probe` IDENTIFIED WITH sha256_password BY 'Aa1-5ec4e7'"

    async def fails(*_a: Any, **_k: Any) -> Any:
        raise server_error(f"Syntax error: failed at position 1 (CREATE): {statement}", 62)

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(doctor, "connect_declared", nothing)
    monkeypatch.setattr(doctor, "disconnect", nothing)
    monkeypatch.setattr(ch_module, "get_client", lambda: object())
    monkeypatch.setattr(sql_surface_pg, "doctor_checks", fails)
    [(name, grade, detail)] = doctor._sql_surface_checks()
    assert (name, grade) == ("sql_surface", doctor.WARN)
    assert "DatabaseError: " in detail and "Code: 62." in detail
    assert "sha256_password BY '…'" in detail and "Aa1-" not in detail


def stub_doctor_client(monkeypatch: pytest.MonkeyPatch, client: Any = None) -> None:
    """The doctor's client as `client`, a bare stand-in by default, whose connect does
    nothing. A test patches `doctor.disconnect` itself, or passes a `client` whose own
    `disconnect` the real close awaits."""
    from server.cli import doctor
    from server.core import ch as ch_module

    async def connect(*_a: Any, **_k: Any) -> None:
        return None

    stand_in = object() if client is None else client
    monkeypatch.setattr(doctor, "connect_declared", connect)
    monkeypatch.setattr(ch_module, "get_client", lambda: stand_in)


def slow_doctor_close(monkeypatch: pytest.MonkeyPatch, seconds: float) -> list[str]:
    """The stand-in client of `stub_doctor_client`, whose close (`doctor.disconnect`) takes
    `seconds`. The list answered gets 'closed' when the close ends, or 'cut' when it is
    cancelled."""
    from server.cli import doctor

    stub_doctor_client(monkeypatch)
    closes: list[str] = []

    async def disconnect(_client: Any) -> None:
        try:
            await asyncio.sleep(seconds)
        except asyncio.CancelledError:
            closes.append("cut")
            raise
        closes.append("closed")

    monkeypatch.setattr(doctor, "disconnect", disconnect)
    return closes


def instant_pg_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """`pg.dedicated` as a session that opens and closes at once, and the doctor's Postgres
    read bounded at 0.5 s for `statement_s=0.25`: the statement's 0.25 s and 0.25 s to open
    the session."""
    import contextlib
    from collections.abc import AsyncIterator

    from server.cli import doctor
    from server.core import pg

    @contextlib.asynccontextmanager
    async def dedicated(**_k: Any) -> AsyncIterator[Any]:
        yield object()

    monkeypatch.setattr(pg, "dedicated", dedicated)
    monkeypatch.setattr(doctor, "_DOCTOR_PG_READ_S", doctor._DOCTOR_PG_STATEMENT_S + 0.25)


def test_the_sql_surface_line_is_its_reads_when_the_close_runs_past_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under Postgres, the SQL surface answers at once under a 0.5 s bound and the client's
    close takes a second: the line is the surface's answer and the close runs to its end.
    Fails with 'not checked: TimeoutError' and the close cut."""
    from server.cli import doctor
    from server.core import pg
    from server.insights.app import sql_surface_pg

    closes = slow_doctor_close(monkeypatch, 1.0)
    answered = [("sql_surface", doctor.PASS, "the surface answers")]

    async def surface(_client: Any) -> list[tuple[str, str, str]]:
        return answered

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(sql_surface_pg, "doctor_checks", surface)
    monkeypatch.setattr(doctor, "_SQL_SURFACE_READ_S", 0.5)
    assert doctor._sql_surface_checks() == answered
    assert closes == ["closed"]


def test_the_session_search_line_is_its_reads_when_the_close_runs_past_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ClickHouse-only, session search answers at once under a 0.5 s bound and the client's
    close takes a second: the line is the search's answer and the close runs to its end.
    Fails with 'not checked: TimeoutError' and the close cut."""
    from server.cli import doctor
    from server.insights.api.models_ops import OpsHealthCheck
    from server.insights.app import ops

    closes = slow_doctor_close(monkeypatch, 1.0)

    async def checks(_client: Any, **_k: Any) -> list[OpsHealthCheck]:
        return [OpsHealthCheck(name="session_search", status="ok", detail="sessions search")]

    monkeypatch.setattr(ops, "session_search_checks", checks)
    monkeypatch.setattr(doctor, "_SESSION_SEARCH_READ_S", 0.5)
    assert doctor._doctor_session_search_checks() == [
        ("session_search", doctor.PASS, "sessions search")
    ]
    assert closes == ["closed"]


def test_a_postgres_read_answers_when_the_close_runs_past_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Postgres read answers at once under a 0.5 s bound and the client's close takes a
    second: the read's answer, and the close runs to its end. Fails with TimeoutError and
    the close cut."""
    from server.cli import doctor

    closes = slow_doctor_close(monkeypatch, 1.0)
    instant_pg_session(monkeypatch)

    async def read(_conn: Any) -> int:
        return 7

    assert doctor._doctor_pg_read(read, statement_s=0.25) == 7
    assert closes == ["closed"]


def test_a_read_past_its_bound_is_not_checked_and_its_close_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read that never answers: the line is not checked, naming the bound, and the close
    after it still runs to its end, as it always did."""
    from server.cli import doctor
    from server.core import pg
    from server.insights.app import sql_surface_pg

    closes = slow_doctor_close(monkeypatch, 0.1)

    async def never(_client: Any) -> list[tuple[str, str, str]]:
        await asyncio.Event().wait()
        raise AssertionError("the event is never set")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(sql_surface_pg, "doctor_checks", never)
    monkeypatch.setattr(doctor, "_SQL_SURFACE_READ_S", 0.2)
    assert doctor._sql_surface_checks() == [
        ("sql_surface", doctor.WARN, "not checked: TimeoutError: no answer within 0.2 s")
    ]
    assert closes == ["closed"]


def test_a_cancel_during_the_close_after_a_read_past_its_bound_goes_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Postgres read past its 0.5 s bound, then a cancel of the running task while the
    client's close runs, as Ctrl-C cancels `asyncio.run`'s task: the cancel goes through
    and the doctor stops. A close handler that catches BaseException fails it with the
    read's TimeoutError, which reads as a line not checked and lets the doctor go on."""
    from server.cli import doctor

    stub_doctor_client(monkeypatch)
    instant_pg_session(monkeypatch)
    closes: list[str] = []

    async def never(_conn: Any) -> int:
        await asyncio.Event().wait()
        raise AssertionError("the event is never set")

    async def disconnect(_client: Any) -> None:
        # Ctrl-C as the close starts: it cancels `asyncio.run`'s task.
        task = asyncio.current_task()
        assert task is not None
        task.cancel()
        try:
            await asyncio.sleep(1.0)
        except asyncio.CancelledError:
            closes.append("cut")
            raise
        closes.append("closed")

    monkeypatch.setattr(doctor, "disconnect", disconnect)
    with pytest.raises(asyncio.CancelledError):
        doctor._doctor_pg_read(never, statement_s=0.25)
    assert closes == ["cut"]


def test_a_close_that_fails_after_a_failed_read_keeps_the_reads_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read that fails, then a close that fails too: the line names the read's error. A
    plain `finally` fails it with the close's RuntimeError."""
    from server.cli import doctor
    from server.core import pg
    from server.insights.app import sql_surface_pg

    stub_doctor_client(monkeypatch)

    async def refused(_client: Any) -> list[tuple[str, str, str]]:
        raise OSError("the surface refused")

    async def broken(_client: Any) -> None:
        raise RuntimeError("the close failed")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(sql_surface_pg, "doctor_checks", refused)
    monkeypatch.setattr(doctor, "disconnect", broken)
    assert doctor._sql_surface_checks() == [
        ("sql_surface", doctor.WARN, "not checked: OSError: the surface refused")
    ]


class _Pool:
    """A Postgres pool whose close takes `seconds`: how many closes started and ended, and
    how many times it was terminated."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.started = self.ended = self.terminations = 0

    async def close(self) -> None:
        self.started += 1
        await asyncio.sleep(self.seconds)
        self.ended += 1

    def terminate(self) -> None:
        self.terminations += 1


def test_a_pool_close_past_the_reads_bound_ends_and_the_next_line_closes_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority, a read that opened its loop's pool, whose close takes a
    second, under a 0.5 s bound; then another line's read on a loop of its own. The real
    `disconnect` closes each pool to its end, terminating none, and forgets it. The second
    read is there because a pool the first left on its closed loop would make its pool
    close refuse with ProcessStopping ('Another event loop still owns Postgres state').
    Fails with the first line's TimeoutError and its pool close cut."""
    from server.cli import doctor
    from server.core import ch as ch_module
    from server.core import pg

    class Client:
        async def disconnect(self) -> None:
            return None

    async def connect(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(doctor, "connect_declared", connect)
    monkeypatch.setattr(ch_module, "get_client", Client)
    instant_pg_session(monkeypatch)
    pools = {1: _Pool(1.0), 2: _Pool(0.0)}

    def opening(n: int) -> Callable[[Any], Any]:
        async def read(_conn: Any) -> int:
            pg._pools[asyncio.get_running_loop()] = pools[n]
            return n

        return read

    assert [doctor._doctor_pg_read(opening(n), statement_s=0.25) for n in pools] == [1, 2]
    closes = [(pool.started, pool.ended, pool.terminations) for pool in pools.values()]
    assert closes == [(1, 1, 0), (1, 1, 0)]
    assert not pg._pools and not pg._closing


def test_no_doctor_line_runs_asyncio_run_over_wait_for() -> None:
    """No doctor line runs `asyncio.run(asyncio.wait_for(...))`: that bound covers the close
    in the read's `finally` too, and a close it cuts leaves the loop's Postgres pool behind
    for every later line's close to refuse. A line bounds its connect and read
    (`_doctor_client_read`, or `asyncio.timeout` inside its coroutine) and closes after.
    Only that literal shape is refused. Fails naming each such call."""
    import ast
    from pathlib import Path

    def named(node: ast.expr, attr: str) -> bool:
        return (
            isinstance(node, ast.Attribute)
            and node.attr == attr
            and isinstance(node.value, ast.Name)
            and node.value.id == "asyncio"
        )

    cli = Path(__file__).resolve().parents[2] / "server" / "cli"
    found = [
        f"{path.name}:{node.lineno}"
        for path in sorted([cli / "doctor.py", *cli.glob("doctor_*.py")])
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
        and named(node.func, "run")
        and node.args
        and isinstance(node.args[0], ast.Call)
        and named(node.args[0].func, "wait_for")
    ]
    assert found == []


REQUIRED = "audit_reads_required"


def test_a_notice_for_the_stored_value_is_a_warning_with_its_sentence(
    capped_count: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the doctor grades the environment's value rather than the stored override
    the server applies, adopts that override into this process, takes an override the
    server ignores, reports a notice as other words than its own, or reads without
    checking the deployment it reads."""
    from server.cli import doctor
    from server.insights.app import setting_notices
    from server.settings import settings

    asked: list[Any] = []

    async def standing(_ch: Any, *, in_force: Any) -> list[dict[str, Any]]:
        value = in_force(REQUIRED)
        asked.append(value)
        if value == "off":
            return []
        return [{"code": "receipts_refused_while_replica_down", "setting": REQUIRED, "text": "T."}]

    monkeypatch.setattr(setting_notices, "standing", standing)
    assert doctor._doctor_settings_notices_check() == (
        "settings_notices",
        doctor.PASS,
        "no notice holds for a value in force",
    )
    capped_count["stored"] = {(REQUIRED,): "Bots"}
    assert doctor._doctor_settings_notices_check() == ("settings_notices", doctor.WARN, "T.")
    capped_count["stored"] = {(REQUIRED,): "agents"}  # refused by its check: not applied
    assert doctor._doctor_settings_notices_check()[1] == doctor.PASS
    assert asked == ["off", "bots", "off"] and settings.audit_reads_required == "off"
    assert all(kw["check_authority"] is True for kw in capped_count["connected"])


def test_sources_past_or_near_their_acknowledgement_deadline_are_a_warning(
    capped_count: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a source withheld past its acknowledgement deadline, or one due within
    the stored alert window, passes unnoticed, when a deadline beyond the window warns,
    when a source that takes no acknowledgement, or one of an org the registry refuses
    work for, counts, when the line does not name the days it applied, or when a failed
    read, or a registry that cannot be read, crashes the doctor or passes."""
    from datetime import timedelta

    from server.cli import doctor
    from server.core import org_registry
    from server.core.datetimes import utc_now
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import sources as source_store
    from server.settings import ACK_ALERT_DAYS_SETTING

    now = utc_now()

    def due(name: str, days: float, kind: str = "gdrive", org: str = "acme") -> KnowledgeSource:
        return KnowledgeSource(
            org=org,
            namespace="docs",
            name=name,
            kind=kind,
            source_id=name,
            config={},
            items=[{"type": "folder", "id": "f1"}],
            credential_mode="shared",
            ack_due_at=(now + timedelta(days=days)).isoformat(),
        )

    rows: list[Any] = []
    refused: list[list[str] | None] = [["held"]]

    async def page(*, stamped: bool, after: Any, limit: int, **_k: Any) -> list[Any]:
        assert stamped
        return list(rows) if after == ("", "", "") else []

    async def work_refused() -> list[str] | None:
        return refused[0]

    monkeypatch.setattr(source_store, "collection_wide_page", page)
    monkeypatch.setattr(org_registry, "work_refused", work_refused)
    monkeypatch.setattr(org_registry, "takes_work", lambda org, out: org not in (out or ()))
    assert doctor._doctor_collection_wide_ack_check()[1] == doctor.PASS
    rows[:] = [due("far", 10), due("slack", -1, kind="slack"), due("paused", -1, org="held")]
    capped_count["stored"] = {(ACK_ALERT_DAYS_SETTING,): 3}
    assert doctor._doctor_collection_wide_ack_check()[1] == doctor.PASS
    rows[:] = [due("past", -1), due("near", 2), due("far", 10), due("paused", -1, org="held")]
    name, grade, detail = doctor._doctor_collection_wide_ack_check()
    assert (name, grade) == ("collection_wide_ack", doctor.WARN)
    assert detail.startswith("1 source(s) read by every reader")
    assert f"and 1 are due within 3 days ({ACK_ALERT_DAYS_SETTING})" in detail
    assert "--kind acknowledgement_due" in detail
    capped_count["stored"] = {(ACK_ALERT_DAYS_SETTING,): 30}
    assert "and 2 are due within 30 days" in doctor._doctor_collection_wide_ack_check()[2]

    refused[0] = None
    name, grade, detail = doctor._doctor_collection_wide_ack_check()
    assert (name, grade) == ("collection_wide_ack", doctor.WARN)
    assert detail.startswith("not checked: BackendUnavailableError"), detail

    async def broken(**_k: Any) -> list[Any]:
        raise ConnectionRefusedError("refused")

    refused[0] = []
    monkeypatch.setattr(source_store, "collection_wide_page", broken)
    assert doctor._doctor_collection_wide_ack_check() == (
        "collection_wide_ack",
        doctor.WARN,
        "not checked: ConnectionRefusedError: refused",
    )


def test_unread_notices_are_a_warning_naming_why(
    capped_count: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.cli import doctor
    from server.insights.app import setting_notices

    async def standing(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        raise ConnectionRefusedError("refused")

    monkeypatch.setattr(setting_notices, "standing", standing)
    assert doctor._doctor_settings_notices_check() == (
        "settings_notices",
        doctor.WARN,
        "not checked: ConnectionRefusedError: refused",
    )


def _readiness(*states: str) -> Any:
    from server.knowledge.app import mirror_readiness as mr

    results = tuple(
        mr.Result(name, mr.State(state), f"{name} holds")
        for name, state in zip(mr.REQUIRED, states, strict=False)
    )
    overall = next(
        (s for s in (mr.State.UNKNOWN, mr.State.RED) if any(r.state is s for r in results)),
        mr.State.GREEN,
    )
    return mr.Readiness(overall, results)


@pytest.mark.parametrize(
    ("switch", "states", "grade", "starts", "rolling"),
    [
        (True, ("green",) * 5, "PASS", "green: every prerequisite holds; ", False),
        (False, ("green",) * 5, "PASS", "green: every prerequisite holds; ", False),
        (False, ("green",) * 4 + ("red",), "PASS", "red: fleet_mark not green", False),
        (True, ("green",) * 4 + ("red",), "WARN", "red: fleet_mark not green", True),
        (
            True,
            ("green", "red", "green", "green", "unknown"),
            "WARN",
            "unknown: sinks_checked",
            False,
        ),
    ],
)
def test_mirror_readiness_names_what_is_not_green_and_the_switch(
    capped_count: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    switch: bool,
    states: tuple[str, ...],
    grade: str,
    starts: str,
    rolling: bool,
) -> None:
    """A WARN only while the switch is on and readiness is not green; the detail is the
    line Deployment settings shows, naming the rolling window while the switch is on and the
    fleet mark is red, and ending in the switch's restart step while it is off."""
    from server.cli import doctor
    from server.knowledge.app import mirror_readiness
    from server.settings import settings

    async def state() -> Any:
        return _readiness(*states)

    monkeypatch.setattr(mirror_readiness, "state", state)
    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", switch)
    name, got, detail = doctor._doctor_mirror_readiness_check()
    assert (name, got) == ("mirror_readiness", getattr(doctor, grade))
    assert detail.startswith(starts)
    assert (mirror_readiness.ROLLING_WINDOW in detail) is rolling
    if not switch:
        assert detail.endswith(
            mirror_readiness.TURN_ON
            if starts.startswith("green")
            else mirror_readiness.RESTART_LINE
        )


def test_unread_mirror_readiness_is_a_warning_naming_why(
    capped_count: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.cli import doctor
    from server.knowledge.app import mirror_readiness

    async def state() -> Any:
        raise ConnectionRefusedError("refused")

    monkeypatch.setattr(mirror_readiness, "state", state)
    assert doctor._doctor_mirror_readiness_check() == (
        "mirror_readiness",
        doctor.WARN,
        "not checked: ConnectionRefusedError: refused",
    )


# ----------------------------------------------------------------------
# httpx stubs
# ----------------------------------------------------------------------


class _FailingHTTPXClient:
    def __init__(self, *a, **kw):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return None

    def get(self, *a, **kw):
        raise RuntimeError("synthetic httpx failure")


class _PassingHTTPXResponse:
    status_code = 200


class _PassingHTTPXClient:
    def __init__(self, *a, **kw):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return None

    def get(self, *a, **kw):
        return _PassingHTTPXResponse()


def _failing_httpx_client(*a, **kw):
    return _FailingHTTPXClient()


def _passing_httpx_client(*a, **kw):
    return _PassingHTTPXClient()


@pytest.mark.parametrize(
    ("secure", "port", "password", "want"),
    [
        (None, 8443, "pw", ("https://h:8443", ("u", "pw"))),
        (None, 8123, "", ("http://h:8123", None)),
        (True, 8123, "pw", ("https://h:8123", ("u", "pw"))),
        (False, 8443, "", ("http://h:8443", None)),
    ],
)
def test_the_doctor_probes_and_queries_one_resolved_endpoint(
    secure: bool | None, port: int, password: str, want: tuple[str, tuple[str, str] | None]
) -> None:
    from types import SimpleNamespace

    from server.cli import doctor

    s = SimpleNamespace(
        ch_secure=secure, ch_port=port, ch_host="h", ch_user="u", ch_password=password
    )
    assert doctor._doctor_ch_endpoint(s) == want


def test_doctor_reports_a_reachable_bind_without_safeguards(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.settings import settings

    monkeypatch.setattr("httpx.Client", _failing_httpx_client)
    from server.cli.doctor import _cmd_doctor

    monkeypatch.setattr(settings, "public_base_url", "")
    monkeypatch.setattr(settings, "bind_host", "127.0.0.1")
    _cmd_doctor(argparse.Namespace())
    assert "problem:public_base_url_missing" not in capsys.readouterr().out

    monkeypatch.setattr(settings, "bind_host", "0.0.0.0")
    _cmd_doctor(argparse.Namespace())
    assert "problem:public_base_url_missing" in capsys.readouterr().out


@pytest.mark.doctor_models_read
def test_a_configuration_sealed_under_the_key_managers_root_is_graded_once_it_unwraps(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """A saved model configuration sealed under the key manager's root opens only once the
    root is unwrapped. The `sealing_root` line asks the key manager before the
    session-search lines and the problem list open the configuration
    (`_doctor_models_served`, read once a run), so both grade the saved embedder, which
    lacks its key, not an unread answer. Fails with the session-search lines moved ahead of
    the sealing line, or the problem list ahead of the live lines."""
    import inspect
    from collections import Counter

    from server.auth import sealing
    from server.cli import doctor
    from server.cli import secrets as secrets_cli
    from server.core import secrets_at_rest
    from server.embedding.embedder import KeysMissing, SavedEmbedder
    from server.insights.api.models_provider_setup import ProviderSetupInput
    from server.insights.app import ops
    from server.insights.app.provider_credentials import seal_configuration
    from server.settings import settings

    root = "key-manager-root-for-this-test-only"
    request.addfinalizer(secrets_at_rest._reset_for_tests)
    request.addfinalizer(sealing._reset_for_tests)
    monkeypatch.setattr(settings, "sealing_secret", "")
    monkeypatch.setattr(settings, "sealing_secret_previous", "")
    monkeypatch.setattr(settings, "sealing_kms_key", "wrapped-root")
    monkeypatch.setattr(settings, "sealing_kms_command", json.dumps(["key-manager"]))
    sealing._reset_for_tests()
    secrets_at_rest.set_sealing_root(root)
    setup = ProviderSetupInput.model_validate(
        {
            "llm": {"provider": "anthropic", "model": "claude-test"},
            "embedding": {"provider": "openai", "model": "text-embedding-3-large"},
            "keys": {},
        }
    )
    row = {"state": "active", "envelope": seal_configuration(setup, {})}
    secrets_at_rest._reset_for_tests()  # this process has not unwrapped the root yet

    async def unwrapped() -> str:
        return root

    async def stored_roots(_ch: Any) -> tuple[Counter[str], bool]:
        return Counter({"sealing": 1}), False

    graded: list[dict[str, Any]] = []

    async def session_search(_ch: Any, **served: Any) -> list[Any]:
        graded.append(served)
        return []

    client = _ConfigurationCH([row])
    _keyless_environment(monkeypatch, client)
    monkeypatch.setattr(doctor, "_doctor_egress", lambda: ((), False))
    monkeypatch.setattr(sealing, "_unwrapped", unwrapped)
    monkeypatch.setattr(secrets_cli, "stored_roots", stored_roots)
    monkeypatch.setattr(ops, "session_search_checks", session_search)
    read_checks = inspect.getsource(doctor._doctor_ch_read_checks)
    real = {
        "_doctor_sealing_check",
        "_doctor_sealing_config_check",
        "_doctor_session_search_checks",
    }
    for name in (
        set(re.findall(r"\b(_doctor_\w+)\(", read_checks)) - real - {"_doctor_ch_read_checks"}
    ):
        monkeypatch.setattr(doctor, name, lambda *_a, n=name: (n, doctor.PASS, ""))
    monkeypatch.setattr(doctor, "_run_live_checks", lambda *_a: doctor._doctor_ch_read_checks({}))
    monkeypatch.setattr(doctor, "_code_mirror_checks", lambda: [])

    lines = {n: (g, d) for n, g, d in doctor._run_doctor_checks()}

    assert lines["sealing_root"][0] == doctor.PASS
    saved = SavedEmbedder("text-embedding-3-large", "openai", KeysMissing(("OPENAI_API_KEY",)))
    [served] = graded
    assert (served["saved_embedder"], served["models_unread"]) == (saved, "")
    grade, detail = lines["problem:embedder_key_missing"]
    assert grade == doctor.FAIL
    assert "neither that configuration nor the environment holds one" in detail


@pytest.fixture
def copy_census(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The reads `vector_copy_state` makes, stubbed: whether the ledger records the migration
    from which every copy is complete as `vector_copy` defines it (`whole`), the (ready,
    total) the census answers (`counts`, or an exception to raise), the model and connect
    keywords it was asked with, and whether a cut read would stop in ClickHouse (`cut`). The
    environment's settings serve until a test sets `served` (`_doctor_models_served`)."""
    from server.cli import doctor
    from server.core import ch as ch_module
    from server.knowledge.app import vector_copy_state

    world: dict[str, Any] = {
        "whole": False,
        "counts": (0, 0),
        "models": [],
        "connected": [],
        "cut": [],
        "served": doctor._Served(True),
    }

    async def connect(*_a: Any, **kw: Any) -> None:
        world["connected"].append(kw)

    async def disconnect(*_a: Any) -> None:
        return None

    async def copies_whole(**_k: Any) -> bool:
        return bool(world["whole"])

    async def census(model: str, **_k: Any) -> tuple[int, int]:
        world["models"].append(model)
        world["cut"].append(ch_module._stops_when_cut_var.get())
        if isinstance(world["counts"], BaseException):
            raise world["counts"]
        return world["counts"]

    monkeypatch.setattr(doctor, "connect_declared", connect)
    monkeypatch.setattr(doctor, "disconnect", disconnect)
    monkeypatch.setattr(ch_module, "get_client", lambda: object())
    monkeypatch.setattr(vector_copy_state, "copies_whole", copies_whole)
    monkeypatch.setattr(vector_copy_state, "census", census)
    monkeypatch.setattr(doctor, "_doctor_models_served", lambda: world["served"])
    return world


def test_the_vector_copy_line_counts_the_ready_copies_before_the_upgrade(
    copy_census: dict[str, Any],
) -> None:
    """Fails when a copy not yet complete before the upgrade's migration grades as other
    than a pass that says the migration copies it, when the line is another count than the
    census's, when the read skips the deployment check, when a read the doctor's bound
    cuts runs on in ClickHouse, or when the line counts once the ledger records the
    migration, from which every copy is complete as `vector_copy` defines it."""
    from server.cli import doctor
    from server.settings import settings

    copy_census["counts"] = (2, 3)
    name, grade, detail = doctor._doctor_vector_copy_check(settings)
    assert (name, grade, detail) == (
        "vector_copy",
        doctor.PASS,
        "2 of 3 namespaces ready: the upgrade's migration copies the others first",
    )
    assert copy_census["connected"][0]["check_authority"] is True
    assert copy_census["cut"] == [True]
    copy_census["counts"] = (3, 3)
    assert doctor._doctor_vector_copy_check(settings) == (
        "vector_copy",
        doctor.PASS,
        "3 of 3 namespaces ready",
    )
    copy_census["counts"] = (0, 0)
    assert doctor._doctor_vector_copy_check(settings)[:2] == ("vector_copy", doctor.PASS)
    copy_census["counts"] = RuntimeError("no answer")
    name, grade, detail = doctor._doctor_vector_copy_check(settings)
    assert (grade, detail) == (doctor.WARN, "not checked: RuntimeError")
    copy_census["whole"], copy_census["models"] = True, []
    name, grade, detail = doctor._doctor_vector_copy_check(settings)
    assert (name, grade) == ("vector_copy", doctor.PASS) and detail.startswith("complete")
    assert copy_census["models"] == []


@_SERVED_KINDS
def test_the_vector_copy_line_counts_the_copies_of_the_embedder_that_serves(
    copy_census: dict[str, Any], monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Fails when the line counts the environment's model while a saved configuration
    serves another, which every search reads instead: once that model's copies are
    rebuilt no copy of the environment's is left, and the line would pass with every
    copy searches read still to fill. Where the saved configuration does not open, or
    which serves cannot be read, no copy is counted and the line says why."""
    from server.cli import doctor
    from server.settings import settings

    monkeypatch.setattr(settings, "embedding_model", "text-embedding-3-large")
    monkeypatch.setattr(settings, "embedding_provider", "")
    copy_census["served"] = _served_as(kind, "text-embedding-3-small", None)
    copy_census["counts"] = (3, 3)

    name, grade, detail = doctor._doctor_vector_copy_check(settings)

    counted = {
        "environment": ["text-embedding-3-large"],
        "saved-embeds": ["text-embedding-3-small"],
        "saved-cannot-embed": ["text-embedding-3-small"],
    }
    assert copy_census["models"] == counted.get(kind, [])
    if kind in counted:
        assert (name, grade, detail) == ("vector_copy", doctor.PASS, "3 of 3 namespaces ready")
        return
    assert (name, grade) == ("vector_copy", doctor.WARN)
    assert detail.startswith("not checked: ")
    if kind == "unread":
        assert detail.endswith(f"could not be read: {_UNREAD}")
    else:
        assert "does not open with LOOM_SEALING_SECRET" in detail


def _entry(state: str, namespace: str = "support", share: float = 1.05) -> Any:
    from server.knowledge.api.models_vector_search import VectorSearchReportEntry

    return VectorSearchReportEntry(
        org="acme",
        namespace=namespace,
        vector_class="memory",
        scope="shared",
        scope_kind="memory",
        configured="codes_first",
        serving="codes_first",
        threshold_state=state,
        not_helping=False,
        share=share,
        binding="vector_rows",
        scan_cpu_share=0.5,
        scope_vectors=1_123_500,
        projected_p95_ms=262.5,
        cpu_ms_per_search=525.0,
        rate_source="default",
        evaluated_at="2026-01-01T00:00:00Z",
    )


@pytest.fixture
def vector_report(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """What `vector_method_checks` reads through the declared stores."""
    from datetime import UTC, datetime

    from server.cli import doctor_capacity
    from server.knowledge.app import vector_search_report

    world: dict[str, Any] = {"entries": [], "at": datetime.now(UTC), "read": True, "orgs": []}

    async def report(org: str | None) -> Any:
        world["orgs"].append(org)
        if isinstance(world["entries"], Exception):
            raise world["entries"]
        return list(world["entries"]), world["at"], world["read"]

    monkeypatch.setattr(doctor_capacity, "_vector_report", report)
    assert vector_search_report.STALE_AFTER.total_seconds() == 900
    return world


def test_check_fails_a_scope_past_its_method_threshold(vector_report: dict[str, Any]) -> None:
    from server.cli.doctor import FAIL, PASS, WARN
    from server.cli.doctor_capacity import vector_method_checks

    vector_report["entries"] = [_entry("over"), _entry("report", "billing", 0.85)]
    ((name, grade, detail),) = vector_method_checks("acme")
    assert (name, grade) == ("vector_method_thresholds", FAIL)
    assert detail == "past the method threshold: support/memory/shared 105%"
    vector_report["entries"] = [_entry("report", "billing", 0.85)]
    assert vector_method_checks("acme")[0][1] == WARN
    vector_report["entries"] = []
    assert vector_method_checks(None)[0][1] == PASS
    assert vector_report["orgs"] == ["acme", "acme", None]


def test_check_fails_closed_on_unread_stores_and_a_watch_with_no_pass(
    vector_report: dict[str, Any],
) -> None:
    from datetime import UTC, datetime, timedelta

    from server.cli.doctor import FAIL
    from server.cli.doctor_capacity import vector_method_checks

    vector_report["at"] = None
    assert vector_method_checks("acme") == [
        (
            "vector_method_thresholds",
            FAIL,
            "the vector method watch has not completed a pass in 15 minutes",
        )
    ]
    vector_report["at"] = datetime.now(UTC) - timedelta(minutes=20)
    assert vector_method_checks("acme")[0][1] == FAIL
    vector_report["at"], vector_report["read"] = datetime.now(UTC), False
    assert vector_method_checks("acme")[0][2] == "the vector method watch could not be read"
    vector_report["entries"] = RuntimeError("store down")
    assert vector_method_checks("acme")[0][2] == "the stores or deployment could not be verified"


def test_check_reads_the_watch_only_from_the_deployments_own_stores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The check opens the declared stores as the capacity read does: it refuses another
    deployment's, then compares them with the deployment and its cell before Postgres is
    read. A CLI whose ClickHouse and Postgres belong to different deployments, that runs
    before the first boot, or whose stores are not its cell's fails closed and reads no
    slot."""
    from datetime import UTC, datetime

    from server.cli import doctor_capacity
    from server.cli.doctor import FAIL, PASS
    from server.core.pg import AuthorityMismatch
    from server.knowledge.app import vector_search_report
    from server.settings import settings

    connected: list[dict[str, Any]] = []
    read: list[str | None] = []
    world: dict[str, Any] = {"refused": None, "booted": "", "gate": ""}

    async def connect(ch: Any, **kw: Any) -> None:
        connected.append(kw)
        if world["refused"] is not None:
            raise world["refused"]

    async def deployment(ch: Any) -> str:
        return world["booted"]

    async def rows(org: str | None, cls: Any, *, ch: Any = None) -> list[Any]:
        read.append(org)
        return []

    async def last_pass() -> tuple[datetime, bool]:
        return datetime.now(UTC), True

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    async def deployment_id() -> str:
        return "d-1"

    monkeypatch.setattr(doctor_capacity, "get_client", lambda: object())
    monkeypatch.setattr(doctor_capacity, "connect_declared", connect)
    monkeypatch.setattr(doctor_capacity, "disconnect", nothing)
    monkeypatch.setattr(doctor_capacity.doctor_cell, "_deployment_check", deployment)
    monkeypatch.setattr(doctor_capacity.pg, "enabled", lambda: True)
    monkeypatch.setattr(doctor_capacity.pg_profile, "deployment_id", deployment_id)
    monkeypatch.setattr(doctor_capacity.cell, "set_deployment_id", lambda _id: None)
    monkeypatch.setattr(doctor_capacity.cell, "refresh", nothing)
    monkeypatch.setattr(doctor_capacity.cell, "cli_gate_reason", lambda: world["gate"])
    monkeypatch.setattr(settings, "cell", "")
    monkeypatch.setattr(vector_search_report, "rows", rows)
    monkeypatch.setattr(vector_search_report, "last_pass", last_pass)

    assert doctor_capacity.vector_method_checks("acme")[0][1] == PASS
    assert connected[-1]["check_authority"] is True and read == ["acme"]
    unverified = [
        ("vector_method_thresholds", FAIL, "the stores or deployment could not be verified")
    ]
    world["refused"] = AuthorityMismatch("this Postgres belongs to another deployment")
    assert doctor_capacity.vector_method_checks("acme") == unverified
    world["refused"], world["booted"] = None, "before the first boot"
    assert doctor_capacity.vector_method_checks("acme") == unverified
    world["booted"], world["gate"] = "", "this CLI's stores match neither value of its cell's row"
    monkeypatch.setattr(settings, "cell", "cell-a")
    assert doctor_capacity.vector_method_checks("acme") == unverified
    assert read == ["acme"]


def test_check_needs_capacity_and_runs_with_it(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    vector_report: dict[str, Any],
) -> None:
    from server.cli import doctor, doctor_capacity

    monkeypatch.setattr(doctor, "_run_doctor_checks", lambda roles: [])
    args = argparse.Namespace(check=True, capacity=False)
    assert doctor._cmd_doctor(args) == 1
    assert "--check requires --capacity" in capsys.readouterr().out
    monkeypatch.setattr(doctor_capacity, "_capacity", lambda org, ns, *, check: [])
    vector_report["entries"] = [_entry("over")]
    args = argparse.Namespace(check=True, capacity=True, capacity_org=None, capacity_namespace=None)
    assert doctor._cmd_doctor(args) == 1
    vector_report["entries"] = []
    assert doctor._cmd_doctor(args) == 0


def test_check_with_an_org_alone_checks_that_orgs_scopes(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    vector_report: dict[str, Any],
) -> None:
    """`--capacity-org O --check` without a namespace checks O's vector scopes beside the
    deployment's capacity; a malformed org is refused before any read, and without
    `--check` an org alone is still no capacity scope."""
    from server.cli import doctor, doctor_capacity
    from server.cli.doctor import FAIL

    observed: list[tuple[str | None, str | None, bool]] = []

    def capacity(
        org: str | None, namespace: str | None, *, check: bool
    ) -> list[tuple[str, str, str]]:
        observed.append((org, namespace, check))
        return []

    monkeypatch.setattr(doctor_capacity, "_capacity", capacity)
    monkeypatch.setattr(doctor, "_run_doctor_checks", lambda roles: [])
    vector_report["entries"] = [_entry("over")]
    args = argparse.Namespace(
        check=True, capacity=True, capacity_org="acme", capacity_namespace=None
    )
    assert doctor._cmd_doctor(args) == 1
    assert "past the method threshold: support/memory/shared 105%" in capsys.readouterr().out
    # The deployment's capacity is checked too: its class line fails past its bound.
    assert observed == [(None, None, True)] and vector_report["orgs"] == ["acme"]
    assert doctor_capacity.capacity_checks(" acme", None, check=True) == [
        ("capacity_scope", FAIL, "select one named org")
    ]
    assert doctor_capacity.capacity_checks("acme", None) == [
        ("capacity_scope", FAIL, "select exactly one named org and namespace")
    ]
    assert observed == [(None, None, True)] and vector_report["orgs"] == ["acme"]


def test_check_is_an_option_of_doctor() -> None:
    from server.cli import doctor

    parser = argparse.ArgumentParser()
    doctor._add_doctor_flags(parser)
    assert parser.parse_args(["--capacity", "--check"]).check
