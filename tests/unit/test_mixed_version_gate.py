"""The mixed-version gate skips cleanly where it cannot run."""

from __future__ import annotations

import pytest

from scripts.gates import mixed_version


def test_without_docker_the_gate_skips_with_exit_0(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(mixed_version.shutil, "which", lambda _name: None)
    assert mixed_version.main([]) == 0
    assert "skipped" in capsys.readouterr().out


def test_with_require_the_gate_fails_where_it_cannot_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(mixed_version.shutil, "which", lambda _name: None)
    assert mixed_version.main(["--require"]) == 1
    assert "cannot run" in capsys.readouterr().out


def test_without_npm_no_bundle_is_built(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "frontend").mkdir()
    (tmp_path / "frontend" / "package.json").write_text("{}")
    monkeypatch.setattr(mixed_version.shutil, "which", lambda _name: None)
    assert mixed_version.build_frontend(tmp_path) is False


def test_the_next_tree_carries_one_migration_more(tmp_path) -> None:
    migrations = tmp_path / "schemas" / "migrations"
    migrations.mkdir(parents=True)
    (migrations / "029_instances.sql").write_text("SELECT 1;\n")
    (migrations / "030_shared_replica_state.sql").write_text("SELECT 1;\n")
    assert mixed_version.add_noop_migration(tmp_path) == "031_mixed_version_gate.sql"
    assert (migrations / "031_mixed_version_gate.sql").read_text().endswith("SELECT 1;\n")


@pytest.mark.parametrize("conflict", [False, True])
def test_an_isolated_container_name_is_removed_only_after_a_successful_start(
    monkeypatch: pytest.MonkeyPatch, conflict: bool
) -> None:
    import subprocess
    from types import SimpleNamespace

    calls = []
    monkeypatch.setenv("LOOM_CH_CONTAINER", "test-mixed-isolated")
    monkeypatch.setattr(mixed_version, "_free_port", lambda: 18123)
    monkeypatch.setattr(
        mixed_version.httpx, "get", lambda *a, **k: SimpleNamespace(status_code=200)
    )

    def run(cmd, **kwargs):
        calls.append(cmd)
        if conflict and cmd[:2] == ["docker", "run"]:
            raise subprocess.CalledProcessError(125, cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(mixed_version.subprocess, "run", run)
    if conflict:
        with pytest.raises(subprocess.CalledProcessError):
            with mixed_version.clickhouse(False):
                pytest.fail("a failed container start must not yield a store")
        assert len(calls) == 1
    else:
        with mixed_version.clickhouse(False) as port:
            assert port == 18123
        assert calls[-1] == ["docker", "rm", "-f", "test-mixed-isolated"]
    assert calls[0][calls[0].index("--name") + 1] == "test-mixed-isolated"


class _Build:
    """A replica that answers every call with one body and keeps what it was sent."""

    def __init__(self, reply: dict) -> None:
        self.reply = reply
        self.calls: list[tuple[str, dict]] = []

    def call(self, _token: str, op: str, body: dict) -> dict:
        self.calls.append((op, body))
        return self.reply


@pytest.mark.parametrize(
    ("old_reply", "failures"),
    [
        # A base build with no `known_as_of`: today's row, the field named, no coverage.
        ({"found": True, "value": "by N", "ignored_args": ["known_as_of"]}, 0),
        # A base build that reads the history answers as N does.
        ({"found": True, "verdict": "value", "coverage": {"complete": True}}, 0),
        # Today's row with nothing that says the time was not applied.
        ({"found": True, "value": "by N"}, 1),
        # A verdict without the coverage block.
        ({"found": True, "value": "by N", "verdict": "value", "ignored_args": ["known_as_of"]}, 1),
    ],
)
def test_past_time_get_across_checks_what_each_build_answers(
    monkeypatch: pytest.MonkeyPatch, old_reply: dict, failures: int
) -> None:
    monkeypatch.setattr(mixed_version, "mint", lambda _org, _ns: "token")
    old = _Build(old_reply)
    new = _Build({"found": True, "verdict": "value", "coverage": {"complete": True}})
    scenario = mixed_version.Scenario(old, new, new, 0)  # type: ignore[arg-type]
    scenario.past_time_get_across()
    assert len(scenario.failures) == failures, scenario.failures
    for build in (old, new):
        ((op, body),) = build.calls
        assert op == "memory.get" and body["memory_key"] == "facts/N" and body["known_as_of"]
    blind = _Build({"found": True, "value": "by N"})
    scenario = mixed_version.Scenario(old, blind, blind, 0)  # type: ignore[arg-type]
    scenario.past_time_get_across()
    assert scenario.failures[0].startswith("N answers a read at another time")


@pytest.mark.parametrize(
    ("answers", "failures"),
    [
        pytest.param(
            {"N-1": {"results": [], "ignored_args": ["live_sources"]}, "N": "live"}, 0, id="older"
        ),
        pytest.param({"N-1": "live", "N": "live"}, 0, id="both-know-the-field"),
        pytest.param({"N-1": {"results": []}, "N": "live"}, 1, id="silent"),
        pytest.param({"N-1": None, "N": "live"}, 1, id="refused"),
        pytest.param({"N-1": "live", "N": {"live": {"sources": []}}}, 1, id="no-outcome"),
    ],
)
def test_each_build_answers_a_live_selection_or_names_it_in_ignored_args(
    answers: dict[str, object], failures: int
) -> None:
    """Fails when a build that drops the field silently, refuses the request or answers
    no outcome for the named source passes the gate."""
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = dict.fromkeys(answers)  # type: ignore[assignment]
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    bodies = []

    def call(build: str, op: str, body: dict[str, object]) -> dict[str, object]:
        bodies.append((op, body))
        answer = answers[build]
        if answer is None:
            raise AssertionError(f"{build} {op}: 422")
        if answer == "live":
            outcome = {**body["live_sources"][0], "status": "unavailable", "hits": 0}  # type: ignore[index]
            return {"results": [], "live": {"results": [], "sources": [outcome]}}
        return dict(answer)  # type: ignore[call-overload]

    scenario.call = call  # type: ignore[method-assign]
    scenario.live_selection_across()
    assert len(scenario.failures) == failures
    assert {op for op, _ in bodies} == {"knowledge.search"}
    assert all(
        body["live_sources"] == [{"namespace": "mixed", "name": "absent"}] for _, body in bodies
    )
