"""Priority pages jump the stale queue, and a keep region survives a refresh."""

from __future__ import annotations

import pathlib
import re
import subprocess

import pytest

from scripts.docs_site import indexnow
from scripts.i18n import site
from scripts.i18n import translate as t

ROOT = t.ROOT


@pytest.fixture
def update_repository(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A tiny git tree, the same shape `tests/unit/test_i18n.py` uses."""
    for args in (
        ("init", "-q"),
        ("config", "user.name", "test"),
        ("config", "user.email", "test@example.test"),
    ):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)
    for source in ("README.md", "docs/a.md", "docs/b.md"):
        path = tmp_path / source
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# Start\n")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "English"], cwd=tmp_path, check=True)
    monkeypatch.setattr(t, "ROOT", tmp_path)


def test_priority_paths_are_tracked_sources_in_the_published_order() -> None:
    listed = t.priority_sources()
    assert listed[:4] == (
        "README.md",
        "docs/index.md",
        "docs/getting-started/quickstart.md",
        "docs/use-cases/loom-lite.md",
    )
    assert listed[-4:] == (
        "docs/features/team-vocabulary.md",
        "docs/features/ontology-files.md",
        "docs/use-cases/memory-linked-to-code.md",
        "docs/features/skills.md",
    )
    guides = [
        "docs/guides/best-memory-mcp-server-for-coding-agents.md",
        "docs/guides/best-code-index-for-coding-agents.md",
        "docs/guides/best-self-hosted-code-graph-for-ai-coding-agents.md",
        "docs/guides/best-knowledge-base-for-ai-coding-agents.md",
        "docs/guides/best-internal-docs-linked-to-code-for-coding-agents.md",
        "docs/guides/stop-ai-agents-from-trusting-stale-memory.md",
        "docs/guides/ontology-for-ai-coding-agents.md",
        "docs/guides/shared-memory-claude-code-codex-cursor.md",
        "docs/guides/software-factory-tools.md",
        "docs/guides/compare-coding-agent-memory.md",
        "docs/guides/knowledge-factory-workflow.md",
        "docs/guides/local-memory-server-without-docker.md",
    ]
    assert list(listed[4:16]) == guides
    assert len(listed) == len(set(listed))
    assert set(listed) <= set(t.sources())


def test_each_rollout_language_has_a_glossary_and_a_site_slot() -> None:
    config = (ROOT / "docs/blume.config.ts").read_text()
    prepare = (ROOT / "docs/scripts/prepare-content.mjs").read_text()
    locales = re.search(r"const locales = \[(.*?)\];", prepare, re.DOTALL)
    assert locales is not None
    prepared = set(re.findall(r'"([^"]+)"', locales.group(1)))
    assert indexnow.LANGUAGES == t.ROLLOUT_LANGUAGES
    assert prepared == set(t.ROLLOUT_LANGUAGES)
    assert set(t.ROLLOUT_LANGUAGES) <= set(site.DOCUMENTATION)
    frame = (ROOT / "docs/components/site-frame-copy.ts").read_text()
    assert 'docs: "Документация"' in frame
    assert "на английском" not in frame
    for lang in t.LANGUAGES:
        assert f'code: "{lang.code}"' in config
        pairs = dict(t.glossary_pairs(lang.code))
        assert pairs["coding agent"]
        assert "memory" in pairs
        system = t.request_system(lang)
        assert "Do not use marketing words." in system
        assert "ClickHouse Loom Lite" in system
        assert pairs["coding agent"] in system
        assert (ROOT / "scripts/i18n/keep" / f"{lang.code}.txt").is_file()


def test_readme_openers_match_the_kept_seed() -> None:
    for lang in t.LANGUAGES:
        seed = (ROOT / "scripts/i18n/keep" / f"{lang.code}.txt").read_text().strip("\n")
        assert seed
        path = ROOT / t.target_path(lang.code, "README.md")
        if not path.is_file():
            continue
        regions = t.KEEP_BLOCK.findall(path.read_text())
        assert regions == [f"<!-- i18n: keep -->\n{seed}\n<!-- /i18n: keep -->\n"]


def test_priority_pages_precede_the_stale_backlog(update_repository: None) -> None:
    root = t.ROOT
    (root / "docs/c.md").write_text("# Start\n")
    subprocess.run(["git", "add", "docs/c.md"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", "c"], cwd=root, check=True, capture_output=True)
    ja = next(lang for lang in t.LANGUAGES if lang.code == "ja")
    present = root / t.target_path("ja", "docs/b.md")
    present.parent.mkdir(parents=True)
    present.write_text(t.header("docs/b.md", ja, t.DEFAULT_MODEL, "0" * 40) + "# 古い\n")
    priority = root / "scripts/i18n/priority.txt"
    priority.parent.mkdir(parents=True)
    priority.write_text("docs/c.md\ndocs/a.md\n")
    selected, deferred = t.batch(False, ["es", "ja"], 100)
    assert deferred == 0
    assert [(source, lang.code) for source, lang in selected] == [
        ("docs/c.md", "es"),
        ("docs/c.md", "ja"),
        ("docs/a.md", "es"),
        ("docs/a.md", "ja"),
        ("docs/b.md", "ja"),
        ("README.md", "es"),
        ("README.md", "ja"),
        ("docs/b.md", "es"),
    ]


def test_a_refresh_copies_the_keep_block_and_skips_its_checks(
    update_repository: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = t.ROOT
    ja = next(lang for lang in t.LANGUAGES if lang.code == "ja")
    seed = root / "scripts/i18n/keep/ja.txt"
    seed.parent.mkdir(parents=True)
    seed.write_text("seed opener\n")
    kept = "<!-- i18n: keep -->\n# Start\n\n1 extra\n<!-- /i18n: keep -->\n"
    previous = root / t.target_path("ja", "README.md")
    previous.parent.mkdir(parents=True)
    previous.write_text("old\n" + kept)
    monkeypatch.setattr(
        t,
        "translate_text",
        lambda text, *_args, **_kwargs: text.replace("# Start", "# 開始"),
    )

    t.translate_page("README.md", ja, None, t.Spend(t.DEFAULT_MODEL, 1))
    written = (root / t.lifecycle.checkpoint_path(t.target_path("ja", "README.md"))).read_text()
    assert kept in written
    assert "seed opener" not in written
    assert written.index(kept) < written.index("# 開始")
    assert "Machine-translated from the [English page]" in written.split("\n\n", 1)[0]


def test_a_readme_without_a_keep_block_takes_the_seed(
    update_repository: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = t.ROOT
    ja = next(lang for lang in t.LANGUAGES if lang.code == "ja")
    seed = root / "scripts/i18n/keep/ja.txt"
    seed.parent.mkdir(parents=True)
    seed.write_text("seed opener\n")
    monkeypatch.setattr(
        t,
        "translate_text",
        lambda text, *_args, **_kwargs: text.replace("# Start", "# 開始"),
    )

    t.translate_page("README.md", ja, None, t.Spend(t.DEFAULT_MODEL, 1))
    written = (root / t.lifecycle.checkpoint_path(t.target_path("ja", "README.md"))).read_text()
    assert "<!-- i18n: keep -->\nseed opener\n<!-- /i18n: keep -->\n" in written
    assert written.index("seed opener") < written.index("# 開始")


def test_a_model_keep_block_is_refused(
    update_repository: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    ja = next(lang for lang in t.LANGUAGES if lang.code == "ja")
    monkeypatch.setattr(
        t,
        "translate_text",
        lambda *_args, **_kwargs: "<!-- i18n: keep -->\n# Start\n<!-- /i18n: keep -->\n",
    )
    with pytest.raises(t.TranslationDiffers):
        t.translate_page("README.md", ja, None, t.Spend(t.DEFAULT_MODEL, 1))
    assert not (t.ROOT / "i18n/.pending").exists()


def test_check_prints_stale_over_total(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(t, "sources", lambda: ("README.md", "docs/a.md"))
    monkeypatch.setattr(t, "stale", lambda *args, **kwargs: [("README.md", t.LANGUAGES[0])])
    monkeypatch.setattr(t.refresh, "plan", lambda: None)
    monkeypatch.setattr(t.refresh, "work", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(t, "orphans", lambda: [])
    monkeypatch.setattr(t.lifecycle, "present_problems", lambda: [])
    assert t.check(skip_stale=True) == 0
    out = capsys.readouterr().out
    assert f"{t.LANGUAGES[0].code} stale=1/2" in out
    assert f"{t.LANGUAGES[1].code} stale=0/2" in out
