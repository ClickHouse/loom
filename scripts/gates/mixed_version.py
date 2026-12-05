"""Builds N-1 and N side by side on one ClickHouse (a rolling upgrade).

Boots the base build (default: the merge base with origin/main) on an empty
ClickHouse, then this checkout, which applies its newer migrations, then the
base again: the N-1 replica restarting on N's schema. A third process runs
this checkout with a changed dashboard bundle, as N+1's frontend would be.
Then it writes from each build and reads from the other, and checks:

- memories, runs and conflict verdicts one build wrote read back whole on the
  other, and survive the other build's version writes;
- a column only a newer schema has (`ALTER ADD` here, as N+1's migration
  would) survives a version write by a build that does not know it
  (server/core/rmt_carry.py);
- a build that boots on a ledger with migrations it does not carry logs the
  WARNING naming them;
- every asset a build's dashboard page names loads from a replica of the other
  build (needs npm);
- after the cross-boot each build answers ready;
- N repairs each build's hashed promotion stub without changing its saved copy or
  borrowing an attestation for different content; the pinned base must save a
  lossy native projection;
- each build answers `insights.query` on the analyst entities at N's version,
  and no logged statement text or error holds the scope key or its pads
  (both skipped where N-1 has no analysis plane);
- with every process on `LOOM_BACKGROUND_WORKERS=auto`, exactly one process
  runs the workers, and it is N+1: its tree carries one no-op migration more,
  so N hands the lease over to it.

The rules these check are docs/architecture/rolling-upgrades.md. ClickHouse
runs in a throwaway container on its default config, so custom settings take
`SQL_`. `LOOM_CH_CONTAINER` gives the throwaway container an isolated name,
as in `dev/ci_start_clickhouse.sh`. The gate needs docker; without it, or `git`,
it skips with exit 0, or fails with `--require` (CI).

    python scripts/gates/mixed_version.py [--base REV] [--keep] [--require]
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:  # run as a file: this checkout's server, not an installed one
    sys.path.insert(0, str(ROOT))

from server.core.sql_literal import sql_string  # noqa: E402
from server.insights.domain import analysis as boundary  # noqa: E402

CH_IMAGE = os.environ.get("LOOM_CLICKHOUSE_IMAGE", "clickhouse/clickhouse-server:26.10.4.207")
CH_PASSWORD = "loomdev"
JWT_SECRET = "mixed-version-gate-secret-" + "0" * 32
# How long the carrying processes may take to acknowledge a new column
# (server/core/rmt_carry.py `ACK_WAIT_S`).
CARRY_ACK_WAIT_S = 120.0
# The N+1 bundle: one line more in the entry module changes its hashed name.
NEXT_BUNDLE_LINE = '\nconsole.debug("mixed-version gate: the N+1 bundle");\n'
# How long a published asset or a settled lease may take to show.
SETTLE_S = 90.0
# This build promotes the native JSON projection, omitting null and empty fields.
LOSSY_PROMOTION_BASE = "f189681c6b6c85f83737aa7da6a97c7880f9ad90"
EVENT_VIEWS_BASE = "47b479dcdae4c089aef2690428fa4c9a8f54554c"

# Only promote sees this provider. Other operations keep their ordinary fake
# embedder; no production source file in the archived build is changed.
INLINE_FAILURE_BOOT = """
import sys
import uvicorn
from server.embedding.fake import FakeNGramEmbedder
from server.memory.app import promote
from server.settings import settings

class InlineFailure(FakeNGramEmbedder):
    async def embed_many(self, texts):
        if any(text.endswith("(#" + key + ")") for text in texts
               for key in ("shared-repair/legacy/source", "shared-repair/full/source")):
            raise RuntimeError("controlled inline fake failure")
        return await super().embed_many(texts)

embedder = InlineFailure(dim=settings.embedding_dim)
promote.get_embedder = lambda: embedder
uvicorn.run("server.main:app", host="127.0.0.1", port=int(sys.argv[1]))
"""

SHARED_REPAIR_PASS = """
import asyncio
import json
import sys
from server.core.ch import get_client, set_query_tag
from server.embedding.fake import FakeNGramEmbedder
from server.memory.workers import embedding
from server.settings import settings

class Recording(FakeNGramEmbedder):
    def __init__(self):
        super().__init__(dim=settings.embedding_dim)
        self.model_name = "fake-mixed-shared-repair"
        self.texts = []
    async def embed_many(self, texts):
        self.texts.extend(texts)
        return await super().embed_many(texts)

async def main():
    set_query_tag("gate.mixed_shared_repair")
    ch = get_client()
    await ch.connect()
    try:
        provider = Recording()
        embedding.get_embedder = lambda: provider
        cfg = embedding.EmbeddingWorkerConfig(org_filter=sys.argv[1], namespace_filter=sys.argv[2])
        first = await embedding.run_pass(cfg)
        first_texts = list(provider.texts)
        before = await ch.query_all(
            "SELECT * FROM loom.memory_embeddings FINAL WHERE org = {org:String}"
            " AND namespace = {ns:String} AND scope = 'shared'"
            " ORDER BY embedding_model, memory_key",
            params={"org": sys.argv[1], "ns": sys.argv[2]},
        )
        second = await embedding.run_pass(cfg)
        after = await ch.query_all(
            "SELECT * FROM loom.memory_embeddings FINAL WHERE org = {org:String}"
            " AND namespace = {ns:String} AND scope = 'shared'"
            " ORDER BY embedding_model, memory_key",
            params={"org": sys.argv[1], "ns": sys.argv[2]},
        )
        print(json.dumps({
            "model": provider.model_name, "dim": provider.dim,
            "first": first.embedded, "first_failed": first.failed_count,
            "first_poisoned": first.poisoned_count, "reconciled": first.reconciled,
            "texts": first_texts, "all_texts": provider.texts,
            "vectors": [provider._embed_raw(t) for t in first_texts],
            "second": second.embedded_count, "second_failed": second.failed_count,
            "second_poisoned": second.poisoned_count, "unchanged": before == after,
        }))
    finally:
        await ch.disconnect()

asyncio.run(main())
"""


_PORTS: list[int] = []


def _free_port() -> int:
    if _PORTS:
        return _PORTS.pop(0)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _skip(why: str, *, required: bool) -> int:
    if required:
        print(f"mixed-version gate cannot run: {why}")
        return 1
    print(f"mixed-version gate skipped: {why}")
    return 0


@contextlib.contextmanager
def clickhouse(keep: bool) -> Iterator[int]:
    port = _free_port()
    name = os.environ.get("LOOM_CH_CONTAINER") or f"loom-mixed-{os.getpid()}"
    cfg = ROOT / "deploy" / "clickhouse-config"
    mounts = [
        (ROOT / "deploy" / "lemmagen3", "/var/lib/clickhouse/lemmagen3"),
        (cfg / "lemmatizers.xml", "/etc/clickhouse-server/config.d/lemmatizers.xml"),
        (cfg / "nlp_user_settings.xml", "/etc/clickhouse-server/users.d/nlp_user_settings.xml"),
        (cfg / "keeper.xml", "/etc/clickhouse-server/config.d/keeper.xml"),
    ]
    cmd = ["docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:8123"]
    cmd += ["-e", "CLICKHOUSE_DB=loom", "-e", "CLICKHOUSE_USER=loom"]
    cmd += [
        "-e",
        f"CLICKHOUSE_PASSWORD={CH_PASSWORD}",
        "-e",
        "CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1",
    ]
    cmd += ["--ulimit", "nofile=262144:262144"]
    for src, dst in mounts:
        cmd += ["-v", f"{src}:{dst}:ro"]
    subprocess.run([*cmd, CH_IMAGE], check=True, capture_output=True)
    try:
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            with contextlib.suppress(httpx.HTTPError):
                if httpx.get(f"http://127.0.0.1:{port}/ping", timeout=2).status_code == 200:
                    break
            time.sleep(1)
        else:
            raise RuntimeError("ClickHouse did not start")
        yield port
    finally:
        if not keep:
            subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True)


def sql(
    port: int,
    query: str,
    params: dict[str, str] | None = None,
    settings: dict[str, Any] | None = None,
) -> str:
    """`query`'s answer; `params` bind its `{name:Type}` placeholders. A
    setting that changes how the statement is logged goes with the request,
    since in a SETTINGS clause it does not cut the statement's own text."""
    bound = {f"param_{k}": v for k, v in (params or {}).items()}
    r = httpx.post(
        f"http://127.0.0.1:{port}/",
        params={"user": "loom", "password": CH_PASSWORD, **bound, **(settings or {})},
        content=query.encode(),
        timeout=60,
    )
    if r.status_code != 200:
        raise RuntimeError(f"ClickHouse: {r.text[:400]}")
    return r.text.strip()


