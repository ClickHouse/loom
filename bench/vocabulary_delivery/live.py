"""The server side of a live run: the fixture repository and its index, the run's
namespaces and what each holds, every request the plugin driver asks for, and the
comparison of each `off` pack with the same request on the reference namespaces.

The reference namespaces hold the same memories as `off`: `none` is sent each `off`
request without its vocabulary fields (a plugin without the feature), `bare` holds the
fixture's entries without notes or refs, each registered with its notes first, so an
older version of it had them: the presence read may answer yes for such a namespace
(docs/architecture/team-vocabulary.md#the-vocabulary-cache), and its packs must still
match. Each receives exactly the `off` arm's requests, in order, so their packs stay
comparable.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import httpx

from bench._http import post
from bench.bench_namespaces import register_bench_namespace_sync, remember_bench_namespace
from bench.vocabulary_delivery.arms import (
    Call,
    Fixture,
    memory_bodies,
    normalized,
    ontology_bodies,
    strip_vocabulary_fields,
)
from bench.vocabulary_delivery.scoring import (
    COST_MATCH_BYTES,
    COST_PATHS_BYTES,
    HookCost,
    PackPair,
)

DRIVER = Path(__file__).resolve().parent / "plugin_driver.mjs"
PLUGIN = Path(__file__).resolve().parents[2] / "integrations" / "claude-code-plugin"
# The fixture repository's git: the run's own commit identity, and no user or system
# config, whose signing key or hooks path would run on every fixture commit.
GIT_ENV = {
    "GIT_AUTHOR_NAME": "vocabulary bench",
    "GIT_AUTHOR_EMAIL": "bench@loom.local",
    "GIT_COMMITTER_NAME": "vocabulary bench",
    "GIT_COMMITTER_EMAIL": "bench@loom.local",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}
FIXTURE_COMMIT = "vocabulary delivery fixture"
# The namespaces each `off` pack is compared on (the module's docstring).
REFERENCES = ("none", "bare")
# The hook cost check's prompt; its manifest's sizes are the gate's (`scoring`).
COST_PROMPT_CHARS = 2000
COST_RUNS = 51


class DriverError(RuntimeError):
    pass


# --- the fixture repository ------------------------------------------------------------


def git(repo: Path, *args: str) -> str:
    env = {**os.environ, **GIT_ENV}
    done = subprocess.run(
        ["git", "-C", str(repo), *args], env=env, capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


def _server_owned(item: Path) -> bool:
    """`.git` and the server's locks beside it (`.git.clone-lock`, `.git.fetch-lock`)."""
    return item.name == ".git" or (item.name.startswith(".git.") and item.name.endswith("-lock"))


def prepare_repo(fixture: Path, repo: Path) -> str:
    """The fixture's tree as the head of `repo`, made on first use in a missing or empty
    directory (one a server holds a clone lock in counts as empty). A repository the
    bench made before is brought back to the fixture by a new commit, since the index
    follows the head forward (a drift run leaves its edits). Returns the head."""
    repo.mkdir(parents=True, exist_ok=True)
    if not (repo / ".git").exists():
        if not all(_server_owned(item) for item in repo.iterdir()):
            raise SystemExit(f"{repo} holds files and no repository: name an empty directory")
        git(repo, "init", "-q", "-b", "main")
    elif git(repo, "log", "--format=%s", "--max-parents=0", "HEAD") != FIXTURE_COMMIT:
        raise SystemExit(f"{repo} is not a repository this bench made")
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "exclude").write_text("/.git.*-lock\n", encoding="utf-8")
    for item in repo.iterdir():
        if not _server_owned(item):
            shutil.rmtree(item) if item.is_dir() else item.unlink()
    shutil.copytree(fixture, repo, dirs_exist_ok=True)
    git(repo, "add", "-A")
    if git(repo, "status", "--porcelain"):
        git(repo, "commit", "-q", "-m", FIXTURE_COMMIT)
    return git(repo, "rev-parse", "HEAD")


# The lines of the CLI's stderr a failed backfill's error carries.
BACKFILL_STDERR_LINES = 5


def backfill(org: str, code_namespace: str) -> None:
    """Index the repository's head with this checkout's CLI, in this shell's environment
    (the server's: its ClickHouse and LOOM_CODE_REPOS_JSON). A failure raises
    RuntimeError with the end of the CLI's stderr, which says why."""
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "server.cli",
            "code",
            "backfill",
            "--org",
            org,
            "--namespace",
            code_namespace,
            "--no-fetch",
            "--no-edges-second-pass",
            "--workers",
            "1",
        ],
        capture_output=True,
        text=True,
    )
    if done.returncode:
        tail = "\n".join(done.stderr.strip().splitlines()[-BACKFILL_STDERR_LINES:])
        raise RuntimeError(f"loom code backfill exited {done.returncode}: {tail}")


# --- the server ------------------------------------------------------------------------


