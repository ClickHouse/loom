"""Treatment configuration: the Loom plugin's settings and one frozen coding agent."""

import hashlib
import json
import tempfile
import tomllib
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import httpx

from examples.software_factory.factory.model import digest
from examples.software_factory.harbor import study
from examples.software_factory.harbor.arms import PRIMARY
from examples.software_factory.harbor.fairness import (
    audit_fairness,
    native_mcp_available,
    plugin_plane,
    plugin_treatment,
)
from examples.software_factory.harbor.index import TABLES
from examples.software_factory.harbor.mcp_qualification import (
    plugin_scope,
    qualified_catalog,
    qualify,
)
from examples.software_factory.harbor.native_environment import (
    FACTORY_AGENT,
    PLUGIN_SETTINGS,
    agent_settings,
    attempt_env,
    env_settings,
)
from examples.software_factory.harbor.project_guidance import guidance, stage, task_instruction
from examples.software_factory.harbor.runtime import read, tree_sha256, write

ORIGIN = "https://github.com/pallets/flask"
# The plugin's repository id for the origin: sha256("github.com/pallets/flask")[:10].
REMOTE = (ORIGIN, "repo:e6a2a5891b")
FLASK_ROW = {"org": "org", "namespace": "code", "repo": "pallets/flask", "readable": True}
PLUGIN_FLAGS = (
    "loom_plugin_loaded",
    "loom_code_skill_loaded",
    "loom_memory_skill_loaded",
    "loom_primer_delivered",
)


def plugin_server(responses, rows=(FLASK_ROW,), seen=None):
    """A mock Loom: `code.repos` answers `rows`, the MCP endpoint `responses`."""

    def serve(request):
        if seen is not None:
            seen.append(request)
        if request.url.path == "/v1/code.repos":
            return httpx.Response(200, json={"repos": list(rows)})
        data = json.loads(request.content)
        if "id" not in data:
            return httpx.Response(202)
        return httpx.Response(200, json={"id": data["id"], "result": responses[data["method"]]})

    return httpx.Client(transport=httpx.MockTransport(serve))


