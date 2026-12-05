"""Exercise the exact inline dependency policy with synthetic API responses."""

from __future__ import annotations

import base64
import difflib
import hashlib
import http.client
import io
import json
import os
import tempfile
import types
import unittest
import urllib.error
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = ROOT / ".github/workflows/dependency-review.yml"
WORKFLOW = yaml.safe_load(WORKFLOW_PATH.read_text())
RUN = WORKFLOW["jobs"]["dependencies"]["steps"][0]["run"]
SOURCE = RUN.split("python3 - <<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
POLICY = types.ModuleType("dependency_review_policy")
exec(compile(SOURCE, str(WORKFLOW_PATH), "exec"), POLICY.__dict__)

REPOSITORY = "owner/project"
REPOSITORY_ID = 1234
BASE = "a" * 40
HEAD = "b" * 40
WIRE_PATH = "sdk/rust/src/wire_models.rs"
REGISTRY_PATH = "sdk/rust/tests/registry_contracts.rs"
REGISTRY_FILE = {"filename": REGISTRY_PATH, "status": "modified", "additions": 5, "deletions": 0}
WIRE_FILE = {
    "filename": WIRE_PATH,
    "status": "modified",
    "additions": 11,
    "deletions": 0,
    "patch": """@@ -36055,6 +36055,12 @@ pub struct MemoryHistoryInput {
         skip_serializing_if = "Option::is_none",
         deserialize_with = "present_value"
     )]
+    pub memory_id: Option<String>,
+    #[serde(
+        default,
+        skip_serializing_if = "Option::is_none",
+        deserialize_with = "present_value"
+    )]
     pub limit: Option<Integer>,
 }
 impl MemoryHistoryInput {
@@ -36067,6 +36073,7 @@ impl MemoryHistoryInput {
             session_id: None,
             run_id: None,
             memory_key: memory_key.into(),
+            memory_id: None,
             limit: None,
         }
     }
@@ -36094,6 +36101,10 @@ impl MemoryHistoryInput {
         self.run_id = Some(run_id.into());
         self
     }
+    pub fn memory_id(mut self, memory_id: impl Into<String>) -> Self {
+        self.memory_id = Some(memory_id.into());
+        self
+    }
     pub fn limit(mut self, limit: impl Into<Integer>) -> Self {
         self.limit = Some(limit.into());
         self""",
}
ENDPOINT = f"https://api.github.com/repos/{REPOSITORY}/dependency-graph/compare/{BASE}...{HEAD}"
CANONICAL = (
    f"https://api.github.com/repositories/{REPOSITORY_ID}/dependency-graph/compare/{BASE}...{HEAD}"
)


def change(severity="high", kind="added"):
    return {
        "change_type": kind,
        "name": "fixture-package",
        "version": "1.0",
        "manifest": "package.json",
        "vulnerabilities": [{"severity": severity, "advisory_ghsa_id": "GHSA-abcd-1234-5678"}],
    }


class Response:
    def __init__(self, data, *, headers=None, status=200, raw=None, read_error=None):
        self.body = io.BytesIO(raw if raw is not None else json.dumps(data).encode())
        self.headers = headers or {}
        self.status = status
        self.read_error = read_error

    def read(self, size):
        if self.read_error is not None:
            raise self.read_error
        return self.body.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class Opener:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.requests = []

    def open(self, request, *, timeout):
        self.requests.append((request, timeout))
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return response


def review(*responses):
    return POLICY.review(REPOSITORY, BASE, HEAD, "test-token", Opener(*responses), REPOSITORY_ID)


def missing_head(data):
    warning = f"No snapshots were found for the head SHA {HEAD}.".encode()
    return Response(
        data,
        headers={"x-github-dependency-graph-snapshot-warnings": base64.b64encode(warning).decode()},
    )


def comparison(paths, *, merge_base=BASE):
    return Response(
        {
            "merge_base_commit": {"sha": merge_base},
            "files": [{"filename": path, "status": "modified"} for path in paths],
        }
    )


def wire_comparison(*files, merge_base=BASE):
    return Response({"merge_base_commit": {"sha": merge_base}, "files": [WIRE_FILE, *files]})


def tree_entry(path, mode="100644", kind="blob", sha="d" * 40):
    return {"path": path, "mode": mode, "type": kind, "sha": sha}


def regular_tree(sha):
    return {
        "sha": {BASE: "e" * 40, HEAD: "f" * 40, "c" * 40: "d" * 40}[sha],
        "truncated": False,
        "tree": [
            *(tree_entry(path, "040000", "tree") for path in ("sdk", "sdk/rust", "sdk/rust/src")),
            tree_entry("sdk/rust/tests", "040000", "tree"),
            tree_entry(REGISTRY_PATH),
            tree_entry(
                WIRE_PATH,
                sha=(
                    "c667a6cafeb6fa95ed57a2e6587714634e6785b2"
                    if sha == BASE
                    else "b5bd8582e795b4425bd290a5c131b79362b7f311"
                ),
            ),
        ],
    }


def proof_responses(commit, tree=None):
    regular = regular_tree(commit)
    return (
        Response({"sha": commit, "tree": {"sha": regular["sha"]}}),
        Response(regular if tree is None else tree),
    )


def add_tree_path(tree, path, mode="120000", kind="blob", sha="d" * 40):
    parts = path.split("/")
    existing = {entry["path"] for entry in tree["tree"]}
    tree["tree"].extend(
        tree_entry("/".join(parts[:i]), "040000", "tree")
        for i in range(1, len(parts))
        if "/".join(parts[:i]) not in existing
    )
    tree["tree"].append(tree_entry(path, mode, kind, sha))
    return tree


def main_result(opener):
    with tempfile.TemporaryDirectory() as directory:
        event_path = Path(directory) / "event.json"
        event_path.write_text(
            json.dumps(
                {
                    "repository": {"id": REPOSITORY_ID},
                    "pull_request": {"base": {"sha": BASE}, "head": {"sha": HEAD}},
                }
            )
        )
        output = io.StringIO()
        with (
            patch.dict(
                os.environ,
                {
                    "GITHUB_EVENT_PATH": str(event_path),
                    "GITHUB_REPOSITORY": REPOSITORY,
                    "GITHUB_TOKEN": "test-token",
                },
            ),
            patch.object(POLICY.urllib.request, "build_opener", return_value=opener),
            redirect_stdout(output),
        ):
            code = POLICY.main()
        return code, output.getvalue()


class DependencyReviewTests(unittest.TestCase):
    def test_generated_contract_fixture_and_wire_edit_share_complete_tree_proof(self):
        for files in ([WIRE_FILE, REGISTRY_FILE], [REGISTRY_FILE, WIRE_FILE], [REGISTRY_FILE]):
            opener = Opener(
                missing_head([]),
                Response({"merge_base_commit": {"sha": BASE}, "files": files}),
                *proof_responses(BASE),
                *proof_responses(HEAD),
            )
            with self.subTest(files=files):
                result = POLICY.review(REPOSITORY, BASE, HEAD, "test-token", opener, REPOSITORY_ID)
                self.assertEqual(result["snapshot_inputs"], "unchanged")
                self.assertEqual(len(opener.requests), 6)

    def test_generated_contract_fixture_refuses_nonregular_or_missing_endpoints(self):
        for commit in (BASE, HEAD):
            for mode, kind in (
                ("100755", "blob"),
                ("120000", "blob"),
                ("160000", "commit"),
                (None, None),
            ):
                tree = regular_tree(commit)
                entry = next(e for e in tree["tree"] if e["path"] == REGISTRY_PATH)
                if mode is None:
                    tree["tree"].remove(entry)
                else:
                    entry.update(mode=mode, type=kind)
                with self.subTest(commit=commit, mode=mode), self.assertRaises(POLICY.ReviewError):
                    review(
                        missing_head([]),
                        wire_comparison(REGISTRY_FILE),
                        *(proof_responses(BASE) if commit == HEAD else ()),
                        *proof_responses(commit, tree),
                    )

    def test_generated_contract_fixture_does_not_admit_other_tests_or_build_inputs(self):
        for fields in (
            {"status": "added"},
            {"status": "removed"},
            {"status": "renamed", "previous_filename": REGISTRY_PATH},
            {"previous_filename": REGISTRY_PATH},
            {"filename": "sdk/rust/tests/other.rs"},
            {"filename": "sdk/rust/tests/registry_contracts"},
        ):
            with self.subTest(fields=fields), self.assertRaises(POLICY.ReviewError):
                review(
                    missing_head([]),
                    wire_comparison({**REGISTRY_FILE, **fields}),
                    *proof_responses(BASE),
                    *proof_responses(HEAD),
                )

    def test_missing_snapshot_accepts_actual_wire_content_edit_with_regular_tree_proof(self):
        opener = Opener(
            missing_head([]),
            wire_comparison(),
            *proof_responses(BASE),
            *proof_responses(HEAD),
        )
        result = POLICY.review(REPOSITORY, BASE, HEAD, "test-token", opener, REPOSITORY_ID)
        self.assertEqual(result["snapshot_inputs"], "unchanged")
        self.assertTrue(POLICY.affects_snapshot(WIRE_PATH, WIRE_FILE))
        self.assertEqual(len(opener.requests), 6)
        urls = [request.full_url for request, _ in opener.requests]
        root = f"https://api.github.com/repos/{REPOSITORY}"
        self.assertEqual(
            urls[2:],
            [
                f"{root}/git/commits/{BASE}",
                f"{root}/git/trees/{'e' * 40}?recursive=1",
                f"{root}/git/commits/{HEAD}",
                f"{root}/git/trees/{'f' * 40}?recursive=1",
            ],
        )
        self.assertTrue(all(timeout == 20 for _, timeout in opener.requests))

    def test_wire_proof_keeps_added_high_advisory_and_main_exit_one(self):
        opener = Opener(
            missing_head([change()]),
            wire_comparison(),
            *proof_responses(BASE),
            *proof_responses(HEAD),
        )
        code, output = main_result(opener)
        self.assertEqual(code, 1)
        result = json.loads(output)
        self.assertEqual(result["snapshot_inputs"], "unchanged")
        self.assertEqual(result["blocked_advisories"], 1)
        self.assertEqual(result["findings"][0]["advisory"], "GHSA-abcd-1234-5678")

    def test_wire_proof_requires_existing_modified_exact_path_without_rename_metadata(self):
        for fields in (
            {"status": "added"},
            {"status": "removed"},
            {"status": "deleted"},
            {"status": "renamed", "previous_filename": "sdk/rust/src/old.rs"},
            {"status": "modified", "previous_filename": WIRE_PATH},
            {
                "filename": "sdk/rust/src/new.rs",
                "status": "renamed",
                "previous_filename": WIRE_PATH,
            },
            {"filename": "sdk/rust/src/lib.rs"},
            {"filename": "sdk/rust/build.rs"},
            {"filename": "sdk/rust/src/main.rs"},
            {"filename": "sdk/rust/src/other.rs"},
            {"filename": "sdk/rust/src/Wire_models.rs"},
        ):
            opener = Opener(
                missing_head([]),
                Response({"merge_base_commit": {"sha": BASE}, "files": [{**WIRE_FILE, **fields}]}),
            )
            with self.subTest(fields=fields), self.assertRaises(POLICY.ReviewError):
                POLICY.review(REPOSITORY, BASE, HEAD, "test-token", opener, REPOSITORY_ID)
            self.assertEqual(len(opener.requests), 2)

    def test_wire_proof_does_not_skip_paired_changed_inputs_in_either_order(self):
        for path in (
            "Cargo.toml",
            "sdk/rust/Cargo.toml",
            "sdk/rust/Cargo.lock",
            ".cargo/config",
            "sdk/rust/.cargo/config.toml",
            ".mvn/maven.config",
            "sdk/java/pom.xml",
            "sdk/rust/src/lib.rs",
            ".github/workflows/rust-dependency-graph.yml",
            ".github/workflows/maven-dependency-graph.yml",
            ".github/scripts/rust-dependency-snapshot.py",
            ".github/scripts/test_rust_dependency_snapshot.py",
            "unittest/__init__.py",
            "pathlib.py",
            "sitecustomize.py",
            "usercustomize.py",
        ):
            other = {"filename": path, "status": "modified"}
            for files in ([WIRE_FILE, other], [other, WIRE_FILE]):
                with self.subTest(path=path, first=files[0]), self.assertRaises(POLICY.ReviewError):
                    review(
                        missing_head([]),
                        Response({"merge_base_commit": {"sha": BASE}, "files": files}),
                        *proof_responses(BASE),
                        *proof_responses(HEAD),
                    )

    def test_wire_proof_checks_both_sides_and_caches_only_within_one_review(self):
        merge = "c" * 40
        for _ in range(2):
            opener = Opener(
                missing_head([]),
                wire_comparison(merge_base=merge),
                *proof_responses(merge),
                *proof_responses(HEAD),
                wire_comparison(merge_base=merge),
                *proof_responses(BASE),
            )
            result = POLICY.review(REPOSITORY, BASE, HEAD, "test-token", opener, REPOSITORY_ID)
            self.assertEqual(result["snapshot_inputs"], "unchanged")
            self.assertEqual(len(opener.requests), 9)
            urls = [request.full_url for request, _ in opener.requests]
            self.assertEqual(sum(f"/git/commits/{merge}" in url for url in urls), 1)
            self.assertIn(f"/compare/{merge}...{BASE}?per_page=1", urls[6])
        tree = regular_tree(BASE)
        tree["tree"][-1]["mode"] = "100755"
        with self.assertRaises(POLICY.ReviewError):
            review(
                missing_head([]),
                wire_comparison(merge_base=merge),
                *proof_responses(merge),
                *proof_responses(HEAD),
                wire_comparison(merge_base=merge),
                *proof_responses(BASE, tree),
            )
        with self.assertRaises(POLICY.ReviewError):
            review(
                missing_head([]),
                wire_comparison(merge_base=merge),
                *proof_responses(merge),
                *proof_responses(HEAD),
                wire_comparison(
                    {"filename": ".cargo/config", "status": "modified"}, merge_base=merge
                ),
                *proof_responses(BASE),
            )

    def test_wire_proof_refuses_missing_candidate_and_nonregular_endpoints(self):
        for commit in (BASE, HEAD):
            for fields in (
                {"mode": "100755"},
                {"mode": "120000"},
                {"mode": "160000", "type": "commit"},
                {"mode": "040000", "type": "tree"},
                {"type": "tree"},
                {"sha": None},
                {"sha": "A" * 40},
                {"sha": "main"},
            ):
                tree = regular_tree(commit)
                tree["tree"][-1].update(fields)
                before = proof_responses(BASE) if commit == HEAD else ()
                with (
                    self.subTest(commit=commit, fields=fields),
                    self.assertRaises(POLICY.ReviewError),
                ):
                    review(
                        missing_head([]), wire_comparison(), *before, *proof_responses(commit, tree)
                    )
            tree = regular_tree(commit)
            tree["tree"].pop()
            with self.subTest(commit=commit, missing=True), self.assertRaises(POLICY.ReviewError):
                review(
                    missing_head([]),
                    wire_comparison(),
                    *(proof_responses(BASE) if commit == HEAD else ()),
                    *proof_responses(commit, tree),
                )

    def test_wire_proof_refuses_ancestor_aliases_and_relevant_input_aliases(self):
        for ancestor in ("sdk", "sdk/rust", "sdk/rust/src"):
            for mode, kind in (("120000", "blob"), ("160000", "commit"), ("100644", "blob")):
                tree = regular_tree(BASE)
                next(entry for entry in tree["tree"] if entry["path"] == ancestor).update(
                    mode=mode, type=kind
                )
                with (
                    self.subTest(ancestor=ancestor, mode=mode),
                    self.assertRaises(POLICY.ReviewError),
                ):
                    review(missing_head([]), wire_comparison(), *proof_responses(BASE, tree))
        for path in (
            "Cargo.toml",
            "Cargo.lock",
            ".cargo",
            ".cargo/config.toml",
            ".mvn",
            "sdk/rust/Cargo.toml",
            "sdk/rust/README.md",
            "sdk/java/pom.xml",
            ".github/scripts",
            ".github/scripts/rust-dependency-snapshot.py",
            ".github/scripts/test_rust_dependency_snapshot.py",
            "unittest",
            "pathlib.py",
            "sitecustomize.py",
            "usercustomize.py",
            "unknown-link",
            "loom-change",
            ".agents",
            ".agents/skills",
            ".agents/skills/unknown-link",
        ):
            for mode, kind in (("120000", "blob"), ("160000", "commit")):
                tree = add_tree_path(regular_tree(HEAD), path, mode, kind)
                with self.subTest(path=path, mode=mode), self.assertRaises(POLICY.ReviewError):
                    review(
                        missing_head([]),
                        wire_comparison(),
                        *proof_responses(BASE),
                        *proof_responses(HEAD, tree),
                    )

    def test_wire_proof_excludes_only_exact_known_instruction_link_targets(self):
        names = (
            "loom-address-review loom-bench loom-change loom-debug loom-deploy "
            "loom-dev-setup loom-file-issue loom-investigate-ci loom-pre-push "
            "loom-release loom-review loom-ship-pr loom-writing"
        ).split()
        trees = []
        for commit in (BASE, HEAD):
            tree = regular_tree(commit)
            for name in names:
                target = ("../../.claude/skills/" + name).encode()
                sha = hashlib.sha1(
                    b"blob " + str(len(target)).encode() + b"\0" + target, usedforsecurity=False
                ).hexdigest()
                add_tree_path(tree, ".agents/skills/" + name, sha=sha)
            trees.append(tree)
        self.assertEqual(
            review(
                missing_head([]),
                wire_comparison(),
                *proof_responses(BASE, trees[0]),
                *proof_responses(HEAD, trees[1]),
            )["snapshot_inputs"],
            "unchanged",
        )
        trees[0]["tree"][-1]["sha"] = "d" * 40
        with self.assertRaises(POLICY.ReviewError):
            review(missing_head([]), wire_comparison(), *proof_responses(BASE, trees[0]))

    def test_wire_proof_rejects_unbound_commit_and_tree_identities(self):
        for data in (
            None,
            [],
            {},
            {"sha": HEAD, "tree": {"sha": "e" * 40}},
            {"sha": BASE},
            {"sha": BASE, "tree": None},
            {"sha": BASE, "tree": []},
            {"sha": BASE, "tree": {}},
            {"sha": BASE, "tree": {"sha": "main"}},
            {"sha": BASE, "tree": {"sha": "E" * 40}},
        ):
            opener = Opener(missing_head([]), wire_comparison(), Response(data))
            with self.subTest(data=data), self.assertRaises(POLICY.ReviewError):
                POLICY.review(REPOSITORY, BASE, HEAD, "test-token", opener, REPOSITORY_ID)
            self.assertEqual(len(opener.requests), 3)
        tree = regular_tree(BASE)
        tree["sha"] = "f" * 40
        with self.assertRaises(POLICY.ReviewError):
            review(missing_head([]), wire_comparison(), *proof_responses(BASE, tree))

    def test_wire_proof_requires_complete_wellformed_unique_trees(self):
        for fields in (
            {"truncated": True},
            {"truncated": None},
            {"truncated": 0},
            {"tree": None},
            {"tree": {}},
            {"tree": []},
            {"sha": None},
        ):
            tree = {**regular_tree(BASE), **fields}
            with self.subTest(fields=fields), self.assertRaises(POLICY.ReviewError):
                review(missing_head([]), wire_comparison(), *proof_responses(BASE, tree))
        for field in ("truncated", "sha", "tree"):
            tree = regular_tree(BASE)
            del tree[field]
            with self.subTest(missing=field), self.assertRaises(POLICY.ReviewError):
                review(missing_head([]), wire_comparison(), *proof_responses(BASE, tree))
        for entry in (
            None,
            [],
            {},
            tree_entry("sdk"),
            tree_entry("missing/parent/file"),
            tree_entry("sdk//file"),
            tree_entry("/absolute"),
            tree_entry("sdk/../file"),
            tree_entry("sdk/./file"),
            tree_entry("sdk/file/"),
            tree_entry("sdk\\file"),
            tree_entry("sdk/\nfile"),
            tree_entry("sdk/\x7ffile"),
            tree_entry("x" * 4097),
            tree_entry(123),
            tree_entry("other", "100664"),
            tree_entry("other", None),
            tree_entry("other", "100644", "commit"),
            tree_entry("other", sha="bad"),
            tree_entry("other", sha=None),
        ):
            tree = regular_tree(BASE)
            tree["tree"].append(entry)
            with self.subTest(entry=entry), self.assertRaises(POLICY.ReviewError):
                review(missing_head([]), wire_comparison(), *proof_responses(BASE, tree))
        for index in range(4):
            tree = regular_tree(BASE)
            tree["tree"].append(dict(tree["tree"][index]))
            with self.subTest(duplicate=index), self.assertRaises(POLICY.ReviewError):
                review(missing_head([]), wire_comparison(), *proof_responses(BASE, tree))
        for index in range(3):
            tree = regular_tree(BASE)
            tree["tree"].pop(index)
            with self.subTest(missing_ancestor=index), self.assertRaises(POLICY.ReviewError):
                review(missing_head([]), wire_comparison(), *proof_responses(BASE, tree))

    def test_wire_proof_api_errors_refuse_without_retry_at_every_read(self):
        for index in range(4):
            for failure in (
                TimeoutError("private proof diagnostic"),
                urllib.error.URLError("private proof diagnostic"),
                http.client.BadStatusLine("private proof diagnostic"),
                *(
                    urllib.error.HTTPError(ENDPOINT, code, "failure", {}, None)
                    for code in (302, 403, 404, 429, 503)
                ),
                Response({}, status=302),
                Response({}, read_error=http.client.IncompleteRead(b"private proof diagnostic", 5)),
            ):
                responses = [*proof_responses(BASE), *proof_responses(HEAD)]
                responses[index] = failure
                opener = Opener(missing_head([]), wire_comparison(), *responses)
                with self.subTest(index=index, failure=type(failure).__name__):
                    code, output = main_result(opener)
                    self.assertEqual(code, 2)
                    self.assertNotIn("private proof diagnostic", output)
                    self.assertNotIn("test-token", output)
                    self.assertEqual(len(opener.requests), index + 3)

    def test_wire_proof_response_entry_and_commit_limits_fail_closed(self):
        for index in range(4):
            for raw in (b"{", b" " * (POLICY.MAX_COMPARE_BYTES + 1)):
                responses = [*proof_responses(BASE), *proof_responses(HEAD)]
                responses[index] = Response({}, raw=raw)
                opener = Opener(missing_head([]), wire_comparison(), *responses)
                with self.subTest(index=index, size=len(raw)):
                    self.assertEqual(main_result(opener)[0], 2)
                    self.assertEqual(len(opener.requests), index + 3)
        tree = regular_tree(BASE)
        tree["tree"].extend(
            tree_entry(f"file-{index}") for index in range(POLICY.MAX_TREE_ENTRIES - 3)
        )
        with self.assertRaisesRegex(POLICY.ReviewError, "Incomplete Git tree"):
            review(missing_head([]), wire_comparison(), *proof_responses(BASE, tree))
        opener = Opener()
        cache = {str(index): True for index in range(POLICY.MAX_PROOF_COMMITS)}
        with self.assertRaisesRegex(POLICY.ReviewError, "commit limit"):
            POLICY.source_tree_proof(
                "https://api.github.com/repos/owner/project", BASE, "token", opener, cache
            )
        self.assertEqual(opener.requests, [])

    def test_added_high_and_critical_fail_but_lower_and_removed_pass(self):
        result = review(
            Response([change("low"), change("moderate"), change("critical", "removed")])
        )
        self.assertEqual(result["blocked_advisories"], 0)
        result = review(Response([change("high"), change("critical")]))
        self.assertEqual(result["blocked_advisories"], 2)
        self.assertEqual([row["severity"] for row in result["findings"]], ["high", "critical"])

    def test_empty_diff_is_complete(self):
        self.assertEqual(
            review(Response([])), {"changes": 0, "blocked_advisories": 0, "findings": []}
        )

    def test_later_page_findings_and_query_order(self):
        opener = Opener(
            Response([], headers={"Link": f'<{ENDPOINT}?page=2&per_page=100>; rel="next"'}),
            Response([change()]),
        )
        result = POLICY.review(REPOSITORY, BASE, HEAD, "test-token", opener, REPOSITORY_ID)
        self.assertEqual(result["blocked_advisories"], 1)
        self.assertEqual(len(opener.requests), 2)
        self.assertEqual(opener.requests[1][0].full_url, ENDPOINT + "?per_page=100&page=2")
        self.assertEqual(opener.requests[0][0].get_header("Authorization"), "Bearer test-token")
        self.assertEqual(opener.requests[0][1], 20)

    def test_canonical_repository_id_links_are_accepted(self):
        opener = Opener(
            Response([], headers={"Link": f'<{CANONICAL}?per_page=100&page=2>; rel="next"'}),
            Response([change()]),
        )
        result = POLICY.review(REPOSITORY, BASE, HEAD, "test-token", opener, REPOSITORY_ID)
        self.assertEqual(result["blocked_advisories"], 1)
        self.assertEqual(opener.requests[1][0].full_url, ENDPOINT + "?per_page=100&page=2")

    def test_invalid_numeric_repository_identity_fails(self):
        for repository_id in (None, True, "1234", -1, 2**63):
            with self.subTest(repository_id=repository_id), self.assertRaises(POLICY.ReviewError):
                POLICY.review(REPOSITORY, BASE, HEAD, "token", Opener(), repository_id)

    def test_empty_snapshot_header_and_encoded_empty_list_pass(self):
        for header in ("", base64.b64encode(b"[]").decode()):
            with self.subTest(header=header):
                self.assertEqual(
                    review(
                        Response(
                            [], headers={"x-github-dependency-graph-snapshot-warnings": header}
                        )
                    )["blocked_advisories"],
                    0,
                )

    def test_incomplete_or_malformed_snapshots_fail(self):
        for raw in (b'["missing snapshot"]', b"{}", b"null", b"not JSON"):
            with self.subTest(raw=raw), self.assertRaises(POLICY.ReviewError):
                review(
                    Response(
                        [],
                        headers={
                            "x-github-dependency-graph-snapshot-warnings": base64.b64encode(
                                raw
                            ).decode()
                        },
                    )
                )
        with self.assertRaises(POLICY.ReviewError):
            review(Response([], headers={"x-github-dependency-graph-snapshot-warnings": "%%%"}))

    def test_missing_head_snapshot_checks_advisories_when_inputs_are_unchanged(self):
        opener = Opener(
            missing_head([change()]),
            comparison(["frontend/src/example.ts", "sdk/java/src/main/java/example.java"]),
        )
        result = POLICY.review(REPOSITORY, BASE, HEAD, "test-token", opener, REPOSITORY_ID)
        self.assertEqual(result["blocked_advisories"], 1)
        self.assertEqual(
            opener.requests[1][0].full_url,
            f"https://api.github.com/repos/{REPOSITORY}/compare/{BASE}...{HEAD}?per_page=1",
        )

    def test_missing_snapshot_requires_a_complete_diff_on_both_sides(self):
        with self.assertRaises(POLICY.ReviewError):
            review(missing_head([]), comparison(["docs/example.md"] * 300))
        with self.assertRaises(POLICY.ReviewError):
            review(
                missing_head([]),
                comparison(["docs/example.md"], merge_base="c" * 40),
                comparison(["sdk/rust/Cargo.toml"], merge_base="c" * 40),
            )
        self.assertEqual(
            review(
                missing_head([]),
                comparison(["docs/example.md"], merge_base="c" * 40),
                comparison(["README.md"], merge_base="c" * 40),
            )["blocked_advisories"],
            0,
        )

    def test_missing_snapshot_refuses_modified_build_inputs(self):
        for path in (
            "sdk/java/pom.xml",
            ".mvn/maven.config",
            ".cargo/config.toml",
            "sdk/rust/src/lib.rs",
            ".github/scripts/rust-dependency-snapshot.py",
            ".github/scripts/test_rust_dependency_snapshot.py",
            ".github/workflows/maven-dependency-graph.yml",
            "unittest/__init__.py",
            "pathlib.py",
            "sitecustomize.py",
        ):
            with self.subTest(path=path), self.assertRaises(POLICY.ReviewError):
                review(missing_head([]), comparison([path]))

    def test_missing_snapshot_accepts_only_the_scheduler_change_in_submission_workflows(self):
        expression = "$" + "{{ "
        condition = expression + "github.event_name == 'pull_request'"
        patch = (
            "@@ -1,2 +1,6 @@\n+concurrency:\n"
            f"+  group: {expression}github.workflow }}}}-{condition} && github.ref || github.sha }}}}\n"
            f"+  cancel-in-progress: {condition} }}}}\n+\n permissions:\n   contents: read"
        )
        file = {
            "filename": ".github/workflows/rust-dependency-graph.yml",
            "status": "modified",
            "additions": 4,
            "deletions": 0,
            "patch": patch,
        }
        data = {"merge_base_commit": {"sha": BASE}, "files": [file]}
        self.assertEqual(review(missing_head([]), Response(data))["snapshot_inputs"], "unchanged")
        for changes in (
            {"patch": None},
            {"deletions": 1},
            {"patch": patch.replace(" permissions:", " jobs:")},
            {"status": "renamed", "previous_filename": "sdk/rust/Cargo.toml"},
        ):
            with self.subTest(changes=changes), self.assertRaises(POLICY.ReviewError):
                review(missing_head([]), Response({**data, "files": [{**file, **changes}]}))

    def test_missing_snapshot_accepts_only_the_rust_sdk_version_bump_and_its_markdown(self):
        patch = (
            '@@ -1,6 +1,6 @@\n [package]\n name = "clickhouse-loom"\n-version = "0.1.1"\n'
            '+version = "0.1.2"\n edition = "2021"\n rust-version = "1.85"\n'
            ' description = "Rust SDK for ClickHouse Loom."'
        )
        file = {
            "filename": "sdk/rust/Cargo.toml",
            "status": "modified",
            "additions": 1,
            "deletions": 1,
            "patch": patch,
        }
        readme = {"filename": "sdk/rust/README.md", "status": "modified"}
        data = {"merge_base_commit": {"sha": BASE}, "files": [file, readme]}
        self.assertEqual(review(missing_head([]), Response(data))["snapshot_inputs"], "unchanged")
        dependency = (
            '@@ -1,3 +1,3 @@\n [package]\n [dependencies.base64]\n-version = "0.22"\n'
            '+version = "0.23"'
        )
        # The removal under [package] and an added `version` dependency in a later hunk.
        two_hunks = (
            '@@ -1,5 +1,4 @@\n [package]\n name = "clickhouse-loom"\n-version = "0.1.1"\n'
            ' edition = "2021"\n rust-version = "1.85"\n'
            '@@ -28,3 +27,4 @@\n log = "0.4"\n httpdate = "1"\n+version = "0.1.2"\n tokio = "1"'
        )
        indented = (
            '@@ -1,3 +1,3 @@\n [package]\n   [dependencies.base64]\n-version = "0.22"\n'
            '+version = "0.23"'
        )
        dependency_first = dependency.replace(
            "@@ -1,3 +1,3 @@\n [package]\n", "@@ -1,2 +1,2 @@\n", 1
        )
        # A string opened on line 1 can hold the `[package]` line a later hunk starts with.
        below_line_one = patch.replace("@@ -1,6 +1,6 @@", "@@ -2,6 +2,6 @@")
        no_change = '@@ -1,2 +1,2 @@\n [package]\n name = "clickhouse-loom"'
        for changes in (
            {"patch": None},
            {"additions": 2},
            {"filename": "sdk/rust/examples/Cargo.toml"},
            {"status": "renamed", "previous_filename": "sdk/rust/Cargo.toml"},
            {"patch": patch.replace("version", "rust-version", 1)},
            {"patch": patch.replace('+version = "0.1.2"', '+rust-version = "1.90"')},
            {"patch": below_line_one},
            {"patch": no_change},
            {"patch": dependency},
            {"patch": dependency_first},
            {"patch": two_hunks},
            {"patch": indented},
            {"patch": patch.replace("\n", "\r\n")},
        ):
            with self.subTest(changes=changes), self.assertRaises(POLICY.ReviewError):
                review(missing_head([]), Response({**data, "files": [{**file, **changes}]}))
        with self.assertRaises(POLICY.ReviewError):
            review(missing_head([]), comparison(["sdk/rust/.cargo/README.md"]))

    def test_a_version_bump_of_the_rust_sdk_manifest_as_it_is_laid_out_passes(self):
        # The bump must fall in one hunk from line 1, so `version` stays near `[package]`.
        old = (ROOT / "sdk/rust/Cargo.toml").read_text().splitlines()
        at = next(i for i, line in enumerate(old) if line.startswith("version = "))
        new = [*old[:at], 'version = "99.0.0"', *old[at + 1 :]]
        hunk = "\n".join(list(difflib.unified_diff(old, new, n=3, lineterm=""))[2:])
        file = {"status": "modified", "additions": 1, "deletions": 1, "patch": hunk}
        self.assertTrue(POLICY.package_version_only("sdk/rust/Cargo.toml", file))

    def test_missing_snapshot_checks_the_old_name_of_a_renamed_input(self):
        data = {
            "merge_base_commit": {"sha": BASE},
            "files": [
                {"filename": "example.txt", "status": "renamed", "previous_filename": "pom.xml"}
            ],
        }
        with self.assertRaises(POLICY.ReviewError):
            review(missing_head([]), Response(data))

    def test_http_and_timeout_fail_without_retry(self):
        for code in (403, 404, 429, 503):
            opener = Opener(urllib.error.HTTPError(ENDPOINT, code, "failure", {}, None))
            with self.subTest(code=code), self.assertRaises(POLICY.ReviewError):
                POLICY.review(REPOSITORY, BASE, HEAD, "test-token", opener, REPOSITORY_ID)
            self.assertEqual(len(opener.requests), 1)
        with self.assertRaises(POLICY.ReviewError):
            review(TimeoutError("fixture timeout"))

    def test_redirects_are_not_followed(self):
        self.assertIsNone(
            POLICY.NoRedirect().redirect_request(None, None, 302, "", {}, "https://example.invalid")
        )
        with self.assertRaises(POLICY.ReviewError):
            review(Response([], status=302))

    def test_unknown_severity_and_malformed_schema_fail(self):
        malformed = [
            None,
            [],
            {},
            {**change(), "vulnerabilities": None},
            {**change(), "name": None},
            {**change(), "change_type": "changed"},
            change("unknown"),
            {**change(), "vulnerabilities": [{"severity": "high"}]},
        ]
        for row in malformed:
            with self.subTest(row=row), self.assertRaises(POLICY.ReviewError):
                review(Response([row]))
        for raw in (b"{", b"{}", b"null", b'"not a list"'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                review(Response([], raw=raw))

    def test_response_record_and_vulnerability_bounds_fail_closed(self):
        responses = [
            Response([], raw=b" " * (POLICY.MAX_BYTES + 1)),
            Response([change()] * (POLICY.MAX_CHANGES + 1)),
            Response([{**change(), "vulnerabilities": change()["vulnerabilities"] * 101}]),
            Response([{**change(), "name": "x" * 4097}]),
        ]
        for response in responses:
            with (
                self.subTest(size=len(response.body.getvalue())),
                self.assertRaises(POLICY.ReviewError),
            ):
                review(response)

    def test_unexpected_or_malformed_next_link_fails_before_request(self):
        links = [
            '<https://example.invalid/>; rel="next"',
            f'<https://api.github.com/repositories/9999/dependency-graph/compare/{BASE}...{HEAD}?per_page=100&page=2>; rel="next"',
            f'<{ENDPOINT}?per_page=100&page=1>; rel="next"',
            f'<{ENDPOINT}?per_page=100&page=3>; rel="next"',
            f'<{ENDPOINT}?per_page=100&page=2&extra=1>; rel="next"',
            f'<{ENDPOINT}?per_page=100&page=2#fragment>; rel="next"',
            f'<{ENDPOINT}?per_page=100&page=2>; rel="next", <{ENDPOINT}>; rel="next"',
            "malformed",
        ]
        for link in links:
            opener = Opener(Response([], headers={"Link": link}))
            with self.subTest(link=link), self.assertRaises(POLICY.ReviewError):
                POLICY.review(REPOSITORY, BASE, HEAD, "test-token", opener, REPOSITORY_ID)
            self.assertEqual(len(opener.requests), 1)

    def test_page_limit_fails_instead_of_truncating_successfully(self):
        opener = Opener(
            *(
                Response(
                    [], headers={"Link": f'<{ENDPOINT}?per_page=100&page={page + 1}>; rel="next"'}
                )
                for page in range(1, POLICY.MAX_PAGES + 1)
            )
        )
        with self.assertRaisesRegex(POLICY.ReviewError, "page limit"):
            POLICY.review(REPOSITORY, BASE, HEAD, "test-token", opener, REPOSITORY_ID)
        self.assertEqual(len(opener.requests), POLICY.MAX_PAGES)

    def test_complete_response_can_exceed_requested_page_size(self):
        result = review(Response([change("low")] * 842))
        self.assertEqual(result["changes"], 842)
        self.assertEqual(result["blocked_advisories"], 0)

    def test_total_record_budget_applies_across_pages(self):
        first = Response(
            [change("low")] * 600,
            headers={"Link": f'<{CANONICAL}?per_page=100&page=2>; rel="next"'},
        )
        result = review(first, Response([change("low")] * 399 + [change("high")]))
        self.assertEqual(result["changes"], POLICY.MAX_CHANGES)
        self.assertEqual(result["blocked_advisories"], 1)
        first = Response(
            [change("low")] * 600,
            headers={"Link": f'<{CANONICAL}?per_page=100&page=2>; rel="next"'},
        )
        with self.assertRaisesRegex(POLICY.ReviewError, "total record limit"):
            review(first, Response([change("low")] * 401))

    def test_report_is_bounded_without_losing_failure_count(self):
        row = {**change(), "name": "x\n::error::fixture" * 30}
        result = review(Response([row] * POLICY.PAGE_SIZE))
        self.assertEqual(result["blocked_advisories"], POLICY.PAGE_SIZE)
        self.assertEqual(len(result["findings"]), POLICY.MAX_FINDINGS)
        self.assertEqual(len(result["findings"][0]["name"]), 200)
        self.assertNotIn("\n", json.dumps(result))

    def test_invalid_request_inputs_fail_before_network(self):
        for args in (
            ("https://example.invalid", BASE, HEAD, "token"),
            (REPOSITORY, "main", HEAD, "token"),
            (REPOSITORY, BASE, HEAD, ""),
        ):
            opener = Opener()
            with self.subTest(args=args), self.assertRaises(POLICY.ReviewError):
                POLICY.review(*args, opener, REPOSITORY_ID)
            self.assertEqual(opener.requests, [])

    def test_main_exit_codes_and_no_raw_failure_output(self):
        with tempfile.TemporaryDirectory() as directory:
            event_path = Path(directory) / "event.json"
            event_path.write_text(
                json.dumps(
                    {
                        "repository": {"id": REPOSITORY_ID},
                        "pull_request": {"base": {"sha": BASE}, "head": {"sha": HEAD}},
                    }
                )
            )
            env = {
                "GITHUB_EVENT_PATH": str(event_path),
                "GITHUB_REPOSITORY": REPOSITORY,
                "GITHUB_TOKEN": "test-token",
            }
            for response, expected in (
                (Response([]), 0),
                (Response([change()]), 1),
                (TimeoutError("private diagnostic fixture"), 2),
                (http.client.BadStatusLine("private diagnostic fixture"), 2),
                (
                    Response(
                        [], read_error=http.client.IncompleteRead(b"private diagnostic fixture", 5)
                    ),
                    2,
                ),
            ):
                output = io.StringIO()
                with (
                    patch.dict(os.environ, env),
                    patch.object(
                        POLICY.urllib.request, "build_opener", return_value=Opener(response)
                    ),
                    redirect_stdout(output),
                ):
                    self.assertEqual(POLICY.main(), expected)
                self.assertNotIn("test-token", output.getvalue())
                self.assertNotIn("private diagnostic fixture", output.getvalue())

    def test_workflow_uses_only_public_compute_and_readonly_api(self):
        self.assertEqual(WORKFLOW["permissions"], {"contents": "read"})
        job = WORKFLOW["jobs"]["dependencies"]
        self.assertEqual(job["if"], "github.event.repository.private == false")
        self.assertEqual(job["runs-on"], "ubuntu-latest")
        self.assertEqual(job["timeout-minutes"], 5)
        self.assertEqual(len(job["steps"]), 1)
        self.assertNotIn("uses", job["steps"][0])


if __name__ == "__main__":
    unittest.main()
