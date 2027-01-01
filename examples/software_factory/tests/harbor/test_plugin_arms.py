"""Plugin-loaded Loom arms: one frozen solver, the plugin in the Loom image alone, its
settings from the attempt's task env."""

import asyncio
import json
import shlex
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, mock

from harbor.agents.installed.claude_code import ClaudeCode

from examples.software_factory.harbor import study
from examples.software_factory.harbor.native_environment import FACTORY_AGENT, PLUGIN_SETTINGS
from examples.software_factory.harbor.plugin_agent import (
    PLUGIN_DIR,
    FactoryClaudeCode,
    plugin_flags,
)
from examples.software_factory.harbor.project_guidance import guidance
from examples.software_factory.harbor.runtime import tree_sha256

SETTINGS = json.dumps(
    {"pluginConfigs": {"clickhouse-loom": {"options": {"server_url": "http://loom/mcp?mode=code"}}}}
)
LOOM_ENV = {
    "LOOM_BASE_URL": "http://loom:7777",
    "LOOM_API_KEY": "${LOOM_ATTEMPT_TOKEN_3}",
    "LOOM_AUTO_SIGNUP": "off",
    PLUGIN_SETTINGS: SETTINGS,
}


def solver(directory, **kwargs):
    return FactoryClaudeCode(
        logs_dir=Path(directory),
        model_name="anthropic/claude-opus-5-5",
        version="2.1.326",
        extra_env={"HTTPS_PROXY": ""},
        **kwargs,
    )


def set_up(agent, env):
    """Run the solver's setup with Harbor's own setup stubbed; whether it ran."""
    environment = SimpleNamespace(task_env_config=SimpleNamespace(env=env))
    harbor_setup = mock.AsyncMock()
    with mock.patch.object(ClaudeCode, "setup", harbor_setup):
        asyncio.run(agent.setup(environment))
    return harbor_setup.await_count == 1


class FrozenSolver(TestCase):
    def test_a_loom_task_env_joins_the_agent_env_and_loads_the_plugin(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.dict("os.environ", {"LOOM_ATTEMPT_TOKEN_3": "attempt-token"}),
        ):
            agent = solver(directory)
            harbor_flags = agent.build_cli_flags()
            self.assertTrue(set_up(agent, LOOM_ENV))
            env = agent.extra_env
            flags = agent.build_cli_flags()
        # Harbor reads this env for the run and scrubs its secret values afterwards.
        self.assertEqual(env["LOOM_API_KEY"], "attempt-token")
        self.assertEqual(env["LOOM_BASE_URL"], "http://loom:7777")
        self.assertEqual(env["HTTPS_PROXY"], "")
        self.assertNotIn(PLUGIN_SETTINGS, env)
        self.assertEqual(flags, f"{harbor_flags} {plugin_flags(SETTINGS)}".strip())
        words = shlex.split(flags)
        self.assertEqual(words[words.index("--plugin-dir") + 1], PLUGIN_DIR)
        self.assertEqual(json.loads(words[words.index("--settings") + 1]), json.loads(SETTINGS))

    def test_a_baseline_task_runs_harbors_own_command(self):
        with tempfile.TemporaryDirectory() as directory:
            agent = solver(directory)
            harbor = ClaudeCode(
                logs_dir=Path(directory), model_name="anthropic/claude-opus-5-5", version="2.1.326"
            )
            self.assertTrue(set_up(agent, {}))
            self.assertEqual(agent.extra_env, {"HTTPS_PROXY": ""})
            self.assertEqual(agent.build_cli_flags(), harbor.build_cli_flags())
            self.assertNotIn("--plugin-dir", agent.build_cli_flags())

    def test_no_task_replaces_the_solver_env_or_runs_without_its_token(self):
        with tempfile.TemporaryDirectory() as directory:
            agent = solver(directory)
            with self.assertRaisesRegex(ValueError, "HTTPS_PROXY"):
                set_up(agent, {"HTTPS_PROXY": "http://elsewhere"})
            self.assertEqual(agent.extra_env, {"HTTPS_PROXY": ""})
            with mock.patch.dict("os.environ", clear=True), self.assertRaises(ValueError):
                set_up(solver(directory), LOOM_ENV)

    def test_the_study_names_this_solver_and_nothing_else(self):
        plan = {"solver": {"version": "2.1.326"}, "model_id": "m", "attempt_budget_usd": "1.00"}
        agent = study.solver_agent(plan, disable_prompt_caching=False, workspace_ids=())
        self.assertEqual(agent["import_path"], FACTORY_AGENT)
        self.assertNotIn("name", agent)
        # The path Harbor imports names this class, so moving it fails here, not in a trial.
        self.assertEqual(
            FACTORY_AGENT, f"{FactoryClaudeCode.__module__}:{FactoryClaudeCode.__qualname__}"
        )


