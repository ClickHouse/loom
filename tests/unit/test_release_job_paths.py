"""Which release.yml jobs run, worked out from the workflow's own `if:`s.

A small evaluator for the expressions the release workflow uses, with GitHub's
rule that an `if` naming no status function also needs every job upstream to
have succeeded (an implicit `success()`), run over the paths a release takes:
the tag push, recovery on the published tag, a dry run, and a
failed build. Only a published release runs the tag paths for real, so this is
where they are checked before one."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from tests.unit.workflow_expressions import expression_value

ROOT = Path(__file__).resolve().parents[2]
JOBS = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())["jobs"]
STATUS = re.compile(r"\b(success|failure|always|cancelled)\(\)")


def _needs(job: dict) -> list[str]:
    needs = job.get("needs", [])
    return [needs] if isinstance(needs, str) else list(needs)


def _upstream(name: str) -> set[str]:
    seen: set[str] = set()
    todo = _needs(JOBS[name])
    while todo:
        job = todo.pop()
        if job not in seen:
            seen.add(job)
            todo += _needs(JOBS[job])
    return seen


def run(
    *,
    event: str,
    dry_run: bool | None,
    published: bool,
    fail: frozenset[str] = frozenset(),
    prerelease: bool = False,
    pillow: str = "true",
) -> set[str]:
    """The jobs that run, every one that runs succeeding unless named in `fail`. A push
    passes `dry_run=None`, where GitHub's inputs read as null."""
    result: dict[str, str] = {}
    outputs = {
        ("preflight", "outputs.images_published"): "true" if published and not dry_run else "",
        ("version", "outputs.prerelease"): "true" if prerelease else "false",
        # lite.yml's: whether the Pillow release Lite pins is on PyPI.
        ("lite", "outputs.pillow_published"): pillow,
    }
    plain = {"inputs.dry_run": dry_run, "github.event_name": event}

    for name in JOBS:  # the file lists each job after the ones it needs
        direct = set(_needs(JOBS[name]))

        # needs.X.* is defined for a direct need only; on GitHub anything else is null.
        def lookup(job: str, field: str, direct: set[str] = direct) -> str | None:
            if job not in direct:
                return None
            return result[job] if field == "result" else outputs[job, field]

        context = {"N": lookup, "C": plain.__getitem__}
        condition = JOBS[name].get("if", "")
        implicit = not STATUS.search(str(condition))
        ready = all(result[up] == "success" for up in _upstream(name)) if implicit else True
        runs = ready and (not condition or bool(expression_value(str(condition), context)))
        result[name] = ("failure" if name in fail else "success") if runs else "skipped"
    return {name for name, state in result.items() if state != "skipped"}


BUILD = {"version", "preflight", "clickhouse", "build", "verify", "rust-package", "lite"}
REGISTRIES = {
    "pypi",
    "pypi-server",
    "pypi-lite",
    "npm",
    "npm-lite",
    "npm-n8n",
    "mcp-registry",
    "crates-io",
}
RELEASE = {"github-release", "sign-files", "attach-signatures"}
OUTSIDE = {"release-check", "sdk-check"}
PUBLISH = RELEASE | REGISTRIES | OUTSIDE


def test_a_tag_push_builds_tags_and_publishes_to_every_registry() -> None:
    ran = run(event="push", dry_run=None, published=False)
    assert ran == BUILD | {"docker", "docker-tag", "sign", "docker-smoke"} | PUBLISH


def test_recovery_on_the_published_tag_reaches_every_registry() -> None:
    """No image is built, tagged or signed again: their signatures are verified,
    and the registries still publish."""
    ran = run(event="workflow_dispatch", dry_run=False, published=True)
    assert ran == BUILD | {"sign", "docker-smoke"} | PUBLISH


def test_a_dispatch_on_a_tag_whose_images_are_not_out_builds_them_and_publishes() -> None:
    ran = run(event="workflow_dispatch", dry_run=False, published=False)
    assert ran == BUILD | {"docker", "docker-tag", "sign", "docker-smoke"} | PUBLISH


