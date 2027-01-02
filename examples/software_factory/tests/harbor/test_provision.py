"""Provisioning owns exact resources and never substitutes fake native evidence."""

import json
import os
import subprocess
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from examples.software_factory.harbor.arms import PRIMARY
from examples.software_factory.harbor.build_recipe import PYTHON_IMAGE
from examples.software_factory.harbor.provision import OTHER_PROVIDER_CREDENTIALS, Provisioner

ROOT = Path(__file__).resolve().parents[4]


class ProvisioningContracts(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.run = Mock(return_value=SimpleNamespace(stdout="", stderr="", returncode=0))
        self.provision = Provisioner(
            self.source,
            self.root / "runtime",
            "a" * 32,
            run=self.run,
            gateway={
                "url": "http://controller:9001",
                "token": "opaque-unit-token",
                "controller_container": "b" * 64,
            },
        )

    def test_constructor_has_no_processes_and_refuses_foreign_output(self):
        self.run.assert_not_called()
        with self.assertRaises(PermissionError):
            Provisioner(self.source, self.root / "runtime", "b" * 32, run=self.run)

    def test_missing_gateway_refuses_before_build_or_resource_creation(self):
        instance = Provisioner(self.source, self.root / "without-gateway", "c" * 32, run=self.run)
        with self.assertRaises(PermissionError):
            instance.start()
        self.run.assert_not_called()

    def test_audit_keeps_the_native_first_conditional_declaration(self):
        from examples.software_factory.harbor.index_setup import remember_declarations

        first = SimpleNamespace(qualified_name="View.as_view.view", id="binding", start_line=103)
        alternative = SimpleNamespace(
            qualified_name=first.qualified_name, id=first.id, start_line=112
        )
        declarations = {}
        remember_declarations(declarations, "views.py", [first, alternative])
        self.assertEqual(len(declarations), 1)
        self.assertIs(declarations[("views.py", first.qualified_name, first.id)], first)

    def test_compiler_is_reconciled_before_index_audit(self):
        token = self.root / "setup.token"
        token.write_text("setup token")
        head = "b" * 40
        files = {"src/a.py": "source"}
        snapshot = {"commit": head}
        provision = Mock()
        provision._mint_setup.return_value = provision._mint.return_value = token
        provision._source.return_value = (head, files)
        provision._compile.return_value = snapshot
        provision._rpc.side_effect = [None, RuntimeError("Reached index audit")]
        group = {
            "task_id": "task",
            "org": "org",
            "namespace": "code",
            "index_tier": "scip",
            "producer": "scip-python",
            "producer_count_fields": {},
            "memory_slots": [],
        }
        with self.assertRaisesRegex(RuntimeError, "Reached index audit"):
            Provisioner._prepare_group(
                provision,
                "task:scip",
                group,
                {"task": {"source_roots": ["src"]}},
                {"task": {"data": {"kind": "cold", "history_events": []}}},
                [],
                {},
                {},
                {},
                {"task": "source.git"},
                {},
                {},
            )
        writes = [c[0] for c in provision.mock_calls if c[0] in {"_backfill", "_compile"}]
        self.assertEqual(writes, ["_backfill", "_compile", "_backfill", "_compile"])
        self.assertEqual(provision._rpc.call_args.args[1]["compiler_snapshots"], {head: snapshot})

    def seed_history(self, kind, notes, reads=None, *, measurement=False):
        """Run `_prepare_group` for one group with two history slots, and the hook
        measurement's with `measurement`, until its read-back number `reads` refuses, or
        to its end without `reads`. Returns each write's operation, namespace, credential
        and `labels`, and the roles each token was minted with; leaves the group and the
        attempt bindings in `self.group` and `self.bindings`."""
        head = "b" * 40
        provision = Mock()
        provision.output = self.root
        minted = {}

        def mint(org, roles, name):
            minted[name] = roles
            path = self.root / (name + ".token")
            path.write_text(name)
            return path

        installer = self.root / "installer.token"
        installer.write_text("installer")
        provision._mint.side_effect = mint
        provision._mint_setup.return_value = installer
        provision._source.return_value = (head, {"src/a.py": "source"})
        rows = {note["key"]: {"content_sha256": "sha"} for note in notes}
        if reads is None:
            provision._gets.return_value = (rows, {"checked_head": head})
        else:
            provision._gets.side_effect = [(rows, {"checked_head": head})] * (reads - 1) + [
                RuntimeError("Reached the read-back")
            ]
        answers = {
            "anchor_fingerprints": {"anchors": {}},
            "audit": {"source_scope": {"verified": True}, "compiler_rows": {}, "provenance": {}},
        }
        provision._rpc.side_effect = lambda operation, body=None: answers.get(operation)
        status = dict.fromkeys(("org", "namespace", "repo", "build_commit"), "x")
        provision._status.return_value = {
            "response": {**status, "git_head": head},
            "request_id": "r",
        }
        writes = []

        def api(operation, body, credential, *, phase):
            if operation.startswith("memory."):
                writes.append((operation, body["namespace"], credential, body.get("labels")))
            return {}

        provision._api.side_effect = api
        group = {
            "task_id": "task",
            "org": "org",
            "namespace": "code",
            "index_tier": "treesitter",
            "producer": "tree-sitter",
            "producer_count_fields": {},
            "watermark_key": "watermark",
            "memory_slots": [
                {
                    "order": order,
                    "arm": "loom-treesitter-memory",
                    "task_id": "task",
                    "index_tier": "treesitter",
                    "memory_enabled": True,
                    "repeat": repeat,
                }
                for repeat, order in enumerate((2, 7))
            ],
        }
        schedule = group["memory_slots"]
        bindings = {
            str(slot["order"]): {
                "repository_tag": "repo:task",
                "memory_namespace": "memory-" + str(slot["order"]),
                "memory_history_sha256": "h",
                "compiler_rows": None,
                "source_scope": None,
            }
            for slot in schedule
        }
        if measurement:
            group["measurement_slot"] = {**schedule[0], "order": "measure-0"}
            group["measurement_binding"] = {
                **bindings["2"],
                "memory_namespace": "memory-measure-0",
            }
        refusal = (
            nullcontext()
            if reads is None
            else self.assertRaisesRegex(RuntimeError, "Reached the read-back")
        )
        with refusal:
            Provisioner._prepare_group(
                provision,
                "task:treesitter",
                group,
                {"task": {"source_roots": ["src"]}},
                {"task": {"data": {"kind": kind, "history_events": notes}}},
                schedule,
                bindings,
                {},
                {"task": {"fixture_sha256": "f"}},
                {"task": "source.git"},
                {},
                {"task": {}},
            )
        self.group, self.bindings = group, bindings
        return writes, minted

    def test_history_notes_declare_outside_content_through_one_token_per_slot(self):
        note = {"revision": "B", "operation": "set", "key": "a", "value": "v", "files": []}
        writes, minted = self.seed_history("historical-snapshot", [note], reads=1)
        self.assertEqual(
            writes,
            [
                ("memory.set", "memory-2", "seed-code-2", []),
                ("memory.set", "memory-7", "seed-code-7", []),
            ],
        )
        self.assertEqual(minted["seed-code-2"], {"memory-2": "writer"})
        self.assertEqual(minted["seed-code-7"], {"memory-7": "writer"})

    def test_the_measurement_namespace_is_seeded_like_a_history_slot(self):
        note = {"revision": "B", "operation": "set", "key": "a", "value": "v", "files": []}
        writes, minted = self.seed_history("historical-snapshot", [note], reads=1, measurement=True)
        self.assertEqual(writes[-1], ("memory.set", "memory-measure-0", "seed-code-measure-0", []))
        self.assertEqual(minted["seed-code-measure-0"], {"memory-measure-0": "writer"})
        self.assertEqual(minted["setup-code"]["memory-measure-0"], "admin")

    def test_the_measurement_binding_holds_the_index_scope_of_the_groups_attempts(self):
        # The measurement namespace is certified as one more attempt's, whose final
        # history source scope must equal its binding's.
        note = {"revision": "B", "operation": "set", "key": "a", "value": "v", "files": []}
        _, minted = self.seed_history("historical-snapshot", [note], measurement=True)
        measured = self.group["measurement_binding"]
        for key in ("source_scope", "compiler_rows"):
            self.assertEqual(measured[key], self.bindings["2"][key])
        self.assertEqual(measured["source_scope"], {"verified": True})
        # The measurement mints a token of its own later; setup mints no attempt token.
        self.assertIn("attempt-2", minted)
        self.assertNotIn("attempt-measure-0", minted)

    def test_history_updates_go_through_the_slot_token(self):
        notes = [
            {"revision": "A", "operation": "set", "key": "a", "value": "v1", "files": []},
            {"revision": "B", "operation": "update", "key": "a", "value": "v2", "files": []},
        ]
        # Revision A reads each slot back once, and revision B before its writes.
        writes, _ = self.seed_history("authored", notes, reads=5)
        self.assertEqual(
            writes,
            [
                ("memory.set", "memory-2", "seed-code-2", []),
                ("memory.set", "memory-7", "seed-code-7", []),
                ("memory.update", "memory-2", "seed-code-2", None),
                ("memory.update", "memory-7", "seed-code-7", None),
            ],
        )

    def test_measurement_tokens_carry_each_loom_arms_grants_on_its_own_namespace(self):
        provision = Mock()
        minted = {}

        def mint(org, roles, name):
            minted[name] = (org, roles)
            path = self.root / (name + ".token")
            path.write_text(name)
            return path

        provision._mint.side_effect = mint
        groups = {
            "task:scip": {
                "org": "org",
                "namespace": "code",
                "task_id": "task",
                "index_tier": "scip",
                "measurement_binding": {
                    "memory_namespace": "memory-measure-0",
                    "history_certificate_file": "measure-0.json",
                    "history_certificate_sha256": "c" * 64,
                },
            }
        }
        schedule = [
            {"order": order, "task_id": "task", "arm": arm, "index_tier": PRIMARY[arm].index_tier}
            for order, arm in enumerate(("baseline", "loom-scip", "loom-scip-memory") * 2)
        ]
        scopes = Provisioner._measurement_scopes(provision, groups, schedule)
        self.assertEqual(
            minted,
            {
                "measurement-0": ("org", {"code": "viewer"}),
                "measurement-1": ("org", {"code": "viewer", "memory-measure-0": "writer"}),
            },
        )
        self.assertEqual(
            scopes["task"]["loom-scip"],
            {
                "org": "org",
                "code_namespace": "code",
                "memory_namespace": None,
                "token_file": str(self.root / "measurement-0.token"),
                "token_subject": "sa:measurement-0",
            },
        )
        memory = scopes["task"]["loom-scip-memory"]
        self.assertEqual(memory["memory_namespace"], "memory-measure-0")
        self.assertEqual(memory["history_certificate_sha256"], "c" * 64)
        self.assertEqual(memory["token_subject"], "sa:measurement-1")

    def test_a_measurement_container_holds_no_provider_credential_and_is_removed(self):
        identifier = "c" * 64
        calls = []

        def run(command, **kwargs):
            calls.append((command, kwargs.get("env")))
            stdout = ""
            if command[:2] == ["docker", "create"]:
                stdout = identifier
            elif command[:3] == ["docker", "container", "inspect"]:
                labels = {"loom.factory.owner": "a" * 32}
                stdout = json.dumps([{"Id": identifier, "Config": {"Labels": labels}}])
            elif command[:2] == ["docker", "exec"]:
                stdout = "claude-code.txt\nmain-0.json\n"
            return SimpleNamespace(stdout=stdout, stderr="", returncode=0)

        self.run.side_effect = run
        folder = self.root / "measured"
        folder.mkdir()
        # Harbor sets the key it does not use to an empty value.
        variables = {
            "ANTHROPIC_API_KEY": "placeholder",
            "ANTHROPIC_AUTH_TOKEN": "",
            "LOOM_API_KEY": "loom-token",
        }

        def measure(variables):
            self.provision.run_measurement(
                "sha256:image",
                variables,
                "true",
                network="none",
                workdir="/tmp/measure",
                folder=folder,
                timeout=5,
            )

        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "provider-key"}):
            measure(variables)
            for value in ("provider-key", "Bearer opaque-unit-token"):
                with (
                    self.subTest(value),
                    self.assertRaisesRegex(PermissionError, "no provider credential"),
                ):
                    measure({"ANTHROPIC_CUSTOM_HEADERS": value})
            for name in OTHER_PROVIDER_CREDENTIALS:
                with (
                    self.subTest(name),
                    self.assertRaisesRegex(PermissionError, "no provider credential"),
                ):
                    measure({**variables, name: "another-credential"})
        create, env = calls[0]
        self.assertEqual(create[-5:], ["--entrypoint", "sh", "sha256:image", "-c", "true"])
        self.assertEqual(create[create.index("--network") + 1], "none")
        self.assertEqual(create[create.index("--cap-drop") + 1], "ALL")
        self.assertIn("LOOM_API_KEY", create)
        self.assertNotIn("loom-token", create)
        self.assertEqual(env["LOOM_API_KEY"], "loom-token")
        commands = [command for command, _ in calls]
        self.assertIn(["docker", "cp", identifier + ":/tmp/measure/.", str(folder)], commands)
        self.assertEqual(commands[-1], ["docker", "rm", "-f", "-v", identifier])
        journal = [json.loads(line) for line in self.provision.journal.read_text().splitlines()]
        self.assertEqual([row["event"] for row in journal], ["intent", "created", "removed"])

    def test_a_measurement_ends_when_the_session_exits_or_the_time_runs_out(self):
        identifier = "c" * 64
        for listing, timeout in (("claude-code.txt\nexited\n", 5), ("", 0)):
            commands = []

            def run(command, listing=listing, commands=commands, **kwargs):
                commands.append(command)
                stdout = {"create": identifier, "exec": listing}.get(command[1], "")
                if command[:3] == ["docker", "container", "inspect"]:
                    labels = {"loom.factory.owner": "a" * 32}
                    stdout = json.dumps([{"Id": identifier, "Config": {"Labels": labels}}])
                return SimpleNamespace(stdout=stdout, stderr="", returncode=0)

            self.run.side_effect = run
            folder = self.root / f"measured-{timeout}"
            folder.mkdir()
            with self.subTest(listing=listing, timeout=timeout):
                self.provision.run_measurement(
                    "sha256:image",
                    {},
                    "true",
                    network="none",
                    workdir="/tmp/measure",
                    folder=folder,
                    timeout=timeout,
                )
                polls = [command for command in commands if command[:2] == ["docker", "exec"]]
                self.assertEqual(len(polls), 1 if timeout else 0)
                self.assertIn(
                    ["docker", "cp", identifier + ":/tmp/measure/.", str(folder)], commands
                )
                self.assertEqual(commands[-1], ["docker", "rm", "-f", "-v", identifier])

    def test_namespace_installer_and_attempt_tokens_use_distinct_claim_shapes(self):
        from examples.software_factory.harbor.native_setup import external

        cases = [
            (
                "mint_setup",
                {"namespaces": ["code", "memory"]},
                {"namespaces": ["code", "memory"], "roles": ["admin"]},
            ),
            ("mint", {"ns_roles": {"code": "viewer"}}, {"ns_roles": {"code": "viewer"}}),
        ]
        for operation, body, claims in cases:
            summary = {"org": "owned", "token": "test-token", **claims}
            with (
                self.subTest(operation=operation),
                patch(
                    "examples.software_factory.harbor.native_setup.subprocess.run",
                    return_value=SimpleNamespace(stdout=json.dumps(summary)),
                ) as run,
            ):
                external(
                    {
                        "operation": operation,
                        "body": {"org": "owned", "subject": "sa:setup", **body},
                    }
                )
                command = run.call_args.args[0]
                self.assertEqual("--namespace-role" in command, operation == "mint")
                self.assertEqual("--roles" in command, operation == "mint_setup")

    def test_mirror_fetches_the_pinned_commit_from_a_shallow_source_without_refs(self):
        repository = self.root / "repository"
        repository.mkdir()

        def git(path, *args):
            return subprocess.run(
                ["git", "-C", str(path), *args], check=True, capture_output=True, text=True
            ).stdout.strip()

        git(repository, "init")
        (repository / "source.py").write_text("value = 1\n")
        git(repository, "add", "source.py")
        git(
            repository,
            "-c",
            "user.name=agent",
            "-c",
            "user.email=agent@example.com",
            "commit",
            "-m",
            "base",
        )
        commit = git(repository, "rev-parse", "HEAD")
        source = self.root / "public.git"
        source.mkdir()
        git(source, "init", "--bare")
        git(source, "fetch", "--depth=1", str(repository), commit)
        self.assertEqual(git(source, "for-each-ref"), "")
        mirror = self.root / "frozen.git"
        self.provision.run = subprocess.run
        self.provision._mirror({"source_git": str(source), "base_commit": commit}, mirror)
        self.assertEqual(git(mirror, "rev-parse", "factory-frozen"), commit)
        self.assertEqual(git(mirror, "show", commit + ":source.py"), "value = 1")
        self.assertTrue((mirror / "shallow").is_file())
        self.assertEqual(git(source, "for-each-ref"), "")

    def test_start_reads_a_checkout_that_another_user_owns(self):
        # Host git configuration stays out, so a trusted '*' there cannot hide a regression.
        isolated = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}

        def git(*args):
            subprocess.run(["git", "-C", str(self.source), *args], check=True, env=isolated)

        git("init", "-q")
        identity = ["-c", "user.name=agent", "-c", "user.email=agent@example.com"]
        git(*identity, "commit", "-q", "--allow-empty", "-m", "base")

        commands = []

        def foreign(command, **kwargs):
            # Git's own test switch makes the checkout look owned by another user.
            commands.append(command)
            kwargs["env"] = {**isolated, "GIT_TEST_ASSUME_DIFFERENT_OWNER": "1"}
            return subprocess.run(command, **kwargs)

        self.provision.run = foreign
        # The empty checkout has no Dockerfile, so start refuses after three source reads:
        # the revision, the dirty check and the build context's file list.
        with self.assertRaisesRegex(PermissionError, "Native build input is not a regular"):
            self.provision.start()
        self.assertEqual(len(commands), 3)
        # Only this checkout is trusted, never a wildcard.
        for command in commands:
            safe = [arg for arg in command if arg.startswith("safe.directory=")]
            self.assertEqual(safe, [f"safe.directory={self.source.resolve()}"])

    def test_runtime_build_uses_the_local_model_stage_in_the_same_recipe(self):
        owner = self.provision.owner
        images = {}

        def run(command, **kwargs):
            if command[:2] == ["docker", "build"]:
                tag = command[command.index("--tag") + 1]
                identifier = "sha256:" + ("d" if tag.endswith("local-models") else "e") * 64
                images[tag] = images[identifier] = identifier
                Path(command[command.index("--iidfile") + 1]).write_text(identifier)
                target = command[command.index("--target") + 1]
                self.assertEqual(
                    target, "factory-runtime" if tag.endswith("runtime") else "local-models"
                )
                self.assertNotIn("--build-arg", command)
                return SimpleNamespace(stdout="built", stderr="", returncode=0)
            identifier = images[command[-1]]
            return SimpleNamespace(
                stdout=json.dumps(
                    [{"Id": identifier, "Config": {"Labels": {"loom.factory.owner": owner}}}]
                ),
                stderr="",
                returncode=0,
            )

        self.provision.run = run
        result = self.provision._build_images(self.root)
        self.assertEqual(result.read_text(), "sha256:" + "e" * 64)
        self.assertEqual(len(list((self.provision.output / "logs").glob("build-*.json"))), 2)

    def test_container_create_passes_credentials_through_the_client_environment(self):
        credential = "opaque-unit-token"
        self.run.side_effect = [
            SimpleNamespace(stdout="container-id", stderr="", returncode=0),
            SimpleNamespace(
                stdout=json.dumps(
                    [{"Config": {"Labels": {"loom.factory.owner": self.provision.owner}}}]
                ),
                stderr="",
                returncode=0,
            ),
        ]

        name = self.provision._create_with_env(
            "runtime", ["docker", "create", "image"], {"LOOM_JWT_SECRET": credential}
        )

        self.assertEqual(name, "container-id")
        command = self.run.call_args_list[0]
        self.assertEqual(command.args[0], ["docker", "create", "--env", "LOOM_JWT_SECRET", "image"])
        self.assertEqual(command.kwargs["env"]["LOOM_JWT_SECRET"], credential)
        self.assertNotIn(credential, self.provision.journal.read_text())
        self.assertEqual(list((self.provision.output / "private").iterdir()), [])

    def test_owned_server_keeps_idle_connections_for_the_plugin_behind_the_proxy(self):
        # The factory runtime starts uvicorn itself; its default closes an idle one after 5 s.
        recipe = (
            ROOT / "examples/software_factory/harbor/runtime-stage.dockerfile.inc"
        ).read_text()
        command = json.loads(recipe.split("\nCMD ", 1)[1].splitlines()[0])
        self.assertEqual(command[:2], ["/opt/venv/bin/uvicorn", "server.main:app"])
        keep_alive = command[command.index("--timeout-keep-alive") + 1]
        self.assertGreaterEqual(int(keep_alive), 3600)

    def test_cleanup_never_removes_a_resource_with_another_owner(self):
        self.provision._record("created", kind="container", name="exact-owned-name", id="c" * 64)
        self.run.return_value.stdout = json.dumps(
            [{"Id": "c" * 64, "Config": {"Labels": {"loom.factory.owner": "foreign"}}}]
        )
        with self.assertRaises(PermissionError):
            self.provision.cleanup()
        self.assertFalse(any("rm" in call.args[0] for call in self.run.call_args_list))

    def test_operation_intent_hook_refusal_prevents_native_http(self):
        def refuse(*args):
            raise PermissionError("plan not approved")

        self.provision.before_paid = refuse
        self.provision.runtime = {"loom_url": "http://owned:7777"}
        self.provision.http = Mock()
        with self.assertRaises(PermissionError):
            self.provision._api(
                "memory.set",
                {"org": "o", "namespace": "m", "value": "public"},
                "test-token",
                phase="A",
            )
        self.provision.http.post.assert_not_called()

    def test_cleanup_removes_only_journaled_owned_exact_id(self):
        self.provision._record("created", kind="container", name="owned-one", id="d" * 64)
        self.run.return_value.stdout = json.dumps(
            [{"Id": "d" * 64, "Config": {"Labels": {"loom.factory.owner": "a" * 32}}}]
        )
        result = self.provision.cleanup()
        removes = [call.args[0] for call in self.run.call_args_list if "rm" in call.args[0]]
        self.assertEqual(removes, [["docker", "rm", "-f", "-v", "d" * 64]])
        self.assertTrue(result["complete"])

    def test_cleanup_recovers_a_labelled_image_when_the_build_interrupted_before_iidfile(self):
        tag = "factory-dependency:test"
        identifier = "sha256:" + "d" * 64
        self.provision._record(
            "intent", kind="image", name=tag, iidfile=str(self.root / "unwritten-iid")
        )
        self.run.return_value.stdout = json.dumps(
            [{"Id": identifier, "Config": {"Labels": {"loom.factory.owner": "a" * 32}}}]
        )
        result = self.provision.cleanup()
        commands = [call.args[0] for call in self.run.call_args_list]
        self.assertIn(["docker", "image", "inspect", tag], commands)
        self.assertEqual(result["removed"], [{"kind": "image", "id": identifier, "name": tag}])
        self.assertIn(["docker", "image", "rm", "--no-prune", tag], commands)

    def test_cleanup_recovers_a_container_removal_before_its_journal_update(self):
        name, identifier = "owned-compiler", "c" * 64
        self.provision._record("created", kind="container", name=name, id=identifier)
        inspect = ["docker", "container", "inspect", identifier]
        self.run.side_effect = subprocess.CalledProcessError(
            1, inspect, stderr=f"Error response from daemon: No such container: {identifier}"
        )
        result = self.provision.cleanup()
        self.assertTrue(result["complete"])
        self.assertEqual(result["removed"], [{"kind": "container", "id": identifier, "name": name}])
        self.assertTrue(self.provision.cleanup()["complete"])
        self.run.assert_called_once()

    def test_cleanup_removes_each_registered_image_tag_with_the_same_digest(self):
        identifier = "sha256:" + "d" * 64
        tags = ["factory-dependency:one", "factory-dependency:two"]
        for tag in tags:
            self.provision._record("created", kind="image", name=tag, id=identifier)
        self.run.return_value.stdout = json.dumps(
            [{"Id": identifier, "Config": {"Labels": {"loom.factory.owner": "a" * 32}}}]
        )
        result = self.provision.cleanup()
        self.assertTrue(result["complete"])
        removals = [call.args[0] for call in self.run.call_args_list if "rm" in call.args[0]]
        self.assertEqual(removals, [["docker", "image", "rm", "--no-prune", t] for t in tags[::-1]])

    def test_cleanup_records_a_busy_image_and_removes_independent_resources(self):
        identifier = "sha256:" + "d" * 64
        tag = "factory-harbor:busy"
        self.provision._record("created", kind="container", name="owned-worker", id="c" * 64)
        self.provision._record("created", kind="image", name=tag, id=identifier)

        def run(command, **kwargs):
            if command[:3] == ["docker", "image", "rm"]:
                raise subprocess.CalledProcessError(1, command, stderr="Image is in use")
            return SimpleNamespace(
                stdout=json.dumps(
                    [{"Id": identifier, "Config": {"Labels": {"loom.factory.owner": "a" * 32}}}]
                ),
                stderr="",
                returncode=0,
            )

        self.provision.run = run
        result = self.provision.cleanup()
        self.assertFalse(result["complete"])
        self.assertEqual([r["name"] for r in result["retained"]], [tag])
        self.assertEqual([r["name"] for r in result["removed"]], ["owned-worker"])

    def test_shared_twelve_code_bindings_and_thirty_six_memory_only_scopes(self):
        from examples.software_factory.harbor.live_support import schedule

        tasks = {
            f"case-{number}": {
                "repository": "owner/repo",
                "base_commit": "b" * 40,
                "source_git": "public.git",
                "source_roots": ["src/project"],
            }
            for number in range(6)
        }
        fixtures = {
            task: {
                "data": {
                    "public_documents": {}
                    if number < 3
                    else {str(i): "Short public project observation." for i in range(100)}
                }
            }
            for number, task in enumerate(tasks)
        }
        rows = schedule(list(tasks), seed=741)
        groups, bindings = self.provision._layout(tasks, rows, fixtures)
        self.assertEqual(len(groups), 12)
        self.assertEqual(len(bindings), 90)
        memories = [
            (value["org"], value["memory_namespace"])
            for value in bindings.values()
            if value["memory_namespace"] is not None
        ]
        self.assertEqual(len(memories), 36)
        self.assertEqual(len(set(memories)), 36)
        measured = set()
        for group in groups.values():
            self.assertEqual(len(group["memory_slots"]), 3)
            # The hook measurement's namespace is the group's own, in no attempt's binding.
            slot, binding = group["measurement_slot"], group["measurement_binding"]
            self.assertEqual(slot, {**group["memory_slots"][0], "order": slot["order"]})
            self.assertEqual(binding["memory_namespace"], "memory-" + slot["order"])
            self.assertEqual(binding["org"], group["org"])
            self.assertNotIn((binding["org"], binding["memory_namespace"]), memories)
            self.assertNotIn(slot["order"], bindings)
            measured.add(binding["memory_namespace"])
        self.assertEqual(len(measured), 12)
        self.run.assert_not_called()

    def test_native_backfill_uses_fixed_commit_real_embeddings_and_no_fetch(self):
        from unittest.mock import patch

        from examples.software_factory.harbor.native_setup import external

        with patch(
            "examples.software_factory.harbor.native_setup.subprocess.run",
            return_value=SimpleNamespace(stdout="native progress", stderr="", returncode=0),
        ) as run:
            receipt = external(
                {
                    "operation": "backfill",
                    "body": {"org": "org", "namespace": "code", "commit": "b" * 40},
                }
            )
        command = run.call_args.args[0]
        self.assertIn("--embed", command)
        self.assertIn("--edges-second-pass", command)
        self.assertIn("--no-fetch", command)
        self.assertNotIn("--allow-fake-embedder", command)
        self.assertEqual(command[command.index("--commit") + 1], "b" * 40)
        self.assertEqual(receipt["exit_code"], 0)

    def test_lost_native_write_response_is_recorded_unknown_without_replay(self):
        self.provision.runtime = {"loom_url": "http://owned:7777"}
        self.provision.http = Mock()
        self.provision.http.post.side_effect = TimeoutError("uncertain write")
        with self.assertRaises(TimeoutError):
            self.provision._api(
                "memory.set",
                {"org": "org", "namespace": "memory", "memory_key": "key", "value": "Public note"},
                "opaque",
                phase="A",
            )
        self.assertEqual(self.provision.http.post.call_count, 1)
        receipt = json.loads((self.provision.output / "setup-events.jsonl").read_text())
        self.assertIsNone(receipt["physical_requests"])
        self.assertIsNone(receipt["request_id"])
        self.assertEqual(receipt["error_type"], "TimeoutError")

    def test_interrupted_creation_is_recovered_only_from_exact_owned_intent(self):
        self.provision._record("intent", kind="container", name="exact-intended-name")
        self.run.return_value.stdout = json.dumps(
            [{"Id": "e" * 64, "Config": {"Labels": {"loom.factory.owner": "a" * 32}}}]
        )
        self.provision.cleanup()
        removes = [call.args[0] for call in self.run.call_args_list if "rm" in call.args[0]]
        self.assertEqual(removes, [["docker", "rm", "-f", "-v", "e" * 64]])
        self.assertFalse(any("--filter" in call.args[0] for call in self.run.call_args_list))

    def test_polling_retains_complete_private_calls_but_only_qualified_link_observations(self):
        from unittest.mock import patch

        self.provision._worker = Mock(
            return_value={
                "operation": "memory_code_links",
                "result": {"errors": 0},
                "checked_head": "a" * 40,
            }
        )
        self.provision._api = Mock(
            side_effect=[
                {"response": {"found": True, "code": []}},
                {"response": {"found": True, "code": [{"state": "fresh"}]}},
            ]
        )
        events = []
        with patch("examples.software_factory.harbor.provision.time.sleep"):
            rows, worker = self.provision._gets(
                {"org": "o", "namespace": "code"},
                {"order": 1},
                ["key"],
                "opaque",
                "a" * 40,
                "A",
                events,
                expect=lambda key, row: bool(row["code"]),
            )
        self.assertEqual(self.provision._api.call_count, 2)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["response"]["code"], [{"state": "fresh"}])

    def test_completed_setup_resume_refuses_changed_immutable_artifact(self):
        from examples.software_factory.factory.model import digest

        self.provision.runtime = {}
        inputs = [{}, [], {}, {}]
        artifact = self.provision.output / "public-proof.json"
        artifact.write_text("qualified")
        import hashlib

        (self.provision.output / "prepare-started.json").write_text(
            json.dumps({"inputs_sha256": digest(inputs)})
        )
        (self.provision.output / "setup.json").write_text(
            json.dumps(
                {"files": {str(artifact): hashlib.sha256(artifact.read_bytes()).hexdigest()}}
            )
        )
        self.provision.prepare(*inputs)
        with self.assertRaisesRegex(PermissionError, "Setup inputs changed"):
            self.provision.prepare({}, [], {}, {"language": "python"})
        artifact.write_text("changed")
        with self.assertRaises(PermissionError):
            self.provision.prepare(*inputs)
        self.run.assert_not_called()

    def test_current_native_chunk_body_span_context_and_embedding_all_must_match(self):
        from examples.software_factory.harbor.index_setup import check_chunks

        expected = SimpleNamespace(
            path="src/project/a.py",
            scope="run",
            kind="function",
            start_line=1,
            end_line=2,
            content="def run():\n return 2",
            content_hash="current-hash",
        )
        row = {key: getattr(expected, key) for key in vars(expected)}
        row.update(
            chunk_id="unit",
            embedding_dim=384,
            embed_last_error="",
            context_text="Current source context",
            indexed_commit="a" * 40,
        )
        check_chunks([row], {"unit": expected}, {"unit": "Current source context"}, 384)
        for field, value in [
            ("content", "old body"),
            ("end_line", 8),
            ("context_text", "old context"),
            ("embedding_dim", 0),
        ]:
            with self.subTest(field=field), self.assertRaises(PermissionError):
                check_chunks(
                    [{**row, field: value}],
                    {"unit": expected},
                    {"unit": "Current source context"},
                    384,
                )
        with self.assertRaises(PermissionError):
            check_chunks([], {"unit": expected}, {"unit": "Current source context"}, 384)

    def test_build_context_contains_only_declared_public_runtime_inputs(self):
        source = self.source
        tracked = [
            "server/public.py",
            "sdk/python/loom/__init__.py",
            "schemas/schema.sql",
            "scripts/scip_harness/scip_to_delta.py",
        ]
        extras = [
            "Dockerfile",
            "README.md",
            "pyproject.toml",
            "hatch_build.py",
            "uv.lock",
            "LICENSE",
            "NOTICE",
            "THIRD_PARTY_NOTICES",
        ]
        extras += [
            "examples/software_factory/" + part
            for part in (
                "factory/model.py",
                "harbor/native_setup.py",
                "harbor/index.py",
                "harbor/anchors.py",
                "harbor/compiler_parity.py",
                "harbor/index_setup.py",
                "harbor/source_tree.py",
                "harbor/runtime-stage.dockerfile.inc",
            )
        ]
        for name in tracked + extras:
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("public source " + name)
        (source / "Dockerfile").write_text(Path("Dockerfile").read_text())
        stage = Path("examples/software_factory/harbor/runtime-stage.dockerfile.inc")
        (source / stage).write_text(stage.read_text())
        (source / ".env").write_text("ANTHROPIC_API_KEY=credential-sentinel")
        private = source / ".task-artifacts/private-evaluator.json"
        private.parent.mkdir()
        private.write_text("hidden-answer-sentinel")
        self.run.return_value.stdout = "\0".join(tracked) + "\0"
        context = self.provision._build_context()
        dockerfile = (context / "Dockerfile").read_text()
        self.assertIn("FROM py-builder AS local-models\n", dockerfile)
        # The production builder takes the pinned toolchain image instead of its apt step.
        builder = dockerfile.split("FROM py-builder AS local-models\n")[0]
        _, toolchain, steps = builder.partition("FROM " + PYTHON_IMAGE + " AS py-builder\n")
        self.assertTrue(toolchain)
        self.assertNotIn("apt-get", steps)
        self.assertIn("FROM local-models AS factory-runtime\n", dockerfile)
        contents = "".join(path.read_text() for path in context.rglob("*") if path.is_file())
        self.assertNotIn("credential-sentinel", contents)
        self.assertNotIn("hidden-answer-sentinel", contents)
        self.assertFalse((context / ".env").exists())
        self.assertEqual(
            {str(path.relative_to(context)) for path in context.rglob("*") if path.is_file()},
            set(tracked + extras),
        )

    def test_launcher_owned_output_is_accepted_but_foreign_launch_refused(self):
        owned = self.root / "launcher-output"
        owned.mkdir()
        (owned / "launch.json").write_text(
            json.dumps({"owner": "b" * 32, "source_root": str(self.source)})
        )
        Provisioner(self.source, owned, "b" * 32, run=self.run)
        foreign = self.root / "foreign-output"
        foreign.mkdir()
        (foreign / "launch.json").write_text(
            json.dumps({"owner": "c" * 32, "source_root": str(self.source)})
        )
        with self.assertRaises(PermissionError):
            Provisioner(self.source, foreign, "b" * 32, run=self.run)
        self.run.assert_not_called()

    def test_cold_fixture_must_be_explicit_and_hashed_not_inferred_from_missing_data(self):
        with self.assertRaises(PermissionError):
            self.provision._fixtures({"case": {}}, {})

    def test_source_revision_must_be_explicit_even_if_bytes_match_task_base(self):
        from unittest.mock import patch

        from examples.software_factory.factory.model import digest

        task = {"base_commit": "b" * 40, "source_git": "owned.git", "source_roots": ["src"]}
        fixture = {"source_sha256": {"A": digest({"src/a.py": "current"})}}
        with patch(
            "examples.software_factory.harbor.provision.source_files",
            return_value={"src/a.py": "current"},
        ) as read:
            with self.assertRaises(PermissionError):
                self.provision._source(task, fixture, "A")
        read.assert_not_called()

    def test_network_detach_rechecks_controller_owner_without_stopping_it(self):
        self.provision._record(
            "created", kind="network_attachment", name="outer", id="c" * 64, network="n" * 64
        )
        self.provision._owned = Mock(side_effect=[{}, PermissionError("foreign controller")])
        with self.assertRaises(PermissionError):
            self.provision.cleanup()
        self.assertEqual(self.provision._owned.call_count, 2)
        self.run.assert_not_called()
