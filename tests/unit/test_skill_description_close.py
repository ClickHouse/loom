"""`skill.check`, `skill.save` and `loom skill save` report `description_close` when a
draft's 96-character listing description cannot be told apart from another skill the
namespace serves or a built-in skill.

Each test states in its docstring which defect fails it: exact normalized matching,
descriptions that only differ after character 96, semantic matching via calibration's
`instruction_close_threshold` with fallback to exact matching when none holds, skipping
self across revisions, and never naming a skill in a namespace the caller cannot list.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from loom import cli

from server.identity.api.models_skills import SkillCheckInput, SkillFile
from server.identity.app import skill_descriptions as desc_app
from server.identity.app import skills
from server.identity.app.skill_save import handle_skill_save
from server.identity.app.skills import handle_skill_check
from server.identity.domain.skill_descriptions import (
    CODE,
    DESCRIPTION_FINDINGS_MAX,
    ListedSkill,
    description_findings,
    only_differ_after_cut,
    same_listing_words,
)
from server.identity.domain.skill_format import LISTING_DESCRIPTION_CHARS
from server.memory.app.embedder_calibration import CalibrationResult, derive_thresholds
from tests.unit import skill_store
from tests.unit.principals import NAMESPACE, ORG, acting_as, principal
from tests.unit.skill_cli_server import Server as _CliServer
from tests.unit.skill_cli_server import wired
from tests.unit.skill_store import Skills, save_input

ALICE = principal("writer", subject="alice@example.com", service_account=False)
VIEWER = principal("viewer", subject="vera@example.com", service_account=False)
OUTSIDER = principal("writer", namespaces=("elsewhere",), subject="oscar@example.com")

BASE_96 = (
    "Steps to deploy the billing service to staging and production after verifying "
    "the release gates!"
)
assert len(BASE_96) == 96


def _folder(name: str, description: str, *, extra_front: str = "") -> list[SkillFile]:
    front = f"---\nname: {name}\ndescription: {description!r}\n{extra_front}---\n\nFollow steps.\n"
    return [SkillFile(path="SKILL.md", text=front)]


async def _publish(
    store: Skills,
    name: str,
    description: str,
    *,
    namespace: str = NAMESPACE,
    listed: int = 1,
    revision: int = 1,
) -> None:
    existing = [r for r in store.rows if (r["namespace"], r["name"]) == (namespace, name)]
    seq = max((r["seq"] for r in existing), default=0)
    sha = f"{revision:064x}"
    store.add(
        name,
        seq + 1,
        "save",
        revision,
        sha,
        namespace=namespace,
        description=description,
        listed=listed,
    )
    store.add(
        name,
        seq + 2,
        "publish",
        revision,
        sha,
        namespace=namespace,
        description=description,
        listed=listed,
    )


def _close_notes(findings: list[Any]) -> list[Any]:
    return [n for n in findings if n.code == CODE]


@pytest.fixture()
def store(monkeypatch: pytest.MonkeyPatch) -> Skills:
    return skill_store.install(monkeypatch)


# ------------------------------------------------------------------ pure domain


def test_normalization_and_after_cut_rules() -> None:
    """Fails when normalization diverges from instruction sync, when identical full
    descriptions past 96 chars claim to differ after the cut, or when descriptions
    diverging only past char 96 fail to note the cut."""
    assert same_listing_words("Steps to deploy the service!", "  steps  to deploy the service. ")
    assert not same_listing_words("Steps to deploy the service.", "Steps to roll back the service.")
    assert same_listing_words("---", "---")
    assert not same_listing_words("---", "deploy")

    us = f"{BASE_96} Use only in us-east-1."
    eu = f"{BASE_96} Use only in eu-west-1."
    assert only_differ_after_cut(us, eu)
    assert only_differ_after_cut(BASE_96, eu)
    assert not only_differ_after_cut(us, us)
    assert not only_differ_after_cut("Short description.", "Short description.")


def test_domain_findings_skip_self_unlisted_and_cap_results() -> None:
    """Fails when a skill matches itself, when an unlisted draft emits a finding,
    when findings exceed the cap, or when a message quotes description text."""
    secret_phrase = "unique-billing-canary-text"
    peers = [
        ListedSkill(NAMESPACE, "deploy-notes", secret_phrase),
        ListedSkill(NAMESPACE, "deploy-checklist", secret_phrase),
        ListedSkill("", "loom-code", secret_phrase, builtin=True),
    ]
    found = description_findings(NAMESPACE, "deploy-notes", secret_phrase, peers)
    assert len(found) == 2
    assert secret_phrase not in found[0].message
    assert f"`{NAMESPACE}/deploy-checklist`" in found[0].message
    assert "built-in skill `loom-code`" in found[1].message

    # Unlisted draft produces nothing.
    assert description_findings(NAMESPACE, "deploy-notes", secret_phrase, peers, listed=False) == []
    # Missing name or blank description produces nothing.
    assert description_findings(NAMESPACE, "", secret_phrase, peers) == []
    assert description_findings(NAMESPACE, "deploy-notes", "   ", peers) == []

    # Capped at DESCRIPTION_FINDINGS_MAX in deterministic order.
    many = [ListedSkill(NAMESPACE, f"skill-{i:03d}", "Same description.") for i in range(30)]
    capped = description_findings(NAMESPACE, "other", "Same description.", many)
    assert len(capped) == DESCRIPTION_FINDINGS_MAX
    assert f"`{NAMESPACE}/skill-000`" in capped[0].message
    assert f"`{NAMESPACE}/skill-{DESCRIPTION_FINDINGS_MAX - 1:03d}`" in capped[-1].message


# ------------------------------------------------------------------ exact & 96-char cut


async def test_two_skills_sharing_first_96_chars_flag_check_and_save(store: Skills) -> None:
    """Fails when two skills in one namespace sharing their first 96 characters do not
    produce `description_close` on both check and save, when the message omits that they
    only differ after the 96-character cut, or when the finding refuses the save."""
    await _publish(store, "deploy-notes", f"{BASE_96} Applies to us-east-1 clusters.")
    files = _folder("deploy-checklist", f"{BASE_96} Applies to eu-west-1 clusters.")

    with acting_as(ALICE):
        checked = await handle_skill_check(
            SkillCheckInput(org=ORG, namespace=NAMESPACE, files=files)
        )
        saved = await handle_skill_save(save_input(files))

    assert checked.ok and checked.refusals == []
    assert saved.written and saved.refusals == []
    (c_note,) = _close_notes(checked.findings)
    (s_note,) = _close_notes(saved.findings)
    assert c_note == s_note
    assert (c_note.path, c_note.line) == ("SKILL.md", 0)
    assert f"`{NAMESPACE}/deploy-notes`" in c_note.message
    assert f"only differ after the {LISTING_DESCRIPTION_CHARS}-character listing cut" in (
        c_note.message
    )


async def test_identical_short_descriptions_do_not_claim_after_cut_difference(
    store: Skills,
) -> None:
    """Fails when two identical short descriptions (different case/punctuation) fail to
    match or falsely say they only differ after the 96-character cut."""
    await _publish(
        store,
        "deploy-notes",
        "Steps to deploy the billing service to staging and production.",
    )
    files = _folder(
        "deploy-checklist",
        "steps to deploy the billing service to staging and production!",
    )
    with acting_as(ALICE):
        checked = await handle_skill_check(
            SkillCheckInput(org=ORG, namespace=NAMESPACE, files=files)
        )
    (note,) = _close_notes(checked.findings)
    assert f"`{NAMESPACE}/deploy-notes`" in note.message
    assert "only differ after" not in note.message


async def test_matching_builtin_listing_description_produces_finding(store: Skills) -> None:
    """Fails when a team skill whose listing description matches a built-in skill does
    not produce `description_close` naming that built-in."""
    builtin = skills._builtins()["loom-code"]
    files = _folder("my-code-helper", builtin.description)
    with acting_as(ALICE):
        checked = await handle_skill_check(
            SkillCheckInput(org=ORG, namespace=NAMESPACE, files=files)
        )
    (note,) = _close_notes(checked.findings)
    assert "the built-in skill `loom-code`" in note.message


# ------------------------------------------------------------------ semantic close cut


class _FakeEmbedder:
    """Deterministic unit-vector embedder keyed by text substring."""

    def __init__(self, vectors: dict[str, list[float]], *, fail: Exception | None = None) -> None:
        self._vectors = vectors
        self._fail = fail
        self.calls: list[list[str]] = []

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        if self._fail is not None:
            raise self._fail
        out: list[list[float]] = []
        for text in texts:
            vec = next((v for k, v in self._vectors.items() if k in text), [0.0, 1.0])
            out.append(vec)
        return out


async def _fit_passthrough(_embedder: Any, texts: list[str], **_kw: Any) -> list[str]:
    return texts


@pytest.mark.parametrize(
    ("close_cut", "expected"),
    [
        (0.75, True),  # calibrated close cut below cosine 0.8 -> flags paraphrase
        (0.90, False),  # calibrated close cut above cosine 0.8 -> no finding
        (0.0, False),  # calibration without close cut -> falls back to exact matching
        (None, False),  # no calibration -> falls back to exact matching
    ],
)
async def test_reworded_description_uses_calibration_close_cut_and_falls_back(
    store: Skills,
    monkeypatch: pytest.MonkeyPatch,
    close_cut: float | None,
    expected: bool,
) -> None:
    """Fails when a reworded description with the same meaning does not respect
    calibration's `instruction_close_threshold`, or fails to fall back to exact matching
    when calibration is absent or has no close cut."""
    await _publish(
        store,
        "deploy-notes",
        "Steps to deploy the billing service to staging and production.",
    )
    reworded = "How to release the billing API into staging and prod environments."
    # Cosine between [1.0, 0.0] and [0.8, 0.6] is 0.8.
    embedder = _FakeEmbedder(
        {
            "deploy the billing service": [1.0, 0.0],
            "release the billing API": [0.8, 0.6],
        }
    )
    cal: CalibrationResult | None = (
        replace(
            derive_thresholds([0.85], [0.5], [0.1], embedder_model="test-model"),
            instruction_close_threshold=close_cut,
        )
        if close_cut is not None
        else None
    )

    async def resolve_cal(_org: str, _ns: str) -> CalibrationResult | None:
        return cal

    monkeypatch.setattr(desc_app, "no_semantic_embedder", lambda: False)
    monkeypatch.setattr(desc_app, "get_embedder", lambda: embedder)
    monkeypatch.setattr(desc_app, "fit_inputs", _fit_passthrough)
    monkeypatch.setattr(desc_app, "resolve_calibration", resolve_cal)

    files = _folder("deploy-checklist", reworded)
    with acting_as(ALICE):
        checked = await handle_skill_check(
            SkillCheckInput(org=ORG, namespace=NAMESPACE, files=files)
        )
        saved = await handle_skill_save(save_input(files))

    c_found = _close_notes(checked.findings)
    s_found = _close_notes(saved.findings)
    if expected:
        (note,) = c_found
        assert note == s_found[0]
        assert f"`{NAMESPACE}/deploy-notes`" in note.message
        assert "close in meaning" in note.message
        assert "only differ after" not in note.message
    else:
        assert c_found == [] and s_found == []
        if close_cut is None or close_cut == 0.0:
            # No close cut => never calls the embedder.
            assert embedder.calls == []

    # Exact matching still fires when calibration is absent.
    if close_cut is None:
        exact_files = _folder(
            "deploy-dup", "Steps to deploy the billing service to staging and production."
        )
        with acting_as(ALICE):
            exact_out = await handle_skill_check(
                SkillCheckInput(org=ORG, namespace=NAMESPACE, files=exact_files)
            )
        assert len(_close_notes(exact_out.findings)) == 1


async def test_embedder_failure_falls_back_to_exact_matching(
    store: Skills, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an embedder timeout or error fails `skill.check` or drops exact matches."""
    await _publish(store, "deploy-notes", "Steps to deploy the billing service.")
    await _publish(store, "rollout-guide", "How to push billing changes live.")
    embedder = _FakeEmbedder({}, fail=TimeoutError("embedder timed out"))
    cal = replace(
        derive_thresholds([0.85], [0.5], [0.1], embedder_model="test-model"),
        instruction_close_threshold=0.7,
    )

    async def resolve_cal(_org: str, _ns: str) -> CalibrationResult | None:
        return cal

    monkeypatch.setattr(desc_app, "no_semantic_embedder", lambda: False)
    monkeypatch.setattr(desc_app, "get_embedder", lambda: embedder)
    monkeypatch.setattr(desc_app, "fit_inputs", _fit_passthrough)
    monkeypatch.setattr(desc_app, "resolve_calibration", resolve_cal)

    files = _folder("deploy-checklist", "Steps to deploy the billing service.")
    with acting_as(ALICE):
        checked = await handle_skill_check(
            SkillCheckInput(org=ORG, namespace=NAMESPACE, files=files)
        )
    assert checked.ok
    (note,) = _close_notes(checked.findings)
    assert f"`{NAMESPACE}/deploy-notes`" in note.message