class Loom:
    """One server: every request of the run, with failures counted in `errors`."""

    def __init__(self, client: httpx.Client, base_url: str, token: str, org: str):
        self.client = client
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.org = org
        self.errors: list[str] = []
        self.pairs: list[PackPair] = []
        self.with_refs: set[tuple[str, str, str]] = set()

    def response(self, op: str, body: Mapping[str, Any]) -> httpx.Response:
        return post(self.client, f"{self.base_url}/v1/{op}", body, token=self.token, attempts=3)

    def post(self, op: str, body: Mapping[str, Any]) -> Any:
        return self.response(op, body).json()

    def call(self, op: str, body: dict[str, Any]) -> Any:
        """A request the plugin makes: its answer, or None (counted) when it failed, as
        the hook reads a request that did not answer."""
        try:
            return self.post(op, body)
        except Exception as e:  # noqa: BLE001 — a failed request is counted, not fatal
            self.errors.append(f"{op}: {e}")
            return None

    def health(self) -> dict[str, Any]:
        r = self.client.get(f"{self.base_url}/v1/health", timeout=30)
        r.raise_for_status()
        out: dict[str, Any] = r.json()
        return out

    # --- setup ---------------------------------------------------------------------

    def start_namespace(self, namespace: str, description: str, *, keep: bool) -> None:
        remember_bench_namespace(self.org, namespace)
        register_bench_namespace_sync(
            lambda path, body: self.post(path.removeprefix("/v1/"), body),
            org=self.org,
            namespace=namespace,
            description=description,
            keep=keep,
        )

    def write_memories(self, namespace: str, fixture: Fixture) -> None:
        """The fixture's rows, the governed definition promoted, as an admin approves it."""
        for body in memory_bodies(self.org, namespace, fixture.memories):
            self.post("memory.set", {**body, "wait_for_verdict": True})  # searchable at once
            if body.get("memory_type") != "definition":
                continue
            row = self.post(
                "memory.get",
                {
                    "org": self.org,
                    "namespace": namespace,
                    "agent": "-",
                    "memory_key": body["memory_key"],
                },
            )
            self.post(
                "memory.promote",
                {
                    "org": self.org,
                    "namespace": namespace,
                    "agent": "-",
                    "memory_key": body["memory_key"],
                    "rationale": "the team's definition",
                    "approved_sha256": row["content_sha256"],
                },
            )

    def register(self, body: dict[str, Any]) -> None:
        """`namespace.register_ontology`, the entry kept in `self.with_refs` while it has
        refs."""
        self.post("namespace.register_ontology", body)
        entry = (body["namespace"], body["kind"], body["name"])
        if body.get("code_refs"):
            self.with_refs.add(entry)
        else:
            self.with_refs.discard(entry)

    def register_vocabulary(
        self, namespace: str, fixture: Fixture, repo: str, *, bare: bool = False
    ) -> None:
        for body in ontology_bodies(self.org, namespace, fixture.entries, repo):
            self.register(body)
        if bare:
            for body in ontology_bodies(self.org, namespace, fixture.entries, repo, bare=True):
                self.register(body)

    def release_refs(self) -> None:
        """Clear the refs of every entry the run registered with some. A namespace's
        erasure leaves its refs, which live in the code namespace's table, and the refs
        worker would follow them after the run."""
        for namespace, kind, name in sorted(self.with_refs):
            body = {"org": self.org, "namespace": namespace, "kind": kind, "name": name}
            try:
                self.register({**body, "code_refs": []})
            except Exception as e:  # noqa: BLE001 — cleanup, never the measurement
                print(f"refs of {namespace} {name} left: {e}", file=sys.stderr)

    def manifest(self, namespace: str) -> dict[str, Any]:
        """The startup manifest of `namespace`, as the plugin asks for it."""
        answer = self.post(
            "context.pack",
            {
                "org": self.org,
                "namespace": namespace,
                "agent": "bench",
                "mode": "startup",
                "token_budget": 1200,
                "vocabulary_manifest": True,
            },
        )
        manifest = answer.get("vocabulary_manifest")
        if not isinstance(manifest, dict):
            raise SystemExit(f"{namespace}: the startup pack returned no vocabulary manifest")
        return manifest

    # --- the off arm's comparison ---------------------------------------------------

    def comparing(self, names: Mapping[str, str], label: Callable[[dict[str, Any]], str]) -> Call:
        """The `off` arm's call: each pack is sent again to `none`, without its
        vocabulary fields, and to `bare`, and each answer kept beside the `off` one. A
        pack either side failed is kept as a pair with its error, which fails the gate;
        only an `off` request's failure is a request error of the `off` event."""

        def call(op: str, body: dict[str, Any]) -> Any:
            if op != "context.pack":
                return self.call(op, body)
            try:
                off = self.response(op, body)
            except Exception as e:  # noqa: BLE001 — a failed request is counted, not fatal
                self.errors.append(f"{op}: {e}")
                self.pairs += [PackPair(label(body), ref, error=f"off: {e}") for ref in REFERENCES]
                return None
            for ref, sent in (("none", strip_vocabulary_fields(body)), ("bare", body)):
                self._compare(off, names, ref, {**sent, "namespace": names[ref]}, label(body))
            return off.json()

        return call

    def _compare(
        self,
        off: httpx.Response,
        names: Mapping[str, str],
        ref: str,
        body: dict[str, Any],
        label: str,
    ) -> None:
        try:
            other = self.response("context.pack", body)
        except Exception as e:  # noqa: BLE001 — a failed request is counted, not fatal
            # Not in `errors`: the `off` event's own requests answered.
            self.pairs.append(PackPair(label, ref, error=f"{ref}: {e}"))
            return
        self.pairs.append(
            PackPair(
                label=label,
                reference=ref,
                off_json=normalized(off.text, names["off"]),
                ref_json=normalized(other.text, names[ref]),
                off_rendered=normalized(str(off.json().get("rendered", "")), names["off"]),
                ref_rendered=normalized(str(other.json().get("rendered", "")), names[ref]),
            )
        )