def worktree_copy(into: Path) -> Path:
    """This checkout's files, tracked and untracked (not ignored), uncommitted edits included."""
    names = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "-co", "--exclude-standard", "-z"],
        check=True,
        capture_output=True,
    ).stdout.split(b"\0")
    for name in filter(None, names):
        src = ROOT / name.decode()
        if src.is_file():
            dst = into / name.decode()
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
    return into


def add_noop_migration(tree: Path) -> str:
    """One migration more than `tree` carries, so it boots with a higher
    schema_version, as N+1 would."""
    migrations = tree / "schemas" / "migrations"
    last = max(int(f.name[:3]) for f in migrations.glob("[0-9][0-9][0-9]_*.sql"))
    name = f"{last + 1:03d}_mixed_version_gate.sql"
    (migrations / name).write_text(
        "-- The mixed-version gate's N+1: no schema change.\nSELECT 1;\n"
    )
    return name


def build_frontend(tree: Path, *, node_modules: Path | None = None) -> bool:
    """`frontend/dist` for a tree that has none; False without npm."""
    front = tree / "frontend"
    if (front / "dist" / "index.html").exists():
        return True
    if not shutil.which("npm") or not (front / "package.json").exists():
        return False
    if not (front / "node_modules").exists():
        if node_modules is not None and node_modules.exists():
            (front / "node_modules").symlink_to(node_modules)
        else:
            subprocess.run(["npm", "ci", "--no-audit", "--no-fund"], cwd=front, check=True)
    subprocess.run(["npm", "run", "build"], cwd=front, check=True, capture_output=True)
    return True


def base_tree(rev: str, into: Path) -> Path:
    into.mkdir(parents=True)
    archive = subprocess.run(
        ["git", "-C", str(ROOT), "archive", rev], check=True, capture_output=True
    ).stdout
    subprocess.run(["tar", "-x", "-C", str(into)], input=archive, check=True)
    return into