class NativeTreatment(TestCase):
    def test_manual_judge_requires_a_complete_fairness_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "study"
            root.mkdir()
            protocol = {"output_root": str(root), "schedule": [{"order": 0}], "model_id": "model"}
            path = root / "protocol.json"
            write(path, protocol)
            write(root / "live-attempts.json", [])
            write(root.parent / "launch.json", {"budget_usd": 1, "source_root": directory})
            (root.parent / "spending.jsonl").touch()
            receipt = {"protocol_sha256": digest(protocol), "attempts": [{"order": 0}]}
            for audit in (
                None,
                {**receipt, "passed": False},
                {**receipt, "passed": True, "attempts": []},
                {**receipt, "passed": True, "protocol_sha256": "another-protocol"},
            ):
                if audit is not None:
                    write(root / "fairness-audit.json", audit)
                with (
                    self.subTest(audit=audit),
                    patch("sys.argv", ["study", "judge", "--protocol", str(path)]),
                    patch.object(study, "verify"),
                    patch.object(study, "Spending"),
                    patch.object(study, "native_model"),
                    patch.object(study, "export", return_value={}),
                    patch.object(study, "run_judging") as judge,
                    self.assertRaisesRegex(PermissionError, "fairness-audit.json"),
                ):
                    study.main()
                judge.assert_not_called()

    def test_native_mcp_availability_requires_startup_evidence(self):
        for configured, status, tools, passed in (
            (True, "connected", 23, True),
            (True, "connected", 0, False),
            (True, "failed", 23, False),
            (True, "disabled", 0, False),
            (True, None, None, False),
            (False, "disabled", 0, True),
            (False, "connected", 23, False),
            (False, "disabled", False, False),
        ):
            with self.subTest(configured=configured, status=status, tools=tools):
                result = {
                    "loom_connection_at_start": status,
                    "loom_tools_advertised": tools,
                    "first_loom_source_result_event_main": None,
                }
                self.assertIs(native_mcp_available(result, configured=configured), passed)

    def test_mcp_startup_counts_measure_advertised_bytes_and_loading_hints(self):
        instructions = "Use loom_code_grep for café"
        eager = {
            "name": "loom_code_grep",
            "description": "Find café",
            "_meta": {"anthropic/alwaysLoad": True},
        }
        tools = [eager, {"name": "loom_code_symbol"}, {"name": "loom_code_search"}]
        responses = {
            "initialize": {"protocolVersion": "2025-03-26", "instructions": instructions},
            "tools/list": {"tools": tools},
            "tools/call": {"content": [{"text": "src/flask/blueprints.py"}]},
        }

        binding = {"org": "org", "code_namespace": "code", "memory_namespace": None}
        seen = []
        with plugin_server(responses, seen=seen) as client:
            receipt = qualify(
                client, "http://mock", "mock-token", binding, remote=REMOTE, mode="code"
            )
        lookup, *calls = seen
        self.assertEqual(json.loads(lookup.content), {"repos": ["github.com/pallets/flask"]})
        for call in calls:
            self.assertEqual(
                str(call.url), "http://mock/mcp?toolset=coding&schema_profile=plugin&mode=code"
            )
            self.assertEqual(call.headers["X-Loom-Code-Scope"], "org/code")
            self.assertEqual(call.headers["X-Loom-Tool-Loading"], "on-demand")
            self.assertEqual(call.headers["X-Loom-Client"], "claude-code")
            self.assertEqual(call.headers["X-Loom-Repo"], "repo:e6a2a5891b")
            self.assertEqual(call.headers["X-Loom-Call-Origin"], "tool")
            self.assertEqual(call.headers["X-Loom-Caller-Type"], "agent")
            self.assertEqual(call.headers["Authorization"], "Bearer mock-token")
        self.assertEqual(receipt["plane"], "code")
        self.assertEqual(receipt["instructions_chars"], len(instructions))
        self.assertEqual(receipt["loom_mcp_instruction_bytes"], len(instructions.encode()))
        self.assertEqual(receipt["loom_mcp_upfront_hint_tool_count"], 1)
        self.assertEqual(
            receipt["loom_mcp_upfront_hint_descriptor_bytes"],
            len(json.dumps(eager, ensure_ascii=False, separators=(",", ":")).encode()),
        )
        self.assertEqual(
            receipt["loom_mcp_catalog_bytes"],
            len(json.dumps(tools, ensure_ascii=False, separators=(",", ":")).encode()),
        )

    def test_plugin_scope_is_the_one_readable_entry_for_the_origin(self):
        closed = {**FLASK_ROW, "namespace": "other", "readable": False}
        click = {**FLASK_ROW, "namespace": "click", "repo": "github.com/pallets/click"}
        for origin, stated in (
            (ORIGIN, "github.com/pallets/flask"),
            ("git@github.com:Pallets/Flask.git", "github.com/pallets/flask"),
            ("https://git.example.com/pallets/flask/", "pallets/flask"),
            # The plugin names a github.com remote with its host only in a URL or
            # scp form whose path is the owner and the name.
            ("github.com/pallets/flask", "pallets/flask"),
            ("ssh://git@ssh.github.com:443/pallets/flask.git", "github.com/pallets/flask"),
        ):
            seen = []
            with (
                self.subTest(origin=origin),
                plugin_server({}, (FLASK_ROW, closed, click), seen) as client,
            ):
                self.assertEqual(
                    plugin_scope(client, "http://mock", "token", origin),
                    {"org": "org", "code_namespace": "code"},
                )
                self.assertEqual(json.loads(seen[0].content), {"repos": [stated]})
        for rows in ((), (click,), (FLASK_ROW, {**FLASK_ROW, "namespace": "second"})):
            with (
                self.subTest(rows=rows),
                plugin_server({}, rows=rows) as client,
                self.assertRaisesRegex(PermissionError, "exactly one code scope"),
            ):
                plugin_scope(client, "http://mock", "token", ORIGIN)
        binding = {"org": "org", "code_namespace": "another", "memory_namespace": None}
        with (
            plugin_server({}) as client,
            self.assertRaisesRegex(PermissionError, "another code scope"),
        ):
            qualify(client, "http://mock", "token", binding, remote=REMOTE, mode=None)

    def test_one_qualified_catalog_per_plugin_plane(self):
        code = {"plane": "code", "tools_sha256": "a" * 64}
        both = {"plane": "both", "tools_sha256": "b" * 64}
        self.assertEqual(
            qualified_catalog({"1": code, "2": both, "4": code, "5": both}),
            {
                "schema_profile": "plugin",
                "tool_catalog_sha256": {"both": "b" * 64, "code": "a" * 64},
            },
        )
        with self.assertRaisesRegex(PermissionError, "different catalogs"):
            qualified_catalog({"1": code, "4": {**code, "tools_sha256": "c" * 64}})

    def test_baseline_has_no_plugin_env_and_loom_arms_get_the_plugins(self):
        protocol = {"loom_url": "http://owned-loom:7777"}
        baseline = {"order": 0, "mode": "baseline", "memory_enabled": False}
        code = {"order": 1, "mode": "natural", "memory_enabled": False}
        memory = {"order": 2, "mode": "natural", "memory_enabled": True}
        bindings = {
            1: {"org": "org", "code_namespace": "code", "memory_namespace": None},
            2: {"org": "org", "code_namespace": "code", "memory_namespace": "mem"},
        }
        with patch(
            "examples.software_factory.harbor.native_environment.binding_for",
            side_effect=lambda _, slot: bindings[slot["order"]],
        ):
            self.assertEqual(attempt_env(protocol, baseline), {})
            self.assertEqual(env_settings(protocol, baseline), "")
            code_env, memory_env = attempt_env(protocol, code), attempt_env(protocol, memory)
            written = tomllib.loads(env_settings(protocol, memory))["environment"]["env"]
        self.assertEqual(written, memory_env)
        for env, token in (
            (code_env, "${LOOM_ATTEMPT_TOKEN_1}"),
            (memory_env, "${LOOM_ATTEMPT_TOKEN_2}"),
        ):
            self.assertEqual(env["LOOM_BASE_URL"], "http://owned-loom:7777")
            self.assertEqual(env["LOOM_API_KEY"], token)
            self.assertEqual(env["LOOM_ORG"], "org")
            self.assertEqual(env["LOOM_AUTO_SIGNUP"], "off")
            # No later session reads an attempt's namespace; the corrections study
            # measures session memory.
            self.assertEqual(env["LOOM_SESSION_MEMORY"], "off")
        self.assertNotIn("LOOM_NAMESPACE", code_env)
        self.assertEqual(memory_env["LOOM_NAMESPACE"], "mem")
        endpoint = "http://owned-loom:7777/mcp?toolset=coding&schema_profile=plugin"
        for env, url in ((code_env, endpoint + "&mode=code"), (memory_env, endpoint)):
            settings = json.loads(env[PLUGIN_SETTINGS])
            self.assertEqual(
                settings, {"pluginConfigs": {"clickhouse-loom": {"options": {"server_url": url}}}}
            )
        for slot in (baseline, code):
            settings = tomllib.loads(agent_settings(protocol, slot))["agent"]
            self.assertEqual(settings["user"], "agent")
            self.assertEqual(set(settings) - {"network_mode", "allowed_hosts"}, {"user"})

    def test_a_session_lists_only_its_planes_loom_tools(self):
        code = {"tool_names": ["loom_code_grep", "loom_code_search"]}
        for names, expected in (
            (["loom_code_grep"], True),
            # Listing no Loom tool is native_mcp_available's refusal, not this one's.
            ([], True),
            (["loom_code_grep", "loom_memory_set"], False),
            (None, False),
        ):
            with self.subTest(names=names):
                self.assertIs(plugin_plane({"loom_tool_names": names}, code), expected)
        self.assertIs(plugin_plane({"loom_tool_names": ["loom_code_grep"]}, {}), False)

    def test_plugin_treatment_needs_every_flag_and_the_frozen_tree(self):
        with tempfile.TemporaryDirectory() as directory:
            tree = Path(directory)
            (tree / "hooks").mkdir()
            (tree / "hooks/session.mjs").write_text("export {}\n")
            frozen = {"tree_sha256": tree_sha256(tree)}
            loaded = dict.fromkeys(PLUGIN_FLAGS, True)
            absent = dict.fromkeys(PLUGIN_FLAGS, False)

            def treated(result, *, loaded, memory=True):
                return plugin_treatment(result, tree, frozen, loaded=loaded, memory=memory)

            self.assertIs(treated(loaded, loaded=True), True)
            self.assertIs(treated(absent, loaded=False, memory=False), True)
            self.assertIs(treated(absent, loaded=True), False)
            self.assertIs(treated(loaded, loaded=False, memory=False), False)
            for flag in PLUGIN_FLAGS:
                for value in (False, None):
                    with self.subTest(flag=flag, value=value):
                        self.assertIs(treated({**loaded, flag: value}, loaded=True), False)
            # The plugin prints no primer for a code-only session whose connection carries
            # the code scope, and a scope line when its lookup was slower: either passes.
            for primer in (False, True):
                with self.subTest(primer=primer):
                    code_only = {**loaded, "loom_primer_delivered": primer}
                    self.assertIs(treated(code_only, loaded=True, memory=False), True)
            self.assertIs(treated({**absent, "loom_primer_delivered": True}, loaded=False), False)
            (tree / "hooks/session.mjs").write_text("export const changed = 1\n")
            self.assertIs(treated(loaded, loaded=True), False)