# ------------------------------------------------------------------ self & visibility


async def test_same_skill_across_revisions_produces_nothing(store: Skills) -> None:
    """Fails when checking or saving a new revision of an already-published skill flags
    itself with `description_close`."""
    desc = "Steps to deploy the billing service to staging and production."
    await _publish(store, "deploy-notes", desc, revision=1)
    files = _folder("deploy-notes", desc)

    with acting_as(ALICE):
        checked = await handle_skill_check(
            SkillCheckInput(org=ORG, namespace=NAMESPACE, files=files)
        )
        saved = await handle_skill_save(save_input(files, expected_revision=1))

    assert _close_notes(checked.findings) == []
    assert _close_notes(saved.findings) == []


async def test_never_names_skill_in_namespace_caller_cannot_list_or_unserved(store: Skills) -> None:
    """Fails when `description_close` leaks a skill from another namespace the caller
    cannot list, leaks a skill in the addressed namespace when the caller lacks `viewer`,
    or leaks an unpublished draft, archived skill, or unlisted skill."""
    desc = "Steps to deploy the billing service to staging and production."
    # Published skill in a different namespace the caller cannot list.
    await _publish(store, "secret-deploy", desc, namespace="secret-ns")
    # Unpublished draft in the caller's namespace.
    store.add("draft-only", 1, "save", 1, "a" * 64, description=desc, listed=1)
    # Archived skill in the caller's namespace.
    await _publish(store, "archived-deploy", desc)
    store.add("archived-deploy", 3, "archive", 1, "")
    # Unlisted (`disable-model-invocation: true`) published skill.
    await _publish(store, "hidden-deploy", desc, listed=0)

    files = _folder("deploy-checklist", desc)
    with acting_as(VIEWER):
        checked = await handle_skill_check(
            SkillCheckInput(org=ORG, namespace=NAMESPACE, files=files)
        )
    assert _close_notes(checked.findings) == []

    # Now publish a real listed skill in `NAMESPACE`. A caller with `VIEWER` sees it;
    # an outsider who cannot list `NAMESPACE` never learns its name or triggers a read.
    await _publish(store, "deploy-notes", desc)
    store.last_asked.clear()
    with acting_as(OUTSIDER):
        outsider_out = await handle_skill_check(
            SkillCheckInput(org=ORG, namespace=NAMESPACE, files=files)
        )
    assert _close_notes(outsider_out.findings) == []
    assert store.last_asked == []

    with acting_as(VIEWER):
        viewer_out = await handle_skill_check(
            SkillCheckInput(org=ORG, namespace=NAMESPACE, files=files)
        )
    (note,) = _close_notes(viewer_out.findings)
    assert f"`{NAMESPACE}/deploy-notes`" in note.message
    assert "secret-ns" not in note.message

    # A draft with `disable-model-invocation: true` has no listing line and produces nothing.
    hidden_draft = _folder("deploy-manual", desc, extra_front="disable-model-invocation: true\n")
    with acting_as(ALICE):
        hidden_out = await handle_skill_check(
            SkillCheckInput(org=ORG, namespace=NAMESPACE, files=hidden_draft)
        )
    assert _close_notes(hidden_out.findings) == []