def test_a_prerelease_tag_skips_the_mcp_listing_and_the_stable_crate() -> None:
    ran = run(event="push", dry_run=None, published=False, prerelease=True)
    assert ran == BUILD | {"docker", "docker-tag", "sign", "docker-smoke"} | RELEASE | OUTSIDE | {
        "pypi",
        "npm",
    }


def test_a_dry_run_builds_and_smokes_and_publishes_nothing() -> None:
    ran = run(event="workflow_dispatch", dry_run=True, published=True)
    assert ran == BUILD | {"docker", "docker-smoke"}


@pytest.mark.parametrize(("event", "dry_run"), [("push", None), ("workflow_dispatch", False)])
@pytest.mark.parametrize(
    "failed",
    ["docker", "docker-tag", "sign", "docker-smoke", "verify", "rust-package", "preflight"],
)
def test_a_failure_before_the_release_publishes_nothing(
    failed: str, event: str, dry_run: bool | None
) -> None:
    ran = run(event=event, dry_run=dry_run, published=False, fail=frozenset({failed}))
    assert not ran & PUBLISH


@pytest.mark.parametrize("failed", ["verify", "clickhouse", "preflight"])
def test_a_failure_on_the_published_tag_smokes_and_publishes_nothing(failed: str) -> None:
    ran = run(event="workflow_dispatch", dry_run=False, published=True, fail=frozenset({failed}))
    assert not ran & ({"docker-smoke"} | PUBLISH)


def test_a_tag_push_whose_images_are_published_builds_and_tags_none() -> None:
    """A re-run of every job, or the tag pushed again at the same commit: what is
    out is verified, not signed."""
    ran = run(event="push", dry_run=None, published=True)
    assert ran == BUILD | {"sign", "docker-smoke"} | PUBLISH


@pytest.mark.parametrize(("event", "dry_run"), [("push", None), ("workflow_dispatch", False)])
@pytest.mark.parametrize("failed", ["docker-smoke", "sign"])
def test_a_failed_smoke_or_signature_on_the_published_tag_publishes_nothing(
    failed: str, event: str, dry_run: bool | None
) -> None:
    ran = run(event=event, dry_run=dry_run, published=True, fail=frozenset({failed}))
    assert not ran & PUBLISH


def test_a_dry_run_whose_build_fails_smokes_nothing() -> None:
    ran = run(event="workflow_dispatch", dry_run=True, published=False, fail=frozenset({"docker"}))
    assert "docker-smoke" not in ran


def test_a_failed_release_step_signs_and_publishes_nothing() -> None:
    ran = run(
        event="workflow_dispatch", dry_run=False, published=True, fail=frozenset({"github-release"})
    )
    assert not ran & (PUBLISH - {"github-release"})


@pytest.mark.parametrize("failed", ["sign-files", "attach-signatures"])
def test_a_failed_file_signature_attaches_nothing_and_skips_the_release_check(failed: str) -> None:
    ran = run(event="push", dry_run=None, published=False, fail=frozenset({failed}))
    assert not ran & (({"attach-signatures"} | OUTSIDE | REGISTRIES) - {failed})


@pytest.mark.parametrize("published", [False, True])
@pytest.mark.parametrize(
    ("pillow", "failed"),
    [
        ("false", frozenset()),
        ("unknown", frozenset()),
        ("true", frozenset({"lite"})),
    ],
)
def test_a_final_requires_a_tested_lite_before_publication(
    published: bool, pillow: str, failed: frozenset[str]
) -> None:
    ran = run(
        event="workflow_dispatch", dry_run=False, published=published, pillow=pillow, fail=failed
    )
    assert not ran & (PUBLISH | {"docker-tag"})


@pytest.mark.parametrize("failed", ["pypi-server", "pypi-lite"])
def test_a_failed_lite_upload_holds_both_clients_that_install_it(failed: str) -> None:
    ran = run(event="push", dry_run=None, published=False, fail=frozenset({failed}))
    assert "pypi-server" in ran
    assert ("pypi-lite" in ran) == (failed == "pypi-lite")
    assert not ran & {"pypi", "sdk-check", "npm-lite"}