class PluginImages(TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def test_staged_plugin_drops_tests_and_is_readable_by_every_user(self):
        source = self.root / "source" / study.PLUGIN_SOURCE
        for relative, mode in (
            ("hooks/session.mjs", 0o600),
            ("bin/loom-mcp-headers.mjs", 0o700),
            ("tests/hook.test.mjs", 0o644),
            ("evals/case.json", 0o644),
            ("node_modules/dep/index.js", 0o644),
        ):
            path = source / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x\n")
            path.chmod(mode)
        target = self.root / "loom-plugin"
        study.stage_plugin(target, self.root / "source")
        self.assertEqual(
            sorted(p.relative_to(target).as_posix() for p in target.rglob("*") if p.is_file()),
            ["bin/loom-mcp-headers.mjs", "hooks/session.mjs"],
        )
        self.assertEqual((target / "hooks/session.mjs").stat().st_mode & 0o777, 0o644)
        self.assertEqual((target / "bin/loom-mcp-headers.mjs").stat().st_mode & 0o777, 0o755)
        self.assertEqual((target / "hooks").stat().st_mode & 0o777, 0o755)

    def test_one_plugin_tree_across_every_task_build(self):
        builds = self.root / "builds"
        for task in ("a", "b"):
            tree = builds / task / "agent/loom-plugin"
            tree.mkdir(parents=True)
            (tree / "plugin.json").write_text("{}\n")
        identity = study.plugin_identity(builds)
        self.assertEqual(identity["tree_sha256"], tree_sha256(builds / "a/agent/loom-plugin"))
        version = json.loads(
            (study.ROOT / study.PLUGIN_SOURCE / ".claude-plugin/plugin.json").read_text()
        )
        self.assertEqual(identity["version"], version["version"])
        (builds / "b/agent/loom-plugin/plugin.json").write_text('{"changed": true}\n')
        with self.assertRaisesRegex(PermissionError, "same Loom plugin tree"):
            study.plugin_identity(builds)
        with self.assertRaisesRegex(PermissionError, "same Loom plugin tree"):
            study.plugin_identity(self.root / "no-builds")

    def build(
        self,
        name,
        loom_layers,
        *,
        loom_config=None,
        node="v18.19.0",
        match=None,
        baseline_layers=("l1", "l2", "neutral"),
    ):
        """Run build_image for a native task with Docker stubbed; the Dockerfile and result."""
        folder = self.root / name
        (folder / "workspace").mkdir(parents=True)
        config = {"User": "agent"}
        images = {
            "sha256:dep": {"Id": "sha256:dep", "RepoTags": ["dep:1"]},
            "dep:1": {"Id": "sha256:dep"},
            "sha256:comm": {"RootFS": {"Layers": ["l1", "l2"]}, "Config": config},
            "sha256:loom": {"RootFS": {"Layers": loom_layers}, "Config": loom_config or config},
            "sha256:base": {"RootFS": {"Layers": list(baseline_layers)}, "Config": config},
        }
        with (
            mock.patch.object(study, "_inspect_image", side_effect=images.__getitem__),
            mock.patch.object(
                study,
                "_build_runtime",
                side_effect=lambda _folder, _build, *, network, target: f"sha256:{target[:4]}",
            ),
            mock.patch.object(study, "node_version", return_value=node),
        ):
            image = study.build_image(
                folder,
                "sha256:dep",
                project_instructions=guidance(["src"]),
                build_owned_image=None,
                match=match,
            )
        return (folder / "Dockerfile").read_text(), image

    def test_every_arm_carries_node_and_the_loom_image_adds_the_plugin(self):
        recipe, image = self.build("ok", ["l1", "l2", "plugin", "guidance"])
        # With no measurement the baseline runs the common image.
        self.assertEqual(
            image, {"common": "sha256:comm", "loom": "sha256:loom", "baseline": "sha256:comm"}
        )
        common, rest = recipe.split("FROM common AS loom\n")
        loom, baseline = rest.split("FROM common AS baseline\n")
        install = "apt-get install -y --no-install-recommends nodejs"
        self.assertLess(common.index(install), common.index("USER agent"))
        self.assertEqual(
            loom,
            f"COPY loom-plugin {PLUGIN_DIR}\n"
            "COPY --chown=1000:1000 loom-guidance/CLAUDE.md /workspace/CLAUDE.md\n",
        )
        self.assertEqual(
            baseline, "COPY --chown=1000:1000 neutral-guidance/CLAUDE.md /workspace/CLAUDE.md\n"
        )
        self.assertTrue((self.root / "ok/loom-plugin/hooks").is_dir())
        self.assertFalse((self.root / "ok/loom-plugin/tests").exists())

    def test_the_measurement_builds_the_baseline_with_its_neutral_text(self):
        seen = []

        def match(images, build_baseline):
            seen.append(dict(images))
            return build_baseline("Neutral prose.\n")

        _, image = self.build("neutral", ["l1", "l2", "p", "g"], match=match)
        self.assertEqual(seen, [{"common": "sha256:comm", "loom": "sha256:loom"}])
        self.assertEqual(image["baseline"], "sha256:base")
        text = (self.root / "neutral/neutral-guidance/CLAUDE.md").read_text()
        self.assertEqual(text, "Neutral prose.\n")
        for name, layers in (
            ("none", ["l1", "l2"]),
            ("two", ["l1", "l2", "n", "x"]),
            ("parent", ["l1", "lX", "n"]),
        ):
            with (
                self.subTest(name),
                self.assertRaisesRegex(PermissionError, "only its project instructions"),
            ):
                self.build(
                    "neutral-" + name, ["l1", "l2", "p", "g"], match=match, baseline_layers=layers
                )

    def test_the_loom_image_may_add_only_the_two_layers_and_node_18(self):
        for name, layers, config, node, message in (
            ("one", ["l1", "l2", "guidance"], None, "v18.19.0", "plugin and project"),
            ("three", ["l1", "l2", "p", "g", "x"], None, "v18.19.0", "plugin and project"),
            ("parent", ["l1", "lX", "p", "g"], None, "v18.19.0", "plugin and project"),
            ("config", ["l1", "l2", "p", "g"], {"User": "root"}, "v18.19.0", "plugin and project"),
            ("node", ["l1", "l2", "p", "g"], None, "v16.20.2", "has node v16.20.2"),
        ):
            with self.subTest(name), self.assertRaisesRegex(PermissionError, message):
                self.build(name, layers, loom_config=config, node=node)