class Server:
    """One Loom process of one build; `restart` keeps its port."""

    def __init__(self, name: str, tree: Path, ch_port: int, logs: Path) -> None:
        self.name, self.tree, self.ch_port = name, tree, ch_port
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.log = logs / f"{name}.log"
        self.proc: subprocess.Popen[bytes] | None = None
        self.workers = "off"

    def env(self) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("LOOM_")}
        env.update(
            PYTHONPATH=str(self.tree),
            LOOM_CH_HOST="127.0.0.1",
            LOOM_CH_PORT=str(self.ch_port),
            LOOM_CH_USER="loom",
            LOOM_CH_PASSWORD=CH_PASSWORD,
            LOOM_CH_SECURE="false",
            LOOM_AUTH_REQUIRED="true",
            LOOM_OAUTH_ENABLED="true",  # a sign-in on every build, so they answer each other's
            LOOM_JWT_SECRET=JWT_SECRET,
            LOOM_EMBEDDING_MODEL="fake-ngram-1024",
            LOOM_EMBEDDING_PROVIDER="fake",
            LOOM_LLM_PROVIDER="fake",
            LOOM_BACKGROUND_WORKERS=self.workers,
            # The analysis probe's refused reads, which the gate searches the logs for.
            LOOM_CH_ANALYSIS_PROBE_INTERVAL_S="5",
            LOOM_LATENCY_BUDGET_MULTIPLIER="10",
            # Low enough that the fake embedder judges the two region facts close.
            LOOM_CONFLICT_THRESHOLD="0.5",
            LOOM_OTEL_ENABLED="false",
            LOOM_INSTANCE_LABEL=f"ci:mixed-version-{self.name}",
        )
        if self.workers != "off":
            env["LOOM_DEPLOYMENT"] = "1"  # one shared lease, not one per instance label
        return env

    def start(self) -> None:
        with self.log.open("ab") as out:
            self.proc = subprocess.Popen(
                [sys.executable, "-c", INLINE_FAILURE_BOOT, str(self.port)],
                cwd=self.tree,
                env=self.env(),
                stdout=out,
                stderr=subprocess.STDOUT,
                start_new_session=True,  # its workers child stops with it
            )
        deadline = time.monotonic() + 600  # an empty database replays the journal
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"{self.name} exited at boot:\n{self.tail()}")
            with contextlib.suppress(httpx.HTTPError):
                if httpx.get(f"{self.url}/v1/health", timeout=2).status_code == 200:
                    return
            time.sleep(1)
        raise RuntimeError(f"{self.name} never became healthy:\n{self.tail()}")

    def ready(self) -> tuple[bool, list[str]]:
        """Whether `/v1/health/ready` answers 200 within SETTLE_S, and the
        checks that failed last."""
        deadline = time.monotonic() + SETTLE_S
        failing: list[str] = []
        while True:
            with contextlib.suppress(httpx.HTTPError, ValueError):
                r = httpx.get(f"{self.url}/v1/health/ready", timeout=10)
                if r.status_code == 200:
                    return True, []
                failing = list(r.json().get("failing") or [r.status_code])
            if time.monotonic() > deadline:
                return False, failing
            time.sleep(2)

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.proc.wait(30)
        if self.proc:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.proc.pid, signal.SIGKILL)
            self.proc.wait()
        self.proc = None

    def restart(self) -> None:
        self.stop()
        self.start()

    def tail(self, n: int = 6000) -> str:
        return self.log.read_text(errors="replace")[-n:] if self.log.exists() else ""

    def call(self, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
        r = httpx.post(
            f"{self.url}/v1/{op}",
            json=body,
            headers={"Authorization": f"Bearer {token}"},
            timeout=60,
        )
        if r.status_code != 200:
            raise AssertionError(f"{self.name} {op}: {r.status_code} {r.text[:400]}")
        return dict(r.json())

    def page_assets(self) -> list[str]:
        """The `/assets/...` files this replica's dashboard page names."""
        page = httpx.get(f"{self.url}/", timeout=30).text
        return sorted(set(re.findall(r'(?:src|href)="(/assets/[^"]+)"', page)))

    def leader(self) -> tuple[bool, str]:
        r = httpx.get(f"{self.url}/v1/health", params={"include": "workers"}, timeout=10)
        lease = dict(r.json().get("workers_leader") or {})
        reason = str(lease.get("reason") or "")
        return bool(lease.get("held")) and reason.startswith("holds "), reason


def mint(org: str, ns: str, *, human: bool = False) -> str:
    os.environ.setdefault("LOOM_JWT_SECRET", JWT_SECRET)
    import jwt

    from server.auth.jwt import mint_token

    raw = mint_token(
        subject="mixed-reviewer" if human else "sa:mixed-version",
        org=org,
        namespaces=[ns],
        roles=["admin"],
        ttl_seconds=3600,
        secret=JWT_SECRET,
        is_service_account=not human,
    )
    # Signed as kid `default` (the root secret), which every build verifies.
    claims = jwt.decode(raw, JWT_SECRET, algorithms=["HS256"], options={"verify_aud": False})
    return jwt.encode(claims, JWT_SECRET, algorithm="HS256", headers={"kid": "default"})


class Scenario:
    """The checks, each run in both directions between the two builds."""

    def __init__(
        self,
        old: Server,
        new: Server,
        nxt: Server,
        ch_port: int,
        *,
        require_lossy_copy: bool = False,
        repair_previous_promotions: bool = True,
    ) -> None:
        self.builds = {"N-1": old, "N": new}
        self.new = new
        self.next = nxt
        self.ch_port = ch_port
        self.org = f"mixed-{uuid.uuid4().hex[:8]}"
        self.ident = {"org": self.org, "namespace": "mixed", "agent": "gate"}
        self.token = mint(self.org, "mixed")
        self.failures: list[str] = []
        self.require_lossy_copy = require_lossy_copy
        self.repair_previous_promotions = repair_previous_promotions

    def check(self, cond: bool, what: str) -> None:
        print(("  ok    " if cond else "  FAIL  ") + what)
        if not cond:
            self.failures.append(what)

    def call(self, build: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.builds[build].call(self.token, op, body)

    def get(self, build: str, key: str) -> dict[str, Any]:
        out = self.call(build, "memory.get", {**self.ident, "memory_key": key})
        return dict(out.get("memory") or out)

    def run_all(self) -> list[str]:
        self.all_ready()
        ids = self.memories_read_across()
        self.idempotency_receipt_across()
        self.absence_precondition_across()
        self.content_precondition_across()
        self.full_attestation_reads()
        self.definition_read_token()
        self.proposal_review_across()
        self.shared_embedding_repair()
        for a, b in (("N", "N-1"), ("N-1", "N")):
            self.run_completes_across(a, b)
            self.verdict_survives(a, b)
        self.unknown_column_survives(ids)
        self.newer_ledger_warns()
        self.analysis_across()
        self.sign_in_across()
        self.dashboard_loads_across()
        self.one_leader()
        return self.failures

    def all_ready(self) -> None:
        for label, srv in {**self.builds, "N+1": self.next}.items():
            ok, failing = srv.ready()
            self.check(
                ok,
                f"{label} answers ready after the cross-boot"
                + (f" ({failing})" if failing else ""),
            )

    def memories_read_across(self) -> dict[str, str]:
        ids = {}
        for label in self.builds:
            body = {**self.ident, "memory_key": f"facts/{label}", "value": f"by {label}"}
            ids[label] = str(self.call(label, "memory.set", body)["memory_id"])
        for label, other in (("N", "N-1"), ("N-1", "N")):
            got = self.get(label, f"facts/{other}")
            self.check(got.get("value") == f"by {other}", f"{label} reads what {other} wrote")
        return ids

    def idempotency_receipt_across(self) -> None:
        """Each build replays the other's first receipt without another write."""
        for writer, reader in (("N", "N-1"), ("N-1", "N")):
            self._idempotency_receipt(writer, reader)

    def _idempotency_receipt(self, writer: str, reader: str) -> None:
        key = "receipt/" + uuid.uuid4().hex
        self.call(writer, "memory.pin", {**self.ident, "memory_key": key, "value": "receipt"})
        body = {
            **self.ident,
            "memory_key": key,
            # Not a near miss of any field: served and reported, not refused.
            "zzzz": 1,
        }
        headers = {"Authorization": f"Bearer {self.token}", "Idempotency-Key": key}
        # Unpin's input is unchanged across the pinned builds; set's added defaults
        # change its idempotency hash before a replay can be exercised.
        stored = httpx.post(
            f"{self.builds[writer].url}/v1/memory.unpin", json=body, headers=headers, timeout=60
        )
        self.check(stored.status_code == 200, f"{writer} stores the first receipt")
        if stored.status_code != 200:
            return
        replayed = httpx.post(
            f"{self.builds[reader].url}/v1/memory.unpin", json=body, headers=headers, timeout=60
        )
        self.check(replayed.status_code == 200, f"{reader} replays the stored receipt")
        self.check(
            replayed.headers.get("X-Idempotent-Replay") == "true",
            f"{reader} confirms an idempotency replay",
        )
        answer = replayed.json() if replayed.status_code == 200 else {}
        self.check(
            answer == stored.json(),
            f"{reader} returns the identical first receipt including ignored arguments",
        )
        self.check(
            int(answer.get("version") or 0) == int(stored.json().get("version") or 0),
            "the replay runs no handler (the stored version answers)",
        )

    def absence_precondition_across(self) -> None:
        for label in ("N", "N-1"):
            body = {
                **self.ident,
                "memory_key": f"conditional/{label}",
                "memory_type": "episodic",
                "value": {"first": True},
                "if_match_sha256": "absent",
                "clear_expiry": True,
            }
            srv = self.builds[label]
            reply = httpx.post(
                f"{srv.url}/v1/memory.set",
                json=body,
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=60,
            )
            self.check(
                reply.status_code == 200 if label == "N" else reply.status_code in (200, 409),
                f"{label} accepts absence or refuses it without an unconditional write",
            )
            if reply.status_code == 409:
                self.check(
                    reply.json().get("detail", {}).get("code") == "PRECONDITION_FAILED",
                    f"{label} refuses unsupported absence as a precondition failure",
                )
                self.check(
                    not self.get("N", body["memory_key"])["found"],
                    f"{label} leaves the absent key untouched on refusal",
                )
                self.call("N", "memory.set", body)
            changed = httpx.post(
                f"{srv.url}/v1/memory.set",
                json={**body, "value": {"clobbered": True}},
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=60,
            )
            self.check(changed.status_code == 409, f"{label} refuses absence when a row exists")
            other = "N-1" if label == "N" else "N"
            row = self.get(other, body["memory_key"])
            self.check(
                row.get("value") == {"first": True},
                f"{other} reads the conditional creation unchanged",
            )
            self.call(
                other,
                "memory.set",
                {
                    **body,
                    "value": {"revised": True},
                    "if_match_sha256": row["content_sha256"],
                },
            )
            self.check(
                self.get(label, body["memory_key"]).get("value") == {"revised": True},
                f"{label} reads the other build's hash-conditional revision",
            )

    def content_precondition_across(self) -> None:
        value = {"keep": 1, "clear": None, "nested": {}}
        for reader, writer in (("N", "N-1"), ("N-1", "N")):
            read_ops = ["memory.get", "memory.get_by_id"]
            if reader == "N":
                read_ops.append("memory.bulk_get")
            for read_op in read_ops:
                for write_op in ("memory.set", "memory.update", "memory.update_by_id"):
                    key = f"content-precondition/{reader}/{read_op}/{write_op}"
                    body = {
                        **self.ident,
                        "memory_key": key,
                        "memory_type": "episodic",
                        "value": value,
                        "clear_expiry": True,
                    }
                    mid = self.call("N", "memory.set", body)["memory_id"]
                    read_body = (
                        {"org": self.org, "memory_id": mid}
                        if read_op.endswith("by_id")
                        else {**self.ident, "memory_key": key}
                    )
                    if read_op == "memory.bulk_get":
                        read_body = {**self.ident, "memory_keys": [key]}
                    got = self.call(reader, read_op, read_body)
                    if read_op == "memory.bulk_get":
                        got = got["results"][key]
                    self.check(
                        self.get("N", key).get("value") == value,
                        f"N preserves the full value before {reader} -> {writer} {write_op}",
                    )
                    revised = {**value, "keep": 2}
                    write_body = (
                        {"org": self.org, "memory_id": mid, "value": revised}
                        if write_op.endswith("by_id")
                        else {**self.ident, "memory_key": key, "value": revised}
                    )
                    if write_op == "memory.set":
                        write_body.update(memory_type="episodic", clear_expiry=True)
                    write_body["if_match_sha256"] = got["content_sha256"]
                    srv = self.builds[writer]
                    reply = httpx.post(
                        f"{srv.url}/v1/{write_op}",
                        json=write_body,
                        headers={"Authorization": f"Bearer {self.token}"},
                        timeout=60,
                    )
                    label = f"{reader} {read_op} -> {writer} {write_op}"
                    self.check(reply.status_code == 200, f"{label} accepts the unchanged row")
                    if reply.status_code != 200:
                        continue
                    self.check(
                        self.get("N", key).get("value") == revised, f"{label} writes full JSON"
                    )
                    stale = httpx.post(
                        f"{srv.url}/v1/{write_op}",
                        json=write_body,
                        headers={"Authorization": f"Bearer {self.token}"},
                        timeout=60,
                    )
                    self.check(stale.status_code == 409, f"{label} refuses the stale token")

    def definition_read_token(self) -> None:
        for reader in ("N", "N-1"):
            key = f"definition/rollout/{reader}"
            value = {
                "term": f"rollout-{reader}",
                "body": "A rollout.",
                "aliases": None,
                "nested": {},
            }
            body = {
                **self.ident,
                "agent": "-",
                "memory_key": key,
                "memory_type": "definition",
                "value": value,
                "clear_expiry": True,
            }
            self.call("N", "memory.set", body)
            identity = {**self.ident, "agent": "-", "memory_key": key}
            got = self.call(reader, "memory.get", identity)
            # Approval names the complete value reviewed in history, including members
            # the native JSON projection omits.
            history = self.call(reader, "memory.history", {**identity, "limit": 1})["rows"][0]
            self.check(history["value"] == value, f"{reader} reviews the complete definition")
            if got["content_sha256"] != history["content_sha256"]:
                refused = httpx.post(
                    f"{self.new.url}/v1/memory.promote",
                    json={**identity, "approved_sha256": got["content_sha256"]},
                    headers={"Authorization": f"Bearer {self.token}"},
                    timeout=60,
                )
                self.check(
                    refused.status_code == 409,
                    f"N refuses {reader}'s projected definition approval",
                )
            self.call(
                "N",
                "memory.promote",
                {
                    **self.ident,
                    "agent": "-",
                    "memory_key": key,
                    "approved_sha256": history["content_sha256"],
                },
            )
            copied = sql(
                self.ch_port,
                "SELECT value FROM loom.shared FINAL "
                "WHERE org = {org:String} AND namespace = {ns:String} "
                "AND memory_key = {key:String} "
                "LIMIT 1 FORMAT TabSeparatedRaw",
                {"org": self.org, "ns": self.ident["namespace"], "key": key},
            )
            self.check(
                json.loads(copied) == value, f"N promotes the full definition reviewed on {reader}"
            )

    def full_attestation_reads(self) -> None:
        from server.core.hashing import served_content_sha256

        value = {"keep": 1, "omitted": None, "nested": {}}
        identity = {**self.ident, "memory_key": "attestation/full"}
        wrote = self.call(
            "N", "memory.set", {**identity, "value": value, "memory_type": "semantic"}
        )
        old = self.call("N-1", "memory.get", identity)
        attested = self.call(
            "N-1",
            "memory.verify",
            {**identity, "if_match_sha256": old["content_sha256"]},
        )
        # The native-projection build can also rewrite the raw column through its
        # value alias. Keep the full bytes to exercise the attestation-only state.
        sql(
            self.ch_port,
            "ALTER TABLE loom.memory UPDATE value = {value:String} "
            "WHERE org = {org:String} AND namespace = {ns:String} AND memory_id = {mid:UUID}",
            {
                "value": json.dumps(value),
                "org": self.org,
                "ns": self.ident["namespace"],
                "mid": wrote["memory_id"],
            },
            {"mutations_sync": 2},
        )
        full = served_content_sha256(value)
        expected = "process" if attested["content_sha256"] == full else "stale"
        point = self.call("N", "memory.get", identity)
        by_id = self.call(
            "N", "memory.get_by_id", {"org": self.org, "memory_id": wrote["memory_id"]}
        )
        bulk = self.call(
            "N", "memory.bulk_get", {**self.ident, "memory_keys": [identity["memory_key"]]}
        )["results"][identity["memory_key"]]
        for name, output in (("point", point), ("by-ID", by_id), ("bulk", bulk)):
            self.check(
                output["value"] == value
                and output["canonical_content_sha256"] == full
                and output["verification"] == expected,
                f"N's {name} read binds the preceding attestation to the complete value",
            )
        verified = self.call("N", "memory.verify", {**identity, "if_match_sha256": full})
        again = self.call("N", "memory.verify", {**identity, "if_match_sha256": full})
        self.check(
            verified["verification"] == "process"
            and not again["changed"]
            and self.call("N", "memory.get", identity)["verification"] == "process",
            "a full attestation remains confirmed after same-actor verification",
        )

    def proposal_review_across(self) -> None:
        for reader in self.builds:
            for kind, value in (
                ("text", "A complete proposal."),
                ("json", {"keep": 1, "clear": None, "nested": {}}),
            ):
                self.proposal_review_case(reader, kind, value)

    def proposal_review_case(self, reader: str, kind: str, value: Any) -> None:
        from server.core.hashing import sha256_value

        ns = f"proposal-{reader}-{kind}"
        author, reviewer = mint(self.org, ns), mint(self.org, ns, human=True)
        ident = {**self.ident, "namespace": ns, "user_id": "author", "session_id": "trial"}
        key = "proposal/fact"
        body = {**ident, "memory_key": key}
        wrote = self.new.call(
            author,
            "memory.set",
            {
                **body,
                "value": value,
                "memory_type": "semantic",
                "proposed": True,
                "classify": False,
            },
        )
        other = {**body, "user_id": "other", "session_id": "other"}
        self.new.call(
            author, "memory.set", {**other, "value": "A retired fact.", "classify": False}
        )
        self.new.call(author, "memory.delete", other)
        srv = self.builds[reader]
        head = srv.call(
            reviewer,
            "memory.get_by_id",
            {"org": self.org, "memory_id": wrote["memory_id"], "omit_high_value": True},
        )
        history = srv.call(
            reviewer,
            "memory.history",
            {
                **body,
                **{axis: head[axis] for axis in ("agent", "user_id", "session_id")},
                "memory_id": wrote["memory_id"],
                "limit": 1,
            },
        )["rows"]
        row = history[0] if history else {}
        self.check(
            row.get("memory_id") == wrote["memory_id"]
            and row.get("status") == "proposed"
            and row.get("value") == value
            and row.get("content_sha256") == sha256_value(value),
            f"{reader} reviews the full {kind} proposal beside another identity's tombstone",
        )
        if not row:
            return
        decision = {
            "org": self.org,
            "namespace": ns,
            "memory_keys": [key],
            "decision": "accept",
            "approved_sha256": {key: row["content_sha256"]},
        }
        if kind == "json":
            if self.require_lossy_copy:
                legacy = self.builds["N-1"].call(reviewer, "memory.proposal_decide", decision)
                self.check(
                    legacy["decided"] == 0,
                    f"the pinned build refuses {reader}'s full JSON approval without writing",
                )
            replacement = {"keep": 1, "second": None, "nested": {}}
            self.new.call(
                author,
                "memory.set",
                {
                    **body,
                    "value": replacement,
                    "memory_type": "semantic",
                    "proposed": True,
                    "classify": False,
                },
            )
            changed = self.new.call(
                reviewer,
                "memory.history",
                {**body, "memory_id": wrote["memory_id"], "limit": 1},
            )["rows"][0]
            self.check(
                changed["value"] == replacement and changed["status"] == "proposed",
                "the omitted-member replacement remains a complete pending proposal",
            )
            refused = self.new.call(reviewer, "memory.proposal_decide", decision)
            self.check(
                refused["decided"] == 0,
                f"N refuses {reader}'s approval after an omitted field changes",
            )
            current = self.new.call(
                reviewer,
                "memory.history",
                {**body, "memory_id": wrote["memory_id"], "limit": 1},
            )["rows"][0]
            decision["approved_sha256"] = {key: current["content_sha256"]}
            value = replacement
        accepted = self.new.call(reviewer, "memory.proposal_decide", decision)
        saved = self.new.call(author, "memory.get", body)
        attestation = json.loads(
            sql(
                self.ch_port,
                "SELECT value, status, verified_sha256 FROM loom.memory FINAL "
                "WHERE org = {org:String} AND namespace = {ns:String} "
                "AND memory_id = {mid:UUID} FORMAT JSONEachRow",
                {"org": self.org, "ns": ns, "mid": wrote["memory_id"]},
            )
        )
        self.check(
            accepted["decided"] == 1
            and saved["value"] == value
            and attestation["status"] == "active"
            and attestation["verified_sha256"] == sha256_value(value),
            f"N accepts the complete {kind} proposal reviewed through {reader}",
        )

    def shared_embedding_repair(self) -> None:
        """A real failed promotion on each build, repaired by N alone."""
        from server.core.hashing import sha256_value
        from server.memory.domain.excerpt import build_excerpt

        self.check(
            all(srv.workers == "off" for srv in (*self.builds.values(), self.next)),
            "all background workers are off during the explicit N repair",
        )
        writers = [("N", "full")]
        if self.repair_previous_promotions:
            writers.insert(0, ("N-1", "legacy"))
        for writer, kind in writers:
            ns = f"shared-repair-{kind}"
            token = mint(self.org, ns)
            ident = {**self.ident, "namespace": ns}
            source_key = f"shared-repair/{kind}/source"
            target_key = f"shared-repair/{kind}/target"
            value: dict[str, Any] = {
                "keep": 1,
                "clear": None,
                "nested": {"ok": 2, "empty": {}, "clear": None},
            }
            self.new.call(
                token,
                "memory.set",
                {
                    **ident,
                    "memory_key": source_key,
                    "memory_type": "semantic",
                    "value": value,
                    "classify": False,
                    "clear_expiry": True,
                },
            )
            verified = self.new.call(token, "memory.verify", {**ident, "memory_key": source_key})
            self.check(
                verified["content_sha256"] == sha256_value(value),
                f"N attests the full source before {writer}'s promotion",
            )
            visible = self.builds[writer].call(
                token, "memory.get", {**ident, "memory_key": source_key}
            )
            copy = (visible.get("memory") or visible)["value"]
            self.check(
                copy == value or (writer == "N-1" and copy == {"keep": 1, "nested": {"ok": 2}}),
                f"{writer} reads the full source or its native projection",
            )
            self.builds[writer].call(
                token,
                "memory.promote",
                {
                    **ident,
                    "memory_key": source_key,
                    "target_key": target_key,
                },
            )
            params = {"org": self.org, "ns": ns, "key": target_key, "source": source_key}

            def shared(params: dict[str, str] = params) -> list[dict[str, Any]]:
                return [
                    json.loads(line)
                    for line in sql(
                        self.ch_port,
                        "SELECT value, promoted_from, promotion_event, version, tombstoned_at "
                        "FROM loom.shared FINAL WHERE org = {org:String} "
                        "AND namespace = {ns:String} "
                        "AND memory_key = {key:String} FORMAT JSONEachRow",
                        params,
                    ).splitlines()
                ]

            def vectors(params: dict[str, str] = params) -> list[dict[str, Any]]:
                return [
                    json.loads(line)
                    for line in sql(
                        self.ch_port,
                        "SELECT agent, user_id, session_id, scope, embedding_model, memory_key, "
                        "embedding_dim, embedding, content_excerpt, content_sha256, verified, "
                        "version, tombstoned_at FROM loom.memory_embeddings FINAL "
                        "WHERE org = {org:String} AND namespace = {ns:String} "
                        "AND scope = 'shared' AND memory_key = {key:String} "
                        "ORDER BY agent, user_id, session_id, scope, embedding_model, memory_key "
                        "FORMAT JSONEachRow",
                        params,
                    ).splitlines()
                ]

            saved, stubs = shared(), vectors()
            source = json.loads(
                sql(
                    self.ch_port,
                    "SELECT value, toJSONString(value_json) AS native FROM loom.memory FINAL "
                    "WHERE org = {org:String} AND namespace = {ns:String} "
                    "AND memory_key = {source:String} LIMIT 1 FORMAT JSONEachRow",
                    params,
                )
            )
            self.check(
                json.loads(source["value"]) == value
                and json.loads(source["native"])
                == {
                    "keep": 1,
                    "nested": {"ok": 2},
                },
                f"{writer} repair uses a full source with an actual lossy native projection",
            )
            self.check(
                len(saved) == 1 and json.loads(saved[0]["value"]) == copy,
                f"{writer} promotion saves its visible source JSON",
            )
            if writer == "N-1" and self.require_lossy_copy:
                self.check(
                    len(saved) == 1
                    and json.loads(saved[0]["value"]) == json.loads(source["native"])
                    and copy != value,
                    "the pinned build saves the lossy native projection",
                )
            self.check(
                len(stubs) == 1
                and stubs[0]["embedding_dim"] == 0
                and stubs[0]["tombstoned_at"] is None,
                f"{writer} inline fake failure creates a real live promotion stub",
            )
            if len(saved) != 1 or len(stubs) != 1:
                continue
            stub = stubs[0]
            excerpt = build_excerpt(saved[0]["value"], memory_key=source_key)
            self.check(
                stub["content_excerpt"] == excerpt and stub["content_sha256"] == sha256_value(copy),
                f"{writer} stub hash and excerpt describe its saved copy with the source key",
            )
            passed = subprocess.run(
                [sys.executable, "-c", SHARED_REPAIR_PASS, self.org, ns],
                cwd=self.new.tree,
                env=self.new.env(),
                check=True,
                capture_output=True,
                text=True,
                timeout=180,
            )
            report = json.loads(passed.stdout.strip().splitlines()[-1])
            self.check(
                report["first"] == [{"namespace": ns, "memory_key": target_key}]
                and not report["first_failed"]
                and not report["first_poisoned"]
                and not report["reconciled"]
                and report["texts"] == [excerpt],
                f"N's explicit worker sends and publishes only {writer}'s saved excerpt",
            )
            rows = vectors()
            live = [r for r in rows if r["tombstoned_at"] is None]
            retired = [r for r in rows if r["embedding_model"] == stub["embedding_model"]]
            self.check(
                len(rows) == 1 and len(live) == 1 and not retired,
                f"N retires {writer}'s model stub across all embedding sort keys",
            )
            if len(live) == 1 and report["vectors"]:
                vector = live[0]
                self.check(
                    vector["embedding_model"] == report["model"]
                    and vector["embedding_dim"] == report["dim"]
                    and vector["content_sha256"] == stub["content_sha256"]
                    and vector["content_excerpt"] == excerpt
                    and int(vector["version"]) == int(stub["version"]) + 1
                    and vector["verified"] == int(copy == value),
                    f"N's vector metadata preserves {writer}'s content and exact attestation scope",
                )
                expected = report["vectors"][0]
                self.check(
                    len(vector["embedding"]) == len(expected)
                    and all(
                        abs(a - b) < 0.002
                        for a, b in zip(vector["embedding"], expected, strict=True)
                    ),
                    f"N's stored vector is the fake provider's output for {writer}'s excerpt",
                )
            self.check(
                shared() == saved, f"N repair leaves {writer}'s canonical saved copy unchanged"
            )
            self.check(
                report["all_texts"] == [excerpt]
                and report["second"] == 0
                and not report["second_failed"]
                and not report["second_poisoned"]
                and report["unchanged"],
                f"N's second pass makes no provider call or vector change for {writer}'s copy",
            )

    def analysis_across(self) -> None:
        if not (self.builds["N-1"].tree / "server/insights/domain/analysis.py").exists():
            print("  skip  insights.query: N-1 has no analysis plane")
            return
        # N first: it answers only once its own entities are written and probed.
        for label in ("N", "N-1"):
            self.check(self.answers_insights(label), f"{label} answers insights.query")
        self.ordinary_events_across()
        names = boundary.SettingNames("SQL_")  # the gate runs the default config
        version = sql(
            self.ch_port,
            "SELECT trim(BOTH '\\'' FROM value) FROM system.settings_profile_elements "
            "WHERE profile_name = {user:String} AND setting_name = {name:String}",
            {"user": boundary.ANALYST_USER, "name": names.version},
        )
        self.check(
            version == str(boundary.ENTITY_VERSION),
            f"the analyst entities are at N's version ({version})",
        )
        policy = sql(
            self.ch_port,
            "SELECT select_filter FROM system.row_policies WHERE short_name = {name:String} "
            "AND database = 'loom' AND table = 'memory'",
            {"name": boundary.POLICY_NAME},
        )
        try:
            secrets = boundary.policy_spellings(policy)
        except ValueError as e:
            self.check(False, f"the memory policy names the scope key ({e})")
            return
        # An older build's probe errors can hold the pads in clear in the
        # server log: its search starts now.
        since = sql(self.ch_port, "SELECT now()")
        self.logs_hold_no_key(since, {"k": "[" + ", ".join(map(sql_string, secrets)) + "]"})

    def ordinary_events_across(self) -> None:
        """Actual requests from each build retain every ordinary catalog value."""
        table = next(t for t in boundary.TABLES if t.name == boundary.ORDINARY_EVENTS_VIEW)
        columns = ", ".join(f"toString({c.name})" for c in table.columns)
        for writer in self.builds:
            agent = "event_" + uuid.uuid4().hex
            key = "events/" + writer
            self.call(
                writer,
                "memory.set",
                {
                    **self.ident,
                    "agent": agent,
                    "memory_key": key,
                    "value": {"writer": writer},
                },
            )
            where = (
                f"org = {sql_string(self.org)} AND namespace = 'mixed' "
                f"AND agent = {sql_string(agent)} AND operation = 'memory.set' "
                f"AND memory_key = {sql_string(key)}"
            )
            physical = f"SELECT {columns} FROM loom.agent_events WHERE {where}"
            statement = f"SELECT {columns} FROM loom.{table.name} WHERE {where}"
            deadline = time.monotonic() + SETTLE_S
            while True:
                raw = sql(self.ch_port, physical + " FORMAT JSONCompactEachRow")
                if raw or time.monotonic() > deadline:
                    break
                time.sleep(0.1)
            expected = [json.loads(line) for line in raw.splitlines()]
            self.check(len(expected) == 1, f"{writer} emits one real ordinary event")
            totals = (
                "toString(count()), toString(sum(input_tokens)), toString(sum(upstream_cost_usd))"
            )
            wanted = json.loads(
                sql(
                    self.ch_port,
                    f"SELECT {totals} FROM loom.agent_events WHERE {where} "
                    "FORMAT JSONCompactEachRow",
                )
            )
            aggregate = f"SELECT {totals} FROM loom.{table.name} WHERE {where}"
            for reader in self.builds:
                result = self.call(
                    reader,
                    "insights.query",
                    {
                        "org": self.org,
                        "namespace": "mixed",
                        "sql": statement,
                    },
                )
                self.check(
                    result["rows"] == expected,
                    f"{reader} reads all ordinary fields written by {writer}",
                )
                result = self.call(
                    reader,
                    "insights.query",
                    {
                        "org": self.org,
                        "namespace": "mixed",
                        "sql": aggregate,
                    },
                )
                self.check(
                    result["rows"] == [wanted],
                    f"{reader} aggregates {writer}'s ordinary event exactly",
                )
        self.event_access_across()

    def event_access_across(self) -> None:
        marker = "event_private_" + uuid.uuid4().hex
        sql(
            self.ch_port,
            "INSERT INTO loom.agent_events_private "
            "(org, namespace, agent, request_id, mirror_marked, model, input_tokens) VALUES ("
            f"{sql_string(self.org)}, 'mixed', 'gate', {sql_string(marker)}, 1, 'private', 987)",
        )
        for label in self.builds:
            for table in boundary.EVENT_STORAGE_TABLES:
                response = httpx.post(
                    f"{self.builds[label].url}/v1/insights.query",
                    json={
                        "org": self.org,
                        "namespace": "mixed",
                        "sql": f"SELECT count() FROM loom.{table}",
                    },
                    headers={"Authorization": f"Bearer {self.token}"},
                    timeout=60,
                )
                self.check(response.status_code == 422, f"{label} cannot read physical {table}")
            ledger = self.call(
                label,
                "insights.query",
                {
                    "org": self.org,
                    "namespace": "mixed",
                    "sql": (
                        f"SELECT model, input_tokens FROM loom.{boundary.EVENTS_VIEW} "
                        f"WHERE request_id = {sql_string(marker)}"
                    ),
                },
            )
            self.check(ledger["rows"] == [["", 0]], f"{label} reads the masked event")

    def answers_insights(self, label: str) -> bool:
        """Whether `label` answers insights.query within SETTLE_S: a process
        answers once its own probe has passed."""
        body = {"org": self.org, "namespace": "mixed", "sql": "SELECT count() FROM loom.memory"}
        deadline = time.monotonic() + SETTLE_S
        while True:
            r = httpx.post(
                f"{self.builds[label].url}/v1/insights.query",
                json=body,
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=60,
            )
            if r.status_code == 200 or time.monotonic() > deadline:
                return r.status_code == 200
            time.sleep(2)

    def logs_hold_no_key(self, since: str, needles: dict[str, str]) -> None:
        """No statement text or error in query_log, and no server log error
        since `since`, holds a spelling of the key; each search first shows a
        refused read of the probe reached that log."""
        sql(self.ch_port, "SYSTEM FLUSH LOGS query_log")
        refused = sql(
            self.ch_port,
            "SELECT count() FROM system.query_log WHERE user = {user:String} "
            "AND exception LIKE '%UNKNOWN_SETTING%'",
            {"user": boundary.ANALYST_USER},
        )
        self.check(refused != "0", f"the probe's refused reads are logged ({refused})")
        logged = sql(
            self.ch_port,
            "SELECT count() FROM system.query_log WHERE "
            "multiSearchAnyCaseInsensitive(query, {k:Array(String)}) "
            "OR multiSearchAnyCaseInsensitive(formatted_query, {k:Array(String)}) "
            "OR multiSearchAnyCaseInsensitive(log_comment, {k:Array(String)}) "
            "OR multiSearchAnyCaseInsensitive(exception, {k:Array(String)})",
            needles,
            boundary.LOG_TEXT_CUT,
        )
        self.check(logged == "0", "no logged statement or error holds the scope key")
        # The server log records each refused read's error, whatever log_queries says.
        deadline = time.monotonic() + SETTLE_S
        while True:
            sql(self.ch_port, "SYSTEM FLUSH LOGS text_log")
            quoted = sql(
                self.ch_port,
                "SELECT count() FROM system.text_log WHERE event_time >= {since:DateTime} "
                "AND level = 'Error' AND position(message, 'SQL_loom_') > 0 "
                "AND message LIKE '%UNKNOWN_SETTING%'",
                {"since": since},
            )
            if quoted != "0" or time.monotonic() > deadline:
                break
            time.sleep(2)
        self.check(quoted != "0", f"a probe's refused read reached the server log ({quoted})")
        errors = sql(
            self.ch_port,
            "SELECT count() FROM system.text_log WHERE event_time >= {since:DateTime} "
            "AND level = 'Error' AND multiSearchAnyCaseInsensitive(message, {k:Array(String)})",
            {"since": since, **needles},
            boundary.LOG_TEXT_CUT,
        )
        self.check(errors == "0", "no server log error holds the scope key")

    def run_completes_across(self, a: str, b: str) -> None:
        run_id = self.call(a, "run.begin", {**self.ident, "goal": f"begun on {a}"})["run_id"]
        done = {**self.ident, "run_id": run_id, "status": "completed"}
        self.call(b, "run.complete", done)
        run = self.call(a, "run.get", {**self.ident, "run_id": run_id})
        run = dict(run.get("run") or run)
        self.check(
            run.get("status") == "completed" and run.get("goal") == f"begun on {a}",
            f"a run begun on {a} and completed on {b} keeps its goal",
        )

    def verdict_survives(self, a: str, b: str) -> None:
        # Each direction has its own subject, so its pair is not judged against the other's.
        subject = "Logs" if a == "N" else "Backups"
        key = f"retention/{a}"
        for days in (30, 90):
            body = {**self.ident, "memory_key": f"{key}/{days}"}
            out = self.call(a, "memory.set", {**body, "value": f"{subject} are kept {days} days."})
        verdict = self.get(a, f"{key}/90")
        self.check(verdict.get("status") == "conflicted", f"{a} judges the second fact conflicted")
        tags = {"org": self.org, "memory_id": out["memory_id"], "tags": ["touched"]}
        self.call(b, "memory.update_by_id", tags)
        after = self.get(a, f"{key}/90")
        self.check(
            after.get("status") == "conflicted"
            and after.get("conflict_with") == verdict.get("conflict_with"),
            f"{a}'s conflict verdict survives {b}'s version write",
        )

    def unknown_column_survives(self, ids: dict[str, str]) -> None:
        """A column only a newer schema has (added here as N+1's migration
        would) survives a version write by a build that does not know it."""
        sql(self.ch_port, "ALTER TABLE loom.memory ADD COLUMN gate_probe String DEFAULT ''")
        sql(
            self.ch_port,
            "INSERT INTO loom._migrations (filename, checksum, applied_by) "
            "VALUES ('998_gate_probe.sql', 'gate', 'mixed-version-gate')",
        )
        # What N+1's boot does before it writes the column: wait for every carrying
        # process to acknowledge it. The version writes below then come at once.
        self.await_carry_acks()
        for label in self.builds:
            where = f"org = '{self.org}' AND memory_key = 'facts/{label}'"
            sql(
                self.ch_port,
                "INSERT INTO loom.memory SELECT * REPLACE "
                "('kept' AS gate_probe, version + 1 AS version) "
                f"FROM loom.memory FINAL WHERE {where}",
            )
            tags = {"org": self.org, "memory_id": ids[label], "tags": ["v2"]}
            self.call(label, "memory.update_by_id", tags)
            probe = sql(self.ch_port, f"SELECT gate_probe FROM loom.memory FINAL WHERE {where}")
            self.check(probe == "kept", f"{label}'s version write keeps a column it does not know")
        sql(self.ch_port, "ALTER TABLE loom.memory DROP COLUMN gate_probe")

    def await_carry_acks(self) -> None:
        """Every live `loom.carry_acks` row has loom.memory's current columns
        (the fingerprint of server/core/rmt_carry.py)."""
        names = sql(
            self.ch_port,
            "SELECT name FROM system.columns WHERE database = 'loom' AND table = 'memory' "
            "AND default_kind NOT IN ('MATERIALIZED', 'ALIAS', 'EPHEMERAL')",
        ).split("\n")
        want = hashlib.sha256("\n".join(sorted(names)).encode()).hexdigest()[:16]
        deadline = time.monotonic() + CARRY_ACK_WAIT_S
        while True:
            acks = sql(
                self.ch_port,
                "SELECT JSONExtractString(fingerprints, 'loom.memory') FROM loom.carry_acks FINAL "
                "WHERE at > now64(3) - toIntervalSecond(30) "
                "AND JSONHas(fingerprints, 'loom.memory') FORMAT TSV",
            )
            behind = [a for a in acks.split("\n") if a and a != want]
            if not behind:
                return
            if time.monotonic() > deadline:
                raise RuntimeError(f"carrying processes never acknowledged the column: {behind}")
            time.sleep(0.5)

    def newer_ledger_warns(self) -> None:
        sql(
            self.ch_port,
            "INSERT INTO loom._migrations (filename, checksum, applied_by) "
            "VALUES ('999_gate_future.sql', 'gate', 'mixed-version-gate')",
        )
        self.new.restart()
        log = self.new.tail()
        self.check(
            "999_gate_future.sql" in log and "schema is newer than this build" in log,
            "N booting on a newer ledger logs the WARNING naming the file",
        )

    def sign_in_across(self) -> None:
        """A sign-in whose steps land on both builds fails cleanly, as a client
        can retry, and leaves the grant to the build that started it."""
        new, old = self.builds["N"], self.builds["N-1"]
        r = httpx.post(
            f"{new.url}/oauth/device_authorization", data={"client_id": "loom-cli"}, timeout=30
        )
        self.check(r.status_code == 200, f"N starts a device grant ({r.status_code})")
        if r.status_code != 200:
            return
        poll = {
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": r.json()["device_code"],
            "client_id": "loom-cli",
        }
        answer = httpx.post(f"{old.url}/oauth/token", data=poll, timeout=30)
        self.check(
            answer.status_code < 500, f"N-1 answers N's device poll cleanly ({answer.status_code})"
        )
        again = httpx.post(f"{new.url}/oauth/token", data=poll, timeout=30)
        pending = again.status_code == 400 and "authorization_pending" in again.text
        self.check(pending, "N's device grant outlives a poll N-1 answered")
        refresh = {
            "grant_type": "refresh_token",
            "refresh_token": "not-a-token",
            "client_id": "loom-cli",
        }
        for label, srv in self.builds.items():
            got = httpx.post(f"{srv.url}/oauth/token", data=refresh, timeout=30)
            refused = got.status_code == 400 and "invalid_grant" in got.text
            # A build that serves no sign-in has no token endpoint at all.
            self.check(
                refused or (label == "N-1" and got.status_code == 404),
                f"{label} refuses an unknown refresh as invalid_grant ({got.status_code})",
            )
            if label == "N-1" and "Loom-Sessions" in got.headers:
                print("  note  N-1 keeps sessions; a refresh it answers is not checked")
                return
        self.check("Loom-Sessions" not in answer.headers, "N-1's answers say they are N-1's")
        self.refresh_across(old.url, kept=True)
        self.refresh_across(new.url, kept=False)

    def refresh_across(self, url: str, *, kept: bool) -> None:
        """The SDK refreshing a session against `url`: N-1's refusal leaves it
        to ask again, N's ends it."""
        sys.path.insert(0, str(ROOT / "sdk" / "python"))
        from loom import credentials
        from loom.errors import AuthInvalid, BackendUnavailable, LoomError

        real = credentials.CREDENTIALS_FILE
        with tempfile.TemporaryDirectory() as tmp:
            credentials.CREDENTIALS_FILE = Path(tmp) / "credentials"
            spent = {"access_token": "x", "refresh_token": "not-a-token", "expires_in": 0}
            credentials._save("gate", url, spent, session="s", marked=True)
            failed: Exception | None = None
            try:
                credentials.access_token("gate", refused="x")
            except LoomError as e:
                failed = e
            finally:
                stored = credentials.stored_login(url, "gate") is not None
                credentials.CREDENTIALS_FILE = real
        want = BackendUnavailable if kept else AuthInvalid
        label = "N-1" if kept else "N"
        self.check(
            isinstance(failed, want) and stored == kept,
            f"the SDK {'keeps' if kept else 'ends'} a session {label} refuses ({failed!r})",
        )

    def dashboard_loads_across(self) -> None:
        """A page served by one build asks any replica for its assets."""
        pages = {"N-1": self.builds["N-1"], "N": self.new, "N+1": self.next}
        built = {label: (srv.tree / "frontend" / "dist").exists() for label, srv in pages.items()}
        if not built["N"]:
            print("  note  no npm: the dashboard bundles are not built, nor checked")
            return
        for a, b in (("N", "N+1"), ("N+1", "N"), ("N", "N-1"), ("N-1", "N")):
            page, other = pages[a], pages[b]
            if not built[a]:
                print(f"  note  {a}'s bundle is not built; its page is not checked")
                continue
            assets = page.page_assets()
            missing = [p for p in assets if not self.resolves(other, p)]
            self.check(
                bool(assets) and not missing,
                f"every asset of {a}'s page loads from {b} ({len(assets)} files)"
                + (f"; missing {missing}" if missing else ""),
            )

    @staticmethod
    def resolves(srv: Server, path: str) -> bool:
        """200 for `path` on `srv` within SETTLE_S: a replica publishes after boot."""
        deadline = time.monotonic() + SETTLE_S
        while True:
            with contextlib.suppress(httpx.HTTPError):
                if httpx.get(f"{srv.url}{path}", timeout=10).status_code == 200:
                    return True
            if time.monotonic() > deadline:
                return False
            time.sleep(2)

    def one_leader(self) -> None:
        """Every process on `auto`: one holds the workers lease, and it is N+1,
        the build with the higher schema_version."""
        servers = {"N-1": self.builds["N-1"], "N": self.new, "N+1": self.next}
        for srv in servers.values():
            srv.workers = "auto"
            srv.restart()
        # N takes the lease first and hands it over once N+1's beats name it. A
        # first beat goes out before its lease exists, so N+1 may hold it before
        # the older builds read a beat of N+1's naming it: wait for both.
        deadline = time.monotonic() + SETTLE_S
        steady = 0
        holders: list[str] = []
        reasons: dict[str, str] = {}
        while time.monotonic() < deadline and steady < 3:
            state = {k: s.leader() for k, s in servers.items()}
            holders = [k for k, (held, _) in state.items() if held]
            reasons = {k: why for k, (_, why) in state.items()}
            aside = all("to a newer build" in reasons[k] for k in ("N-1", "N"))
            steady = steady + 1 if holders == ["N+1"] and aside else 0
            time.sleep(2)
        self.check(
            holders == ["N+1"],
            f"one process of the newest build runs the workers ({holders}; {reasons})",
        )
        for label in ("N-1", "N"):
            self.check(
                "to a newer build" in reasons[label],
                f"{label} leaves the lease to N+1 ({reasons[label]})",
            )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument(
        "--base",
        default="",
        help="the N-1 revision (default: merge base with origin/main)",
    )
    ap.add_argument("--keep", action="store_true", help="keep ClickHouse and the logs")
    ap.add_argument(
        "--port-base", type=int, default=0, help="use PORT..PORT+3 (default: free ports)"
    )
    ap.add_argument(
        "--require", action="store_true", help="fail instead of skipping when it cannot run"
    )
    args = ap.parse_args(argv)
    if args.port_base:
        _PORTS.extend(range(args.port_base, args.port_base + 4))
    if not shutil.which("docker") or not shutil.which("git"):
        return _skip("needs docker and git", required=args.require)
    if subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
        return _skip("the docker daemon is not reachable", required=args.require)
    base = args.base
    if not base:
        mb = subprocess.run(
            ["git", "-C", str(ROOT), "merge-base", "HEAD", "origin/main"],
            capture_output=True,
            text=True,
        )
        if mb.returncode != 0:
            return _skip(
                "no origin/main to take the base build from (pass --base)",
                required=args.require,
            )
        base = mb.stdout.strip()
    resolved = subprocess.run(
        ["git", "-C", str(ROOT), "rev-parse", "--verify", f"{base}^{{commit}}"],
        capture_output=True,
        text=True,
    )
    if resolved.returncode != 0:
        return _skip(f"the base revision {base} is unavailable", required=args.require)
    base = resolved.stdout.strip()
    work = Path(tempfile.mkdtemp(prefix="loom-mixed-"))
    failures: list[str] = []
    servers: list[Server] = []
    try:
        with clickhouse(args.keep) as ch_port:
            old = Server("base", base_tree(base, work / "base"), ch_port, work)
            new = Server("head", worktree_copy(work / "head"), ch_port, work)
            nxt = Server("next", worktree_copy(work / "next"), ch_port, work)
            servers += [old, new, nxt]
            print(f"next carries {add_noop_migration(nxt.tree)}")
            if build_frontend(new.tree, node_modules=ROOT / "frontend" / "node_modules"):
                print("dashboard bundles: base, head, and head with one line more")
                build_frontend(old.tree)
                with (nxt.tree / "frontend" / "src" / "main.tsx").open("a") as f:
                    f.write(NEXT_BUNDLE_LINE)
                build_frontend(nxt.tree, node_modules=new.tree / "frontend" / "node_modules")
            print(f"base {base[:12]} boots on an empty ClickHouse")
            old.start()
            print("head boots and applies its migrations")
            new.start()
            print("base restarts on head's schema")
            old.restart()
            nxt.start()
            failures = Scenario(
                old,
                new,
                nxt,
                ch_port,
                require_lossy_copy=base == LOSSY_PROMOTION_BASE,
                # The event-view build writes hashless stubs, outside the repair proof.
                repair_previous_promotions=base != EVENT_VIEWS_BASE,
            ).run_all()
    except Exception:
        for s in servers:
            print(f"--- {s.name} log tail ---\n{s.tail()}")
        raise
    finally:
        for s in servers:
            s.stop()
        if not args.keep:
            shutil.rmtree(work, ignore_errors=True)
        else:
            print(f"logs kept in {work}")
    if failures:
        print(f"mixed-version gate: {len(failures)} failure(s)")
        return 1
    print("mixed-version gate: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