def test_n8n_waits_for_the_checked_final_and_keeps_its_own_tag() -> None:
    job = JOBS["npm-n8n"]
    assert job["uses"] == "./.github/workflows/n8n-publish.yml"
    called = yaml.safe_load((ROOT / job["uses"]).read_text())
    triggers = called[True]
    assert "workflow_call" in triggers
    assert triggers["push"]["tags"] == ["n8n-v*"]
    assert called["jobs"]["publish"]["environment"] == "npm-n8n"
    assert called["concurrency"]["group"] != "${{ github.workflow }}-${{ github.ref }}"


def test_a_final_publishes_the_tested_pipecat_artifact_after_its_sdk() -> None:
    verify = JOBS["verify"]["steps"]
    publish = JOBS["pypi"]["steps"]
    test = next(s for s in verify if "pipecat-clickhouse-loom/tests" in s.get("run", ""))
    upload, download = [
        next(s for s in steps if s.get("with", {}).get("name") == "pipecat-dist")
        for steps in (verify, publish)
    ]
    sdk, pipecat = [
        s for s in publish if s.get("uses", "").startswith("pypa/gh-action-pypi-publish@")
    ]
    assert verify.index(test) < verify.index(upload)
    assert publish.index(sdk) < publish.index(download) < publish.index(pipecat)
    assert "release/python/*.whl pipecat-dist/*.whl" in test["run"]
    assert upload["with"]["path"] == pipecat["with"]["packages-dir"] == "pipecat-dist/"
    assert download["with"]["path"] == "pipecat-dist"
    assert pipecat["with"]["skip-existing"] is True
    for step in (test, upload, download, pipecat):
        assert step["if"] == "needs.version.outputs.prerelease != 'true'"


def test_a_candidates_sdk_does_not_wait_on_lite() -> None:
    ran = run(
        event="push", dry_run=None, published=False, prerelease=True, fail=frozenset({"lite"})
    )
    assert "pypi" in ran and not ran & {"pypi-server", "pypi-lite", "npm-lite"}


def test_a_failed_outside_check_blocks_registry_publication() -> None:
    ran = run(event="push", dry_run=None, published=False, fail=frozenset({"release-check"}))
    assert not ran & (REGISTRIES | {"sdk-check"})


@pytest.mark.parametrize("failed", ["pypi", "npm"])
def test_a_failed_sdk_publish_blocks_the_outside_sdk_check(failed: str) -> None:
    ran = run(event="push", dry_run=None, published=False, fail=frozenset({failed}))
    assert "sdk-check" not in ran


def test_a_final_publishes_the_verified_crate_through_its_trusted_publisher() -> None:
    job = JOBS["crates-io"]
    assert job["environment"]["name"] == "crates-io"
    assert job["permissions"]["id-token"] == "write"
    assert job["env"]["CRATE_VERSION"] == "${{ needs.rust-package.outputs.version }}"
    auth = next(s for s in job["steps"] if s.get("id") == "crates-auth")
    assert auth["uses"].startswith("rust-lang/crates-io-auth-action@")
    publish = next(s for s in job["steps"] if "cargo publish" in s.get("run", ""))
    assert publish["env"]["CARGO_REGISTRY_TOKEN"] == "${{ steps.crates-auth.outputs.token }}"
    assert publish["if"] == auth["if"] == "steps.existing.outputs.published == 'false'"
    assert "cargo publish --locked --all-features" in publish["run"]


def test_a_failed_crate_publish_still_checks_pypi_and_npm_from_outside() -> None:
    ran = run(event="push", dry_run=None, published=False, fail=frozenset({"crates-io"}))
    assert "sdk-check" in ran
    # The crate is installed from crates.io only once that job passed.
    assert JOBS["sdk-check"]["with"]["rust_sdk_version"].startswith(
        "${{ needs.crates-io.result == 'success' && "
    )