def pack_label(body: Mapping[str, Any]) -> str:
    """Which `off` pack a comparison read: the startup's or a prompt's recall."""
    if body.get("mode") == "startup":
        return f"off startup {body.get('session_id', '')}"
    return f"off recall {body.get('session_id', '')}"


# --- the plugin driver -------------------------------------------------------------------


class PluginDriver:
    """The node process that replays hook events (`plugin_driver.mjs`), with its own
    temporary directory for the session files and as its home, so no state of this
    machine's plugin is read or written."""

    def __init__(self, plugin: Path = PLUGIN, node: str = "node"):
        self.tmp = tempfile.TemporaryDirectory(prefix="vocabulary-bench-")
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": self.tmp.name,
            "TMPDIR": self.tmp.name,
        }
        self.proc = subprocess.Popen(
            [node, str(DRIVER), str(plugin)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            env=env,
            text=True,
            bufsize=1,
        )

    def __enter__(self) -> PluginDriver:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self.proc.stdin:
            self.proc.stdin.close()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.tmp.cleanup()

    def _line(self, obj: Mapping[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(obj) + "\n")
        self.proc.stdin.flush()

    def send(self, event: Mapping[str, Any], call: Call) -> dict[str, Any]:
        """One event: every server call it asks for answered through `call`, then its
        result."""
        assert self.proc.stdout is not None
        self._line(event)
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise DriverError(f"the driver exited on {event.get('op')}")
            msg = json.loads(line)
            if "call" in msg:
                self._line({"answer": call(msg["call"], msg["body"])})
            elif "result" in msg:
                result: dict[str, Any] = msg["result"]
                return result
            else:
                raise DriverError(str(msg.get("error", msg)))

    def start(self, key: str, *, scope: dict[str, Any], vocabulary: bool, call: Call) -> Any:
        """The session start's pack under `key`; returns its answer."""
        kept: dict[str, Any] = {}

        def keep(op: str, body: dict[str, Any]) -> Any:
            kept["answer"] = call(op, body)
            return kept["answer"]

        self.send({"op": "start", "key": key, "scope": scope, "vocabulary": vocabulary}, keep)
        return kept.get("answer")

    def prompt(self, event: dict[str, Any], call: Call) -> dict[str, Any]:
        return self.send({"op": "prompt", **event}, call)

    def file(self, event: dict[str, Any], call: Call) -> dict[str, Any]:
        return self.send({"op": "file", **event}, call)

    def cost(self) -> HookCost:
        def no_call(op: str, body: dict[str, Any]) -> Any:
            raise DriverError(f"the cost check asked for {op}")

        r = self.send(
            {
                "op": "cost",
                "match_bytes": COST_MATCH_BYTES,
                "paths_bytes": COST_PATHS_BYTES,
                "prompt_chars": COST_PROMPT_CHARS,
                "runs": COST_RUNS,
            },
            no_call,
        )
        return HookCost(
            prompt_parse_ms=float(r["prompt_parse_ms"]),
            match_ms=float(r["match_ms"]),
            file_ms=float(r["file_ms"]),
            match_bytes=int(r["match_bytes"]),
            paths_bytes=int(r["paths_bytes"]),
        )


def wait_checked(loom: Loom, code_namespace: str, head: str, *, timeout_s: float = 120) -> None:
    """Wait until the refs worker checked the index at `head` (its `ontology_refs_checked`
    mark), which needs LOOM_BACKGROUND_WORKERS on; TimeoutError past `timeout_s`."""
    deadline = time.monotonic() + timeout_s
    while True:
        status = loom.post(
            "code.index_status", {"org": loom.org, "namespace": code_namespace, "brief": False}
        )
        mark = (status.get("state") or {}).get("ontology_refs_checked") or {}
        if mark.get("value") == head:
            return
        if time.monotonic() > deadline:
            raise TimeoutError(f"the refs worker did not check {head[:12]} in {timeout_s:.0f} s")
        time.sleep(1)