class PublicPromptBytes(TestCase):
    def test_auditor_keeps_crlf_and_rejects_changed_prompts_and_solver_options(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task = root / "tasks/slot-00"
            task.mkdir(parents=True)
            (task / "task.toml").write_text('[environment]\ndocker_image = "pinned-image"\n')
            trial = root / "trial"
            (trial / "agent").mkdir(parents=True)
            write(trial / "agent/trajectory.json", {})
            write(
                trial / "result.json",
                {
                    "config": {
                        "agent": {
                            "import_path": FACTORY_AGENT,
                            "model_name": "claude-sonnet-5-5",
                            "kwargs": {"version": "pinned", "max_budget_usd": "0.6"},
                        }
                    }
                },
            )
            problem = "Original issue\r\nKeep the issue unchanged.\r\n"
            manifest = root / "history.json"
            write(manifest, {"tasks": [{"task_id": "task", "problem": problem}]})
            snapshot = [{"table": table, "scopes": []} for table in TABLES]
            for name in (
                "index-content.json",
                "live-index-before-00.json",
                "live-index-after-00.json",
            ):
                write(root / name, snapshot)
            certificate = root / "index-certificate.json"
            write(certificate, {"schema_version": 1, "scopes": {}})
            instructions = guidance(["src"])
            workspace = root / "builds/task/agent/workspace"
            workspace.mkdir(parents=True)
            stage(workspace, workspace.parent / "loom-guidance", instructions)
            plugin = workspace.parent / "loom-plugin"
            plugin.mkdir()
            (plugin / "plugin.json").write_text("{}\n")
            slot = {
                "order": 0,
                "task_id": "task",
                "arm": "baseline",
                "mode": "baseline",
                "index_tier": None,
                "memory_enabled": False,
                "repeat": 0,
            }
            protocol = {
                "controller": "harbor",
                "harbor_version": "0.27.0",
                "output_root": str(root),
                "schedule": [slot],
                "schedule_sha256": digest([slot]),
                "model_id": "claude-sonnet-5-5",
                "index_tier": "per-arm",
                "solver": {"version": "pinned"},
                "attempt_budget_usd": "0.6",
                "project_guidance": instructions,
                "loom_plugin": {"version": "1.0.0", "tree_sha256": tree_sha256(plugin)},
                "files": {str(manifest): hashlib.sha256(manifest.read_bytes()).hexdigest()},
                "historical_manifest": str(manifest),
                "index_certificate_file": str(certificate),
                "index_certificate_sha256": hashlib.sha256(certificate.read_bytes()).hexdigest(),
                "index_content_file": str(root / "index-content.json"),
                "index_content_sha256": digest(snapshot),
                "tasks": {"task": {"base_commit": "a" * 40}},
                "harbor_images": {
                    "task": {"agent": {"baseline": "pinned-image", "loom": "loom-image"}}
                },
                "attempt_scopes": {
                    "0": {
                        "task_id": "task",
                        "index_tier": None,
                        "base_commit": "a" * 40,
                        "org": "-",
                        "code_namespace": "-",
                    }
                },
            }
            entries = [
                {
                    "order": 0,
                    "result": {
                        "harbor_trial": str(trial),
                        "loom_connection_at_start": "disabled",
                        "loom_tools_advertised": 0,
                        **dict.fromkeys(PLUGIN_FLAGS, False),
                    },
                }
            ]
            billing = {"attempts": {"0": {"proof_status": "known"}}}
            for candidate, expected in (
                (task_instruction(problem).encode("utf-8"), True),
                (task_instruction(problem.replace("\r\n", "\n")).encode("utf-8"), False),
                (task_instruction(problem.replace("unchanged", "changed")).encode("utf-8"), False),
                (problem.encode("utf-8"), False),
                (task_instruction(problem).replace("evaluator", "reviewer").encode("utf-8"), False),
            ):
                with self.subTest(candidate=candidate):
                    (task / "instruction.md").write_bytes(candidate)
                    receipt = audit_fairness(protocol, entries, billing=billing)
                    self.assertIs(receipt["attempts"][0]["public_prompt"], expected)
                    self.assertIs(receipt["passed"], expected)
                    for name, value in receipt["attempts"][0].items():
                        if name not in {"order", "public_prompt", "passed"}:
                            self.assertIs(value, True, name)
            # A trial that ran without the frozen cap is not the same solver.
            (task / "instruction.md").write_bytes(task_instruction(problem).encode("utf-8"))
            uncapped = read(trial / "result.json")
            uncapped["config"]["agent"]["kwargs"].pop("max_budget_usd")
            write(trial / "result.json", uncapped)
            receipt = audit_fairness(protocol, entries, billing=billing)
            self.assertIs(receipt["attempts"][0]["same_solver_options"], False)
            self.assertIs(receipt["passed"], False)
            # Harbor's own agent by name is not the frozen solver.
            native = read(trial / "result.json")
            native["config"]["agent"] = {
                **read(trial / "result.json")["config"]["agent"],
                "name": "claude-code",
            }
            native["config"]["agent"]["kwargs"]["max_budget_usd"] = "0.6"
            native["config"]["agent"].pop("import_path")
            write(trial / "result.json", native)
            receipt = audit_fairness(protocol, entries, billing=billing)
            self.assertIs(receipt["attempts"][0]["frozen_solver"], False)
            self.assertIs(receipt["attempts"][0]["same_solver_options"], True)
            # A task that declares its own MCP server or plugin env is not the baseline's.
            native["config"]["agent"] = {**native["config"]["agent"], "import_path": FACTORY_AGENT}
            native["config"]["agent"].pop("name")
            write(trial / "result.json", native)
            for extra in (
                '[[environment.mcp_servers]]\nname = "loom"\n',
                '[environment.env]\nLOOM_BASE_URL = "http://loom"\n',
            ):
                with self.subTest(extra=extra):
                    (task / "task.toml").write_text(
                        '[environment]\ndocker_image = "pinned-image"\n' + extra
                    )
                    receipt = audit_fairness(protocol, entries, billing=billing)
                    self.assertIs(receipt["attempts"][0]["plugin_env"], False)
                    self.assertIs(receipt["passed"], False)
            # A baseline attempt that loaded the plugin is not a baseline.
            (task / "task.toml").write_text('[environment]\ndocker_image = "pinned-image"\n')
            loaded = [
                {**entries[0], "result": {**entries[0]["result"], "loom_plugin_loaded": True}}
            ]
            receipt = audit_fairness(protocol, loaded, billing=billing)
            self.assertIs(receipt["attempts"][0]["plugin_treatment"], False)
            self.assertIs(audit_fairness(protocol, entries, billing=billing)["passed"], True)


class LoomAttemptAudit(TestCase):
    """The audit's rows for a Loom attempt, wired as a code-only attempt runs: its task
    env, image, plugin flags and tree, its plane's catalog and its startup state."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.slot = {
            "order": 0,
            "task_id": "task",
            "arm": "loom-scip",
            "repeat": 0,
            **PRIMARY["loom-scip"].identity(),
        }
        scope = {"org": "org", "namespace": "code"}
        snapshot = [{"table": table, "scopes": [{**scope, "rows": 1}]} for table in TABLES]
        for name in ("index-content.json", "live-index-before-00.json", "live-index-after-00.json"):
            write(root / name, snapshot)
        certified = {
            "source_scope": {"roots": ["src"], "verified": True, "base_commit": "a" * 40},
            "compiler_rows": {"scip": 1},
        }
        certificate = root / "index-certificate.json"
        write(
            certificate,
            {
                "schema_version": 1,
                "scopes": {
                    "task:scip": {
                        **scope,
                        "repo": "pallets/flask",
                        "git_head": "a" * 40,
                        "build_commit": "b" * 40,
                        **certified,
                    }
                },
            },
        )
        attempts = {
            "0": {"plane": "code", "tools_sha256": "c" * 64, "tool_names": ["loom_code_grep"]}
        }
        qualification = root / "mcp-qualification.json"
        write(qualification, {"attempts": attempts})
        problem = "Original issue\n"
        manifest = root / "history.json"
        write(manifest, {"tasks": [{"task_id": "task", "problem": problem}]})
        instructions = guidance(["src"])
        workspace = root / "builds/task/agent/workspace"
        workspace.mkdir(parents=True)
        stage(workspace, workspace.parent / "loom-guidance", instructions)
        plugin = workspace.parent / "loom-plugin"
        plugin.mkdir()
        (plugin / "plugin.json").write_text("{}\n")
        self.protocol = {
            "controller": "harbor",
            "harbor_version": "0.27.0",
            "output_root": str(root),
            "schedule": [self.slot],
            "schedule_sha256": digest([self.slot]),
            "model_id": "claude-sonnet-5-5",
            "index_tier": "per-arm",
            "solver": {"version": "pinned"},
            "attempt_budget_usd": "0.6",
            "loom_url": "http://loom",
            "server_commit": "b" * 40,
            "project_guidance": instructions,
            "loom_plugin": {"version": "1.0.0", "tree_sha256": tree_sha256(plugin)},
            "loom_mcp": qualified_catalog(attempts),
            "mcp_qualification_file": str(qualification),
            "public_inputs": {
                str(qualification): hashlib.sha256(qualification.read_bytes()).hexdigest()
            },
            "public_reproduction": {"loom_mcp": qualified_catalog(attempts)},
            "files": {str(manifest): hashlib.sha256(manifest.read_bytes()).hexdigest()},
            "historical_manifest": str(manifest),
            "index_certificate_file": str(certificate),
            "index_certificate_sha256": hashlib.sha256(certificate.read_bytes()).hexdigest(),
            "index_content_file": str(root / "index-content.json"),
            "index_content_sha256": digest(snapshot),
            "tasks": {"task": {"base_commit": "a" * 40, "repository": "pallets/flask"}},
            "harbor_images": {
                "task": {"agent": {"baseline": "pinned-image", "loom": "loom-image"}}
            },
            "attempt_scopes": {
                "0": {
                    "task_id": "task",
                    "index_tier": "scip",
                    "base_commit": "a" * 40,
                    "org": "org",
                    "code_namespace": "code",
                    "memory_namespace": None,
                    "memory_history_sha256": None,
                    "token_file": str(root / "0.token"),
                    "repository_tag": "repo:0123456789",
                    **certified,
                }
            },
        }
        task = root / "tasks/slot-00"
        task.mkdir(parents=True)
        (task / "instruction.md").write_text(task_instruction(problem))
        self.task_toml = task / "task.toml"
        self.write_task("loom-image", attempt_env(self.protocol, self.slot))
        trial = root / "trial"
        (trial / "agent").mkdir(parents=True)
        write(trial / "agent/trajectory.json", {})
        write(
            trial / "result.json",
            {
                "config": {
                    "agent": {
                        "import_path": FACTORY_AGENT,
                        "model_name": "claude-sonnet-5-5",
                        "kwargs": {"version": "pinned", "max_budget_usd": "0.6"},
                    }
                }
            },
        )
        self.result = {
            "harbor_trial": str(trial),
            "loom_connection_at_start": "connected",
            "loom_tools_advertised": 1,
            "loom_tool_names": ["loom_code_grep"],
            **dict.fromkeys(PLUGIN_FLAGS[:3], True),
        }

    def write_task(self, image, env):
        self.task_toml.write_text(
            f'[environment]\ndocker_image = "{image}"\n[environment.env]\n'
            + "".join(
                json.dumps(name) + " = " + json.dumps(value) + "\n" for name, value in env.items()
            )
        )

    def audit(self, **changes):
        entries = [{"order": 0, "result": {**self.result, **changes}}]
        billing = {"attempts": {"0": {"proof_status": "known"}}}
        return audit_fairness(self.protocol, entries, billing=billing)

    def test_a_code_only_attempt_that_ran_the_plugin_passes(self):
        receipt = self.audit()
        self.assertEqual([name for name, ok in receipt["attempts"][0].items() if ok is False], [])
        self.assertIs(receipt["passed"], True)

    def test_each_missing_part_of_the_treatment_fails_its_row(self):
        for changes, row in (
            ({"loom_plugin_loaded": False}, "plugin_treatment"),
            ({"loom_code_skill_loaded": None}, "plugin_treatment"),
            ({"loom_tool_names": ["loom_code_grep", "loom_memory_get"]}, "plugin_plane"),
            ({"loom_tool_names": None}, "plugin_plane"),
            ({"loom_connection_at_start": "pending"}, "native_mcp_available"),
            ({"loom_tools_advertised": 0}, "native_mcp_available"),
        ):
            with self.subTest(changes=changes):
                receipt = self.audit(**changes)
                self.assertIs(receipt["attempts"][0][row], False)
                self.assertIs(receipt["passed"], False)

    def test_a_task_other_than_the_attempts_fails_its_row(self):
        env = attempt_env(self.protocol, self.slot)
        for image, changed, row in (
            ("loom-image", {**env, "LOOM_SESSION_MEMORY": "on"}, "plugin_env"),
            ("loom-image", {k: v for k, v in env.items() if k != PLUGIN_SETTINGS}, "plugin_env"),
            ("pinned-image", env, "expected_agent_image"),
        ):
            with self.subTest(image=image, row=row):
                self.write_task(image, changed)
                receipt = self.audit()
                self.assertIs(receipt["attempts"][0][row], False)
                self.assertIs(receipt["passed"], False)