# ------------------------------------------------------------------ CLI check & save plan


def test_cli_check_and_save_plan_print_description_close(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `loom skill check` or the plan of `loom skill save` omits
    `description_close` from its printed findings."""
    server: _CliServer = wired(monkeypatch, tmp_path)
    desc = f"{BASE_96} Applies to staging."
    server.store.add(
        "deploy-notes",
        1,
        "save",
        1,
        "1" * 64,
        org="dev",
        namespace="team",
        description=desc,
        listed=1,
    )
    server.store.add(
        "deploy-notes",
        2,
        "publish",
        1,
        "1" * 64,
        org="dev",
        namespace="team",
        description=desc,
        listed=1,
    )

    root = tmp_path / "deploy-checklist"
    root.mkdir()
    (root / "SKILL.md").write_text(
        f"---\nname: deploy-checklist\ndescription: '{BASE_96} Applies to production.'\n---\n\nRun.\n"
    )

    assert cli.main(["skill", "check", str(root), "--namespace", "team"]) == 0
    check_out = capsys.readouterr().out
    assert "finding    description_close" in check_out
    assert "team/deploy-notes" in check_out
    assert "only differ after the 96-character listing cut" in check_out

    assert cli.main(["skill", "save", str(root), "--namespace", "team"]) == 0
    plan_out = capsys.readouterr().out
    assert "finding    description_close" in plan_out
    assert "team/deploy-notes" in plan_out
    assert "nothing was saved." in plan_out
