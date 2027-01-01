"""Other repository profiles inherit the same frozen execution and measurement policy."""

import copy
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from examples.software_factory.factory.model import digest
from examples.software_factory.harbor import planning
from examples.software_factory.harbor.arms import PRIMARY
from examples.software_factory.harbor.charts import METRICS
from examples.software_factory.harbor.live_support import schedule
from examples.software_factory.harbor.mcp_qualification import verify_catalog
from examples.software_factory.harbor.source import sha


class SharedPlanning(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.base = "a" * 40
        self.server = "b" * 40
        self.fixture = self.root / "fixture.json"
        self.fixture.write_text(json.dumps(dict(case_id="sample")))
        self.rows = schedule(["sample"], seed=741)
        source = dict(
            verified=True,
            base_commit=self.base,
            source_sha256="c" * 64,
            paths_sha256="d" * 64,
            file_count=1,
        )
        self.source = source
        self.counts = counts = {
            tier: dict(
                compiler_definitions=0 if tier == "treesitter" else 2,
                compiler_references=0 if tier == "treesitter" else 3,
            )
            for tier in ("treesitter", "scip")
        }
        scopes = {
            f"sample:{tier}": dict(
                org="org-" + tier,
                namespace="code",
                git_head=self.base,
                build_commit=self.server,
                compiler_rows=counts[tier],
                source_scope=source,
            )
            for tier in counts
        }
        self.certificate = self.root / "certificate.json"
        self.certificate.write_text(json.dumps(dict(scopes=scopes)))
        public = self.root / "public-project-cases.json"
        public.write_text(json.dumps({"tasks": [{"task_id": "sample"}]}))
        content = self.root / "index.json"
        content.write_text("{}")
        self.prepared = dict(
            tasks={
                "sample": dict(
                    base_commit=self.base,
                    source_roots=["services/widget.ts"],
                    scenario_family="published-project-history",
                )
            },
            public_inputs={str(self.fixture): sha(self.fixture)},
            schedule=self.rows,
            memory_histories={
                "sample": dict(fixture_file=str(self.fixture), fixture_sha256=sha(self.fixture))
            },
            historical_manifest=str(public),
            reference_controls_file="private-project-controls.json",
        )
        identity = dict(commit=self.server, dirty=False, relative_files={}, files={})
        mcp_receipt = self.root / "mcp-qualification.json"
        catalogs = {"both": "a" * 64, "code": "b" * 64}
        self.setup = dict(
            loom_mcp={"schema_profile": "plugin", "tool_catalog_sha256": catalogs},
            mcp_qualification_file=str(mcp_receipt),
            files={
                str(self.certificate): sha(self.certificate),
                str(content): sha(content),
            },
            runtime=dict(
                server_container="owned",
                loom_url="http://local.invalid",
                network="owned-network",
                server_commit=self.server,
                server_source_identity=identity,
            ),
            tasks={"sample": dict(indexes={"treesitter": {}, "scip": {}})},
            attempt_scopes={},
            measurement_scopes={},
            index_certificate_file=str(self.certificate),
            index_certificate_sha256=sha(self.certificate),
            index_content_file=str(content),
            index_content_sha256=sha(content),
        )
        self.lock = dict(
            id="other",
            title="Polyglot E2E",
            repository="example/widget",
            repository_url="https://example.invalid/widget",
            languages=["typescript", "rust"],
            source_roots=["services", "crates"],
            adapter="examples.software_factory.evals.other.profile",
            model_id="claude-haiku-5-5",
            schedule_seed=741,
        )
        self.identity = dict(
            commit="f" * 40, dirty=True, relative_files={"shared.py": "c" * 64}, files={}
        )
        self.reschedule(self.rows)

    def reschedule(self, rows):
        """Freeze `rows` with a binding and a plugin qualification for each Loom slot."""
        self.rows = rows
        self.prepared["schedule"] = rows
        bindings = {}
        for slot in rows:
            tier = slot["index_tier"]
            binding = dict(
                task_id="sample",
                index_tier=tier,
                base_commit=self.base,
                org="-",
                code_namespace="-",
                token_file=None,
                memory_namespace=None,
                memory_history_sha256=None,
            )
            if tier is not None:
                binding.update(
                    org="org-" + tier,
                    code_namespace="code",
                    token_file="private-token",
                    repository_tag="repo:0123456789",
                    compiler_rows=self.counts[tier],
                    source_scope=self.source,
                )
            if slot["memory_enabled"]:
                binding.update(
                    memory_namespace="working-" + str(slot["order"]), memory_history_sha256="e" * 64
                )
            bindings[str(slot["order"])] = binding
        self.setup["attempt_scopes"] = bindings
        catalogs = self.setup["loom_mcp"]["tool_catalog_sha256"]
        receipt = self.root / "mcp-qualification.json"
        receipt.write_text(
            json.dumps(
                dict(
                    schema_profile="plugin",
                    attempts={
                        str(slot["order"]): {
                            "plane": plane,
                            "tools_sha256": catalogs[plane],
                            "tool_names": ["loom_code_grep"],
                        }
                        for slot in rows
                        if slot["mode"] != "baseline"
                        for plane in ["both" if slot["memory_enabled"] else "code"]
                    },
                )
            )
        )
        self.setup["files"][str(receipt)] = sha(receipt)

    def freeze(
        self, factory=lambda lock, plan: dict(dataset=dict(repository="example/widget")), **kwargs
    ):
        with (
            patch.object(planning, "controller_identity", return_value=self.identity),
            patch(
                "examples.software_factory.harbor.runtime.load_profile",
                return_value=SimpleNamespace(task_inputs=lambda *_args, **_kwargs: None),
            ),
        ):
            path = planning.freeze_plan(
                self.prepared,
                self.setup,
                self.root / "output",
                lock=self.lock,
                public_metadata_factory=factory,
                inference=dict(kind="shared-gateway"),
                budget_usd="10",
                attempt_budget_usd="0.6",
                **kwargs,
            )
        return json.loads(path.read_text())

    def test_fake_other_profile_inherits_arms_metrics_goals_sources_and_certificates(self):
        plan = self.freeze()
        self.assertEqual(plan["suite"]["languages"], ["typescript", "rust"])
        self.assertEqual(plan["tasks"]["sample"]["source_roots"], ["services/widget.ts"])
        self.assertEqual(plan["metrics"], METRICS)
        self.assertEqual(list(plan["arms"]), list(PRIMARY))
        self.assertIs(plan["judge"]["enabled"], True)
        self.assertEqual(plan["controller_source_identity"], self.identity)
        self.assertEqual(plan["inference"], dict(kind="shared-gateway"))
        self.assertEqual(plan["attempt_budget_usd"], "0.6")
        self.assertEqual(plan["index_certificate_sha256"], sha(self.certificate))
        self.assertEqual(plan["schedule_sha256"], digest(self.rows))
        self.assertTrue(
            all(row["provider_cost_ratio_max"] == 0.8 for row in plan["success_target"].values())
        )
        self.assertEqual(plan["public_reproduction"]["model"]["id"], self.lock["model_id"])
        self.assertEqual(plan["loom_mcp"], self.setup["loom_mcp"])
        self.assertEqual(plan["public_reproduction"]["loom_mcp"], self.setup["loom_mcp"])
        text = Path(planning.__file__).read_text()
        self.assertNotIn("evals.flask", text)
        self.assertNotIn("src/flask", text)

    def test_a_cohort_plan_holds_its_arms_their_one_tier_and_the_judge_off(self):
        cohort = ("baseline", "loom-scip", "loom-scip-memory")
        self.reschedule(schedule(["sample"], seed=741, arms=cohort))
        plan = self.freeze(blind_judge=False)
        self.assertEqual(list(plan["arms"]), list(cohort))
        self.assertEqual(
            plan["arms"]["loom-scip-memory"]["label"], PRIMARY["loom-scip-memory"].label
        )
        self.assertEqual(set(plan["success_target"]), {"loom-scip", "loom-scip-memory"})
        self.assertIs(plan["judge"]["enabled"], False)
        self.assertNotIn("judge_fixed", [metric["key"] for metric in plan["metrics"]])
        self.assertEqual(len(plan["schedule"]), 9)

    def test_public_or_execution_profile_drift_is_refused(self):
        plan = self.freeze()
        swapped = {"both": "b" * 64, "code": "a" * 64}
        for location in (plan, plan["public_reproduction"]):
            location["loom_mcp"] = {**location["loom_mcp"], "tool_catalog_sha256": swapped}
            with self.assertRaisesRegex(PermissionError, "differs from the qualified catalog"):
                verify_catalog(plan)
            location["loom_mcp"] = self.setup["loom_mcp"]

    def test_a_qualification_on_another_plane_is_refused(self):
        plan = self.freeze()
        receipt = json.loads(Path(plan["mcp_qualification_file"]).read_text())
        order = next(o for o, row in receipt["attempts"].items() if row["plane"] == "code")
        receipt["attempts"][order]["plane"] = "both"
        path = Path(plan["mcp_qualification_file"])
        path.write_text(json.dumps(receipt))
        plan["public_inputs"][str(path)] = sha(path)
        with self.assertRaisesRegex(PermissionError, "every Loom attempt's plane"):
            verify_catalog(plan)

    def test_profile_cannot_override_shared_public_measurement_fields(self):
        with self.assertRaisesRegex(PermissionError, "common measurement"):
            self.freeze(lambda lock, plan: dict(model=dict(id="different")))

    def test_changed_certificate_or_input_refuses_before_output(self):
        before = copy.deepcopy(self.prepared)
        self.fixture.write_text("changed")
        with self.assertRaises(PermissionError):
            self.freeze()
        self.assertFalse((self.root / "output").exists())
        self.assertEqual(self.prepared, before)

    def test_profile_metadata_hook_cannot_mutate_the_frozen_common_policy(self):
        def metadata(lock, plan):
            plan["model_id"] = "unrelated"
            plan["success_target"].clear()
            return dict(dataset=dict(repository="example/widget"))

        plan = self.freeze(metadata)
        self.assertEqual(plan["model_id"], self.lock["model_id"])
        self.assertTrue(plan["success_target"])
