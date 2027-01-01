"""The upgrade from the last release, every move up the deployment ladder and the absorb
of team deployments into a central one, with the same data read back after each.

1. The base build (default: the newest release tag) serves an empty ClickHouse of the
   release its chart pins, and `deployment_scenario.py seed` writes one of each kind of
   state through it, a volume of users, memories and documents, and an indexed repository.
2. A move refuses the deployment until it runs this version, when this build carries a
   migration the base lacks. The strict dry run names the table rebuild such a migration
   declares for a table that holds rows, and `scripts.ops.table_rebuild` moves the table;
   with no rebuild due it passes at once. On ClickHouse alone the 1.4 upgrade migrates
   and imports stored credentials before boot. The scenario reads every item back,
   writes once more and runs a report. The moves' targets run LOOM_CLICKHOUSE_IMAGE.
3. With `--bulk N`, N agent events go straight into ClickHouse, spread over months, so
   each move copies many partitions, and up to 3000 memories through `memory.bulk_set`.
4. `loom deployment move --to-clickhouse` onto a second ClickHouse.
5. `loom deployment move --to-postgres` beside that ClickHouse: the switch of the
   memory authority, in place.
6. `loom deployment move --to-clickhouse --to-postgres` onto a third ClickHouse and a
   Postgres of a newer major, which takes the text COPY.
7. A Loom Lite installation, seeded on its own with the same volume and an indexed
   repository, moves to a fourth ClickHouse and a Postgres in one command.
8. Two team deployments on ClickHouse are absorbed into a central one that serves an org
   of its own (`loom instance absorb`): one by a pass while it serves and a last one once
   it stopped; the other, whose first org the base build seeds, is refused until it is
   upgraded in place (as a move is in step 2, when this build carries a migration the
   base lacks), takes a second org from this build, and is stopped for each of its two
   absorbs, serving the second org in between, which `instance.absorb` then takes.
   A third is merged in under another org name (`loom instance merge`). Both absorbed
   sources refuse to boot; the first, released, serves again and refuses its org, which
   its own directory holds suspended.
9. A team on ClickHouse and Postgres, seeded by the base build, is absorbed into a central
   deployment of that shape, with its originals and context offloads.

After each move this build serves the target, the scenario verifies, a sample of the
bulk memories reads back and the event count matches; the stores moved away from
refuse to serve. After the absorbs, every org reads back on the unrestarted central
deployment, and each source left empty refuses to serve. Steps 1 to 6 are the `ladder`
stage, step 7 `lite`, step 8 `consolidate` and step 9 `consolidate-pg`.

    python scripts/gates/deployment_moves.py [--base v1.4.2] [--bulk 20000] [--require]
        [--stage ladder|lite|consolidate|consolidate-pg ...] [--work DIR]

Run `--stage consolidate --base current` to seed every team from the checkout.
Needs Docker and this checkout's virtualenv. A release is run on the ClickHouse it shipped
with: a newer ClickHouse can refuse an older release's migrations.
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import httpx

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:  # run as a file: this checkout's server, not an installed one
    sys.path.insert(0, str(ROOT))

from scripts.gates.mixed_version import (  # noqa: E402
    CH_IMAGE,
    CH_PASSWORD,
    _free_port,
    base_tree,
    clickhouse_options,
    container,
)
from scripts.gates.testsupport.fault_gate.object_store import (  # noqa: E402
    S3_ENV,
    S3_IMAGE,
)
from server.core.moved_away import lite_release  # noqa: E402
from server.identity.domain.deployment_versions import Standing  # noqa: E402

JWT_SECRET = "deployment-moves-gate-secret-" + "0" * 32
ORG = "acme"
PG_OLD = os.environ.get("LOOM_MOVES_PG_IMAGE", "postgres:16")
PG_NEW = os.environ.get("LOOM_MOVES_PG_NEXT_IMAGE", "postgres:18")
BULK_NS = "bulk"
# The most memories `--bulk` writes through the API, which runs every write check on
# each; the rest of the volume is agent events, inserted straight into ClickHouse.
BULK_MEMORIES = 3000
# The operation the inserted agent events name: no op of the server's, whose calls during
# the checks log events of their own.
BULK_OP = "gate.bulk"
# Agent events are spread over this many days: under the table's own retention, so no
# merge drops a row between the count on the source and the count on the target.
BULK_DAYS = 80
SCENARIO = ROOT / "scripts" / "gates" / "deployment_scenario.py"
# The volume every seeded namespace gets on top of one of each kind of state: end users,
# their memories in all, documents with their original files (`deployment_scenario.py`).
# `--users`, `--memories` and `--documents` change it.
VOLUME = {"users": 20, "memories": 1000, "documents": 24}
# The files of the code repository a team indexes with `loom code backfill`, each with two
# functions of names its own (`--code-files`).
CODE = {"files": 120}
CODE_NS = "code"


class GateFailed(RuntimeError):
    pass


def latest_release() -> str:
    tags = subprocess.run(
        ["git", "-C", str(ROOT), "tag", "--list", "v[0-9]*", "--sort=-v:refname"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    finals = [t for t in tags if "-" not in t]
    if not finals:
        raise GateFailed("no release tag in this clone (fetch the tags)")
    return finals[0]


def release_clickhouse(tag: str) -> str:
    """The ClickHouse image `tag`'s chart pins."""
    values = subprocess.run(
        ["git", "-C", str(ROOT), "show", f"{tag}:deploy/helm/loom/values.yaml"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    found = re.search(r"image:\s*(clickhouse/clickhouse-server:[0-9.]+)", values)
    if not found:
        raise GateFailed(f"{tag}'s chart pins no ClickHouse image")
    return found.group(1)


def sealing_root(secret: str) -> str:
    """The sealing root of a deployment that signs under `secret`: another value, as
    readiness asks of one with auth on. An absorb is given the source's."""
    return f"sealing-{secret}"


def mint(secret: str = JWT_SECRET, *, platform: bool = False, org: str = "") -> str:
    """An admin token on every namespace of `org` (default ORG), or with `platform` a
    platform admin's, signed as kid `default`, which every build verifies."""
    import uuid

    import jwt

    claims = {
        "sub": "moves-gate",
        "org": "*" if platform else (org or ORG),
        "namespaces": ["*"],
        "roles": ["platform_admin"] if platform else ["admin"],
        "iss": "loom",
        "aud": "loom-platform",
        "iat": int(time.time()),
        "jti": uuid.uuid4().hex,
        "sa": True,
    }
    return jwt.encode(claims, secret, algorithm="HS256", headers={"kid": "default"})


# ---- stores -------------------------------------------------------------------------------


class Stores:
    """The containers this run starts, removed by their exact names at the end."""

    def __init__(self, keep: bool) -> None:
        self.keep = keep
        self.names: list[str] = []
        self.prefix = f"loom-moves-{os.getpid()}"
        self._stack = contextlib.ExitStack()

    def start(self, name: str, options: list[str]) -> None:
        """`docker create` with `options`, then `docker start`. A failed start removes the
        container at once; a started one is removed by `close`. Neither happens under
        `keep`."""
        self._stack.enter_context(container(name, options, self.keep))
        self.names.append(name)

    def clickhouse(self, label: str, image: str = CH_IMAGE) -> int:
        port = _free_port()
        name = f"{self.prefix}-ch-{label}"
        self.start(name, [*clickhouse_options(name, port), image])
        _wait(
            lambda: httpx.get(f"http://127.0.0.1:{port}/ping", timeout=2).status_code == 200,
            f"ClickHouse {label}",
        )
        return port

    def postgres(self, label: str, image: str) -> str:
        port = _free_port()
        name = f"{self.prefix}-pg-{label}"
        self.start(
            name,
            ["--name", name, "-p", f"127.0.0.1:{port}:5432"]
            + ["-e", "POSTGRES_USER=loom", "-e", f"POSTGRES_PASSWORD={CH_PASSWORD}"]
            + ["-e", "POSTGRES_DB=loom", image, "-c", "wal_level=logical"],
        )
        # The image's init serves the socket alone first; TCP answers once it is done.
        ready = [
            "docker",
            "exec",
            name,
            "pg_isready",
            "-U",
            "loom",
            "-d",
            "loom",
            "-h",
            "127.0.0.1",
        ]
        _wait(
            lambda: subprocess.run(ready, capture_output=True).returncode == 0, f"Postgres {label}"
        )
        return f"postgres://loom:{CH_PASSWORD}@127.0.0.1:{port}/loom"

    def sql_surface_host(self, label: str) -> str:
        """ClickHouse reaches Postgres on the bridge. Only Loom uses the published port."""
        name = f"{self.prefix}-pg-{label}"
        address = subprocess.check_output(
            [
                "docker",
                "inspect",
                "--format",
                "{{.NetworkSettings.Networks.bridge.IPAddress}}",
                name,
            ],
            text=True,
        ).strip()
        if not address:
            raise GateFailed(f"no Docker bridge address for {name}")
        return f"{address}:5432"

    def s3(self) -> str:
        """An S3-compatible store; its endpoint. Each stage of a run starts its own."""
        port = _free_port()
        name = f"{self.prefix}-s3-{port}"
        self.start(name, ["--name", name, "-p", f"127.0.0.1:{port}:5000", S3_IMAGE])
        endpoint = f"http://127.0.0.1:{port}"
        _wait(lambda: httpx.get(endpoint, timeout=2).status_code == 200, "the S3 store")
        return endpoint

    @contextlib.contextmanager
    def source(self) -> Iterator[Stores]:
        """Retire one source after its cutover checks. If a check raises, leave its
        stores until the outer cleanup stops the servers and their transfer workers."""
        team = Stores(self.keep)
        self._stack.callback(team.close)
        yield team
        if not self.keep:
            team.close()

    def close(self) -> None:
        if self.keep:
            print("kept: " + " ".join(self.names))
        self._stack.close()


def _wait(ok: Callable[[], bool], what: str, seconds: float = 120) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        with contextlib.suppress(Exception):
            if ok():
                return
        time.sleep(1)
    raise GateFailed(f"{what} did not start")


def ch_sql(port: int, query: str) -> str:
    r = httpx.post(
        f"http://127.0.0.1:{port}/",
        params={"user": "loom", "password": CH_PASSWORD},
        content=query.encode(),
        timeout=600,
    )
    if r.status_code != 200:
        raise GateFailed(f"ClickHouse: {r.text[:400]}")
    return r.text.strip()


# ---- one deployment's processes -----------------------------------------------------------


class Deployment:
    """One deployment's settings, and this build's (or the base build's) processes on it."""

    # Every server still running, stopped at the end however the run ends.
    running: ClassVar[set[Deployment]] = set()

    def __init__(self, name: str, work: Path, env: dict[str, str]) -> None:
        self.name, self.work, self.env = name, work, env
        self.proc: subprocess.Popen[bytes] | None = None
        self.url = ""

    @classmethod
    def clickhouse(cls, name: str, work: Path, ch_port: int, pg_dsn: str = "") -> Deployment:
        env = _base_env(name)
        env.update(
            LOOM_STORAGE="clickhouse",
            LOOM_CH_HOST="127.0.0.1",
            LOOM_CH_PORT=str(ch_port),
            LOOM_CH_USER="loom",
            LOOM_CH_PASSWORD=CH_PASSWORD,
            LOOM_CH_SECURE="false",
            LOOM_AUTH_REQUIRED="true",
            LOOM_JWT_SECRET=JWT_SECRET,
            LOOM_SEALING_SECRET=sealing_root(JWT_SECRET),
        )
        if pg_dsn:
            # One Postgres with no standby: the gate's stores, not a durable deployment.
            env.update(
                LOOM_STORAGE_AUTHORITY="postgres", LOOM_PG_DSN=pg_dsn, LOOM_PG_DURABILITY="local"
            )
        return cls(name, work, env)

    def use_roots(self, secret: str) -> None:
        """Sign under `secret`, and seal under its sealing root."""
        self.env.update(LOOM_JWT_SECRET=secret, LOOM_SEALING_SECRET=sealing_root(secret))

    @property
    def log(self) -> Path:
        return self.work / f"{self.name}.log"

    def serve(self, tree: Path = ROOT, lite_path: Path | None = None) -> str:
        port = _free_port()
        self.url = f"http://127.0.0.1:{port}"
        if lite_path is None:
            cmd = ["-m", "uvicorn", "server.main:app", "--host", "127.0.0.1", "--port", str(port)]
        else:
            cmd = ["-m", "server.cli", "lite", "--path", str(lite_path), "--port", str(port)]
        env = {**self.env, "PYTHONPATH": os.pathsep.join(filter(None, [str(tree), _shim()]))}
        out = self.log.open("ab")
        self.proc = subprocess.Popen(
            [sys.executable, *cmd],
            cwd=tree,
            env=env,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        Deployment.running.add(self)
        deadline = time.monotonic() + 600  # an upgrade runs its migrations at boot
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise GateFailed(f"{self.name} exited at boot:\n{self.tail()}")
            with contextlib.suppress(httpx.HTTPError):
                if httpx.get(f"{self.url}/v1/health", timeout=2).status_code == 200:
                    return self.url
            time.sleep(1)
        raise GateFailed(f"{self.name} never became healthy:\n{self.tail()}")

    def refuses(self, said: str = "moved to") -> None:
        """This build's boot on stores that moved away: it exits, and says where to (`said`:
        "were absorbed into" for an absorb's source)."""
        before = self.log.stat().st_size if self.log.exists() else 0
        try:
            self.serve()
        except GateFailed:
            log = self.log.read_text(errors="replace")[before:]
            if said not in log:
                raise GateFailed(f"{self.name} exited, not as moved away:\n{log[-3000:]}") from None
            print(f"✓ {self.name} refuses to serve: its stores moved away")
            return
        self.stop()
        raise GateFailed(f"{self.name} served after its stores moved away")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            # SIGTERM: a graceful stop marks the process stopped, which the move checks.
            self.proc.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.proc.wait(60)
        if self.proc:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.proc.pid, signal.SIGKILL)
            self.proc.wait()
        self.proc = None
        Deployment.running.discard(self)

    @classmethod
    def stop_all(cls) -> None:
        for d in list(cls.running):
            d.stop()

    def use_bucket(self, endpoint: str, bucket: str, prefix: str) -> None:
        """Keep new originals as objects under `prefix` of `bucket`, which it creates."""
        client = _s3(endpoint)
        if bucket not in {b["Name"] for b in client.list_buckets().get("Buckets", [])}:
            client.create_bucket(Bucket=bucket, ObjectLockEnabledForBucket=True)
        self.env.update(
            S3_ENV,
            LOOM_DOCUMENT_OBJECT_STORE="s3",
            LOOM_DOCUMENT_S3_BUCKET=bucket,
            LOOM_DOCUMENT_S3_PREFIX=prefix,
            LOOM_DOCUMENT_S3_ENDPOINT_URL=endpoint,
            LOOM_DOCUMENT_S3_REGION="us-east-1",
        )

    def loom(
        self,
        *args: str,
        extra: dict[str, str] | None = None,
        tree: Path = ROOT,
        module: str = "server.cli",
    ) -> str:
        env = {
            **self.env,
            **(extra or {}),
            "PYTHONPATH": os.pathsep.join(filter(None, [str(tree), _shim()])),
        }
        done = subprocess.run(
            [sys.executable, "-P", "-m", module, *args],
            cwd=tree,
            env=env,
            capture_output=True,
            text=True,
        )
        with self.log.open("a") as f:
            f.write(f"\n$ loom {' '.join(args)}\n{done.stdout}{done.stderr}")
        if done.returncode:
            raise GateFailed(
                f"loom {' '.join(args)} exited {done.returncode}:\n"
                f"{(done.stdout + done.stderr)[-4000:]}"
            )
        return done.stdout

    def tail(self, n: int = 6000) -> str:
        return self.log.read_text(errors="replace")[-n:] if self.log.exists() else ""


def _base_env(name: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("LOOM_")}
    env.update(
        # An empty value skips the checkout's .env. The code sandbox hides any named
        # file from Git, which needs to open /dev/null.
        LOOM_ENV_FILE="",
        LOOM_EMBEDDING_MODEL="fake-ngram-1024",
        LOOM_LLM_PROVIDER="fake",
        LOOM_ASSISTANT_ENABLED="false",
        LOOM_LATENCY_BUDGET_MULTIPLIER="10",
        LOOM_OTEL_ENABLED="false",
        LOOM_DEPLOYMENT="1",
        LOOM_INSTANCE_LABEL=f"ci:deployment-moves-{name}",
    )
    return env


def _shim() -> str:
    """A directory of `sitecustomize` the runner names for its chDB build, if any."""
    return os.environ.get("LOOM_MOVES_PYTHONPATH", "")


# ---- the data -----------------------------------------------------------------------------


def scenario(mode: str, url: str, token: str, *args: str) -> None:
    cmd = [sys.executable, str(SCENARIO), mode, "--url", url, *args]
    if mode == "seed":
        cmd += [a for k, v in VOLUME.items() for a in (f"--{k}", str(v))]
    if token:
        cmd += ["--token", token]
    done = subprocess.run(cmd, capture_output=True, text=True)
    print(done.stdout.rstrip()[-1500:])
    if done.returncode:
        raise GateFailed(
            f"scenario {mode} failed on {url}:\n{done.stdout[-4000:]}{done.stderr[-2000:]}"
        )


def seed(
    url: str,
    token: Callable[[], str] | None,
    *args: str,
    out: Path,
    label: bool = True,
    require_label: bool = False,
) -> None:
    """`scenario seed`, one namespace at a time, each on a token `token` mints for it, and
    their expectations in `out` as one. A bot's write takes the label of what its token
    read, and a labelled write is stored in its target's derived shadow, which a reader of
    the target alone does not read: one token that seeded a namespace would label its
    writes in the next, and a build that labels writes refuses the next's first facts,
    which declare content from outside Loom. With `label`, each namespace after the
    first takes a memory derived from the first, which a build that labels writes stores
    in that shadow. With `require_label` the seed fails unless it is stored there: set
    for a deployment that serves this checkout with sign-in on, never for a release or
    Loom Lite, which store it in the namespace itself. A merge reads an export, which
    leaves shadows out, so its source is seeded without one."""
    from scripts.gates.deployment_scenario import DEFAULT_NAMESPACES

    first = DEFAULT_NAMESPACES[0]
    namespaces: dict[str, Any] = {}
    exp: dict[str, Any] = {}
    for ns in DEFAULT_NAMESPACES:
        part = out.with_name(f"{out.stem}-{ns}{out.suffix}")
        derived = ["--label-from", first] if label and ns != first else []
        derived += ["--require-label"] if derived and require_label else []
        scenario(
            "seed",
            url,
            token() if token else "",
            *args,
            "--namespace",
            ns,
            *derived,
            "--out",
            str(part),
        )
        exp = json.loads(part.read_text())
        namespaces |= exp["namespaces"]
    out.write_text(json.dumps({**exp, "namespaces": namespaces}, indent=2))


def derive(url: str, token: str, exp: Path) -> None:
    """A memory derived from the first seeded namespace into the second, written by this
    build into the second's derived shadow and added to `exp`: a deployment seeded by a
    release without labels holds no shadow until then."""
    from scripts.gates.deployment_scenario import DEFAULT_NAMESPACES

    first, then = DEFAULT_NAMESPACES[:2]
    scenario("label", url, token, "--expect", str(exp), "--namespace", then, "--label-from", first)


def _call(url: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = httpx.post(
        f"{url}/v1/{op}", json=body, timeout=300, headers={"Authorization": f"Bearer {token}"}
    )
    if r.status_code != 200:
        raise GateFailed(f"{op}: {r.status_code} {r.text[:400]}")
    return dict(r.json())


def _s3(endpoint: str) -> Any:
    import boto3

    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name="us-east-1",
        aws_access_key_id=S3_ENV["AWS_ACCESS_KEY_ID"],
        aws_secret_access_key=S3_ENV["AWS_SECRET_ACCESS_KEY"],
    )


def objects_under(endpoint: str, bucket: str, prefix: str) -> list[str]:
    pages = _s3(endpoint).get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix)
    return [o["Key"] for page in pages for o in page.get("Contents", [])]


def drop_objects(endpoint: str, bucket: str, prefix: str) -> int:
    """Remove a team's objects without matching its sibling journal prefix."""
    directory = prefix.rstrip("/") + "/"
    keys = objects_under(endpoint, bucket, directory)
    for start in range(0, len(keys), 1000):
        _s3(endpoint).delete_objects(
            Bucket=bucket, Delete={"Objects": [{"Key": k} for k in keys[start : start + 1000]]}
        )
    if objects_under(endpoint, bucket, directory):
        raise GateFailed(f"source objects remain under {bucket}/{directory}")
    return len(keys)


def code_repo(work: Path, org: str) -> Path:
    """A git repository of CODE["files"] Python files, each defining `handler_<org>_<k>`
    and `helper_<org>_<k>`."""
    root = work / f"code-{org}"
    if root.exists():
        return root
    root.mkdir()

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    for k in range(CODE["files"]):
        path = root / "src" / f"pkg_{k // 20}" / f"mod_{k}.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"def helper_{org}_{k}(x):\n    return x * {k + 2}\n\n\n"
            f"def handler_{org}_{k}(x):\n    return helper_{org}_{k}(x) + {k}\n"
        )
    git("add", "-A")
    git("-c", "user.email=gate@example.com", "-c", "user.name=gate", "commit", "-q", "-m", "code")
    return root


def seed_code(d: Deployment, org: str, work: Path, tree: Path = ROOT) -> dict[str, Any]:
    """Index a repository into `org`'s code namespace with the build at `tree`."""
    repo = code_repo(work, org)
    env = {
        "LOOM_CODE_ORG": org,
        "LOOM_CODE_NAMESPACE": CODE_NS,
        "LOOM_CODE_REPO": f"example/{org}-app",
        "LOOM_CODE_GIT_REMOTE": str(repo),
        "LOOM_CODE_GIT_DIR": str(work / f"{d.name}-{org}-mirror.git"),
    }
    started = time.monotonic()
    d.loom("code", "init", extra=env, tree=tree)
    d.loom("code", "backfill", "--phase", "index", extra=env, tree=tree)
    took = time.monotonic() - started
    print(f"indexed {CODE['files']} files into {org}/{CODE_NS} in {took:.0f} s")
    return {"org": org, "files": CODE["files"]}


def verify_code(url: str, token: str, code: dict[str, Any]) -> None:
    """Every indexed file is listed and a sample of symbols resolves."""
    if not code:
        return
    org, n = code["org"], int(code["files"])
    base = {"org": org, "namespace": CODE_NS}
    got = _call(url, token, "code.files", {**base, "path_prefix": "src/", "limit": 500})
    if got.get("total") != n:
        raise GateFailed(f"code.files on {org}/{CODE_NS}: {got.get('total')} files, {n} indexed")
    for k in sorted({0, n // 2, n - 1}):
        name = f"handler_{code.get('source_org', org)}_{k}"
        found = _call(url, token, "code.symbol", {**base, "name": name})
        if f"src/pkg_{k // 20}/mod_{k}.py" not in json.dumps(found):
            raise GateFailed(f"code.symbol {name} on {org}/{CODE_NS}: {json.dumps(found)[:400]}")
    print(f"✓ code: {n} files of {org}/{CODE_NS} listed, their symbols resolve")


# What a move and an absorb answer for a deployment whose stores lack a migration this
# build carries (`server.identity.domain.deployment_versions`).
UPGRADE_FIRST = "upgrade the deployment in place first"
SOURCE_OLDER = "the source is on an older Loom version than this deployment"


class _Ledger:
    """`ch_sql` on a deployment's ClickHouse as the client `server.cli.deployment_version`
    reads the migration ledger through."""

    def __init__(self, ch_port: int) -> None:
        self.ch_port = ch_port

    def query(self, sql: str) -> Any:
        return SimpleNamespace(result_rows=[(n,) for n in ch_sql(self.ch_port, sql).splitlines()])


def standings(d: Deployment) -> list[Standing]:
    """`d`'s stores against this build's migrations, read as a move and an absorb read them
    (`server.cli.deployment_version.standings`): its ClickHouse's ledger and, under the
    Postgres authority, its Postgres's. A baseline that covers what a store applied is
    not pending there."""
    from server.cli import deployment_version

    port = int(d.env["LOOM_CH_PORT"])
    return deployment_version.standings(_Ledger(port), "loom", d.env.get("LOOM_PG_DSN", ""))


def pending_files(d: Deployment) -> list[Path]:
    """The ClickHouse migration files `d`'s store has yet to apply, in the order they run."""
    from server.cli import deployment_version
    from server.core.paths import MIGRATIONS_DIR
    from server.core.schema.journal import sorted_migrations

    ledger = deployment_version.clickhouse_ledger(_Ledger(int(d.env["LOOM_CH_PORT"])), "loom")
    due = set(deployment_version.clickhouse_standing(ledger).pending)
    return [f for f in sorted_migrations(MIGRATIONS_DIR.glob("*.sql")) if f.name in due]


def refused_behind(d: Deployment, base: str, run: Callable[[], Any], says: str, what: str) -> None:
    """`refused`, when `d`'s stores, which `base` migrated, lack a migration this build
    carries (`standings`). Otherwise nothing refuses them."""
    if any(not s.current for s in standings(d)):
        refused(run, says, what)
        return
    stores = "ClickHouse or Postgres" if d.env.get("LOOM_PG_DSN") else "ClickHouse"
    print(f"· {what}: no refusal expected, {base} lacks no {stores} migration of this build")


def rows_in(ch_port: int, table: str) -> int:
    """The rows of `loom.<table>` on the ClickHouse at `ch_port`, 0 when it has no such table."""
    if ch_sql(ch_port, f"EXISTS TABLE loom.{table}") != "1":
        return 0
    return int(ch_sql(ch_port, f"SELECT count() FROM loom.{table}"))


def rebuilds_due(d: Deployment) -> list[str]:
    """The tables a ClickHouse migration `d`'s store has yet to apply declares with `-- loom:
    rebuild-if-empty` that hold rows there, in the order the files run. The runner refuses
    such a file until `scripts.ops.table_rebuild` has moved the table onto its key, and
    rebuilds an empty or absent table itself."""
    from server.core.schema.table_rebuild import declared_tables

    files = pending_files(d)
    declared = dict.fromkeys(t for f in files for t in declared_tables(f.read_text()))
    return [t for t in declared if rows_in(int(d.env["LOOM_CH_PORT"]), t)]


def upgrade_in_place(d: Deployment, base: str) -> None:
    """This build on stores the base release served, as an operator upgrades
    (docs/operations/upgrades.md#upgrade-procedure, step 2): while a migration the base
    lacks moves a table that holds rows onto another key (`rebuilds_due`), the strict dry
    run refuses, naming the tool that moves it; once the tool has moved each, or when none
    is due, the strict dry run passes. The 1.4 ClickHouse upgrade imports credentials
    before boot."""
    import_secrets = base.startswith("v1.4.") and not d.env.get("LOOM_PG_DSN")
    if import_secrets:
        d.loom("secrets", "reseal", "--from-1-4", "--dry-run")
    strict = ("migrate", "--dry-run", "--strict")
    if tables := rebuilds_due(d):
        refused(
            lambda: d.loom(*strict),
            "python -P -m scripts.ops.table_rebuild --table <t> --dry-run",
            f"the strict dry run on {d.name}'s stores",
        )
        at = {"LOOM_REBUILD_DIR": str(d.work)}  # the tool's records, out of the checkout
        for table in tables:
            d.loom("--table", table, "--dry-run", extra=at, module="scripts.ops.table_rebuild")
            d.loom("--table", table, "--yes", extra=at, module="scripts.ops.table_rebuild")
            print(f"✓ {d.name}: loom.{table} moved onto its key")
    else:
        print(f"· {d.name}: no migration {base} lacks rebuilds a table that holds rows")
    d.loom(*strict)
    print(f"✓ the strict dry run on {d.name}'s stores passes")
    if import_secrets:
        d.loom("migrate")
        d.loom("secrets", "reseal", "--from-1-4")
        d.loom("secrets", "reseal", "--check-open")
        print(f"✓ {d.name}: stored credentials open under the sealing root")
    d.serve()


def refused(run: Callable[[], Any], says: str, what: str) -> None:
    """`run` fails, saying `says`."""
    try:
        run()
    except GateFailed as e:
        if says not in str(e):
            raise GateFailed(f"{what} refused, not as expected:\n{str(e)[-1500:]}") from None
        print(f"✓ {what} refuses: {says}")
        return
    raise GateFailed(f"{what} ran")


def bulk_value(i: int) -> str:
    """Text of its own for each bulk memory: values that read alike to the embedder
    would take the write path's dedupe and conflict checks, not the move, to the test."""
    digest = hashlib.sha256(f"bulk:{i}".encode()).hexdigest()
    return f"ledger {i}: " + " ".join(digest[k : k + 8] for k in range(0, 48, 8))


def bulk_seed(url: str, token: str, ch_port: int, n: int) -> dict[str, Any]:
    ident = {"org": ORG, "namespace": BULK_NS, "agent": "bulk"}
    memories = min(n, BULK_MEMORIES)
    for start in range(0, memories, 1000):
        # The token is a bot's that has read nothing, and each entry of such a write
        # declares where its content comes from: `labels: []`, from outside Loom.
        entries = [
            {"memory_key": f"bulk-{i:07d}", "value": bulk_value(i), "labels": []}
            for i in range(start, min(memories, start + 1000))
        ]
        _call(url, token, "memory.bulk_set", {**ident, "entries": entries})
    ch_sql(
        ch_port,
        "INSERT INTO loom.agent_events (ts, org, namespace, agent, user_id, session_id, "
        "operation, request_id, latency_ms, success) "
        f"SELECT now64(3) - toIntervalSecond(number % {BULK_DAYS * 86400}), '{ORG}', "
        f"'{BULK_NS}', 'bulk', '-', '-', '{BULK_OP}', toString(number), number % 500, 1 "
        f"FROM numbers({n})",
    )
    return {"memories": memories, "events": events(ch_port)}


def events(ch_port: int) -> int:
    return int(
        ch_sql(
            ch_port,
            f"SELECT count() FROM loom.agent_events WHERE namespace = '{BULK_NS}'"
            f" AND operation = '{BULK_OP}'",
        )
    )


def bulk_verify(url: str, token: str, ch_port: int, bulk: dict[str, Any]) -> None:
    if not bulk:
        return
    n = int(bulk["memories"])
    sample = sorted({(i * 7919) % n for i in range(min(n, 500))})
    got = _call(
        url,
        token,
        "memory.bulk_get",
        {
            "org": ORG,
            "namespace": BULK_NS,
            "agent": "bulk",
            "memory_keys": [f"bulk-{i:07d}" for i in sample],
        },
    )
    text = json.dumps(got)
    missing = [i for i in sample if bulk_value(i) not in text]
    if missing:
        raise GateFailed(
            f"{len(missing)} of {len(sample)} sampled bulk memories missing: {missing[:5]}"
        )
    have = events(ch_port)
    if have != bulk["events"]:
        raise GateFailed(f"bulk agent events: {have} on the target, {bulk['events']} seeded")
    print(f"✓ bulk: {len(sample)} sampled memories of {n}, {have} agent events")


# A service-level minute older than the 31 days a refold of the ledger reads: the SLI
# roll-up holds it alone, so a move and an absorb carry it, once.
SLI_HISTORY_OP = "gate.sli-history"


def sli_history_seed(ch_port: int, org: str) -> None:
    ch_sql(
        ch_port,
        "INSERT INTO loom_telemetry.sli_minute (minute, slo_class, operation, org, requests, "
        "latency, ingested_hwm) SELECT toStartOfMinute(now() - toIntervalDay(200)), "
        f"'interactive', '{SLI_HISTORY_OP}', '{org}', 7, "
        "quantilesTDigestState(0.5, 0.95, 0.99)(toUInt32(number)), "
        "now64(3) - toIntervalDay(200) FROM numbers(7)",
    )


def sli_history_verify(ch_port: int, org: str) -> None:
    got = ch_sql(
        ch_port,
        "SELECT sum(requests) FROM loom_telemetry.sli_minute FINAL "
        f"WHERE org = '{org}' AND operation = '{SLI_HISTORY_OP}'",
    )
    if got != "7":
        raise GateFailed(f"{org}'s service-level minute from 200 days ago reads {got} requests, 7")
    print(f"✓ {org}'s service-level minute from 200 days ago, once")


# ---- the stages ---------------------------------------------------------------------------


def stage(title: str) -> None:
    print(f"\n== {title}", flush=True)


def base_build(work: Path, base: str) -> Path:
    """The base release's tree, extracted once a run."""
    into = work / "base"
    return into if into.exists() else base_tree(base, into)


def upgrade(stores: Stores, work: Path, base: str) -> tuple[Deployment, int, Path, dict[str, Any]]:
    image = release_clickhouse(base)
    stage(f"{base} seeds on {image}, this build upgrades the same ClickHouse")
    ch = stores.clickhouse("a", image)
    a = Deployment.clickhouse("a", work, ch)
    tree = base_build(work, base)
    a.serve(tree)
    exp = work / "exp-a.json"
    try:
        seed(a.url, mint, "--org", ORG, "--tag", "a", out=exp)
        code = seed_code(a, ORG, work, tree)
    finally:
        a.stop()
    # A deployment changes its type only at this version: an upgrade comes first.
    nowhere = f"http://loom@127.0.0.1:{_free_port()}/loom"
    refused_behind(
        a,
        base,
        lambda: a.loom("deployment", "move", "--to-clickhouse", nowhere),
        UPGRADE_FIRST,
        f"a move of a deployment still on {base}",
    )
    upgrade_in_place(a, base)
    scenario("verify", a.url, mint(), "--expect", str(exp))
    verify_code(a.url, mint(), code)
    # Readiness alone does not exercise the analyst credential saved by the base.
    report = _call(
        a.url,
        mint(),
        "insights.query",
        {"org": ORG, "namespace": "team", "sql": "SELECT actor FROM memory LIMIT 1"},
    )
    if not report["row_count"]:
        raise GateFailed("the upgraded analyst could not read the seeded memory")
    # Each move from here carries a derived shadow.
    derive(a.url, mint(), exp)
    return a, ch, exp, code


def move(src: Deployment, dst: Deployment, *flags: str, secrets: dict[str, str]) -> float:
    started = time.monotonic()
    if host := dst.env.get("LOOM_SQL_SURFACE_PG_HOST"):
        secrets = {**secrets, "LOOM_SQL_SURFACE_PG_HOST": host}
    print(src.loom("deployment", "move", *flags, extra=secrets)[-1500:])  # the plan
    applied = src.loom("deployment", "move", *flags, "--apply", extra=secrets)
    print(applied[-2500:])
    if "LOOM_MOVE_PG_DSN" in secrets:
        check_sql_surface(applied)
    return time.monotonic() - started


def check_sql_surface(applied: str) -> None:
    if "✓ Postgres: the SQL surface reads its grants from Postgres" not in applied:
        raise GateFailed("ClickHouse could not read the SQL surface's Postgres grants")


def ladder(stores: Stores, work: Path, base: str, bulk_n: int) -> None:
    a, ch_a, exp, code = upgrade(stores, work, base)
    token = mint()
    bulk: dict[str, Any] = {}
    if bulk_n:
        stage(f"{min(bulk_n, BULK_MEMORIES)} memories and {bulk_n} agent events")
        bulk = bulk_seed(a.url, token, ch_a, bulk_n)
    a.stop()
    sli_history_seed(ch_a, ORG)

    stage("ClickHouse to another ClickHouse")
    ch_b = stores.clickhouse("b")
    secrets = {"LOOM_MOVE_CH_PASSWORD": CH_PASSWORD}
    b = Deployment.clickhouse("b", work, ch_b)
    took = move(a, b, "--to-clickhouse", f"http://loom@127.0.0.1:{ch_b}/loom", secrets=secrets)
    _check(b, exp, bulk, ch_b, took, token, shape="clickhouse", code=code)
    sli_history_verify(ch_b, ORG)
    a.refuses()

    stage("Postgres beside the same ClickHouse (the switch)")
    pg_1 = stores.postgres("1", PG_OLD)
    b_pg = Deployment.clickhouse("b-pg", work, ch_b, pg_1)
    b_pg.env["LOOM_SQL_SURFACE_PG_HOST"] = stores.sql_surface_host("1")
    took = move(b, b_pg, secrets={"LOOM_MOVE_PG_DSN": pg_1})
    _check(b_pg, exp, bulk, ch_b, took, token, shape="clickhouse+postgres", code=code)

    stage("ClickHouse and Postgres to another pair, a newer Postgres major")
    ch_c, pg_2 = stores.clickhouse("c"), stores.postgres("2", PG_NEW)
    c = Deployment.clickhouse("c", work, ch_c, pg_2)
    c.env["LOOM_SQL_SURFACE_PG_HOST"] = stores.sql_surface_host("2")
    took = move(
        b_pg,
        c,
        "--to-clickhouse",
        f"http://loom@127.0.0.1:{ch_c}/loom",
        secrets={**secrets, "LOOM_MOVE_PG_DSN": pg_2},
    )
    _check(c, exp, bulk, ch_c, took, token, shape="clickhouse+postgres", code=code)
    sli_history_verify(ch_c, ORG)
    b_pg.refuses()


def _check(
    d: Deployment,
    exp: Path,
    bulk: dict[str, Any],
    ch_port: int,
    took: float,
    token: str,
    *,
    shape: str,
    secret: str = JWT_SECRET,
    code: dict[str, Any] | None = None,
) -> None:
    print(f"moved in {took:.0f} s")
    d.serve()
    try:
        scenario("verify", d.url, token, "--expect", str(exp))
        bulk_verify(d.url, token, ch_port, bulk)
        verify_code(d.url, token, code or {})
        status_verify(d, shape, mint(secret, platform=True))
    finally:
        d.stop()


def status_verify(d: Deployment, shape: str, platform_token: str) -> None:
    """The target names its shape and the move that made it, over the API and the CLI."""
    answers = {
        "deployment.status": _call(d.url, platform_token, "deployment.status", {}),
        "loom deployment status": json.loads(d.loom("deployment", "status", "--json")),
    }
    for where, got in answers.items():
        if got["shape"] != shape:
            raise GateFailed(f"{where}: shape {got['shape']}, the move made {shape}")
        if not any(m["role"] == "target" and m["state"] == "moved" for m in got["moves"]):
            raise GateFailed(f"{where}: no completed move into these stores: {got['moves']}")
        if CH_PASSWORD in json.dumps(got):
            raise GateFailed(f"{where} names a password")
    print(f"✓ deployment.status and loom deployment status: {shape}, the move recorded")


def lite(stores: Stores, work: Path) -> None:
    stage("Loom Lite to ClickHouse and Postgres in one command (loom lite --move)")
    path = work / "lite"
    path.mkdir()
    l_env = _base_env("lite")
    l_env.update(LOOM_STORAGE="chdb", LOOM_CHDB_PATH=str(path))
    src = Deployment("lite", work, l_env)
    src.serve(lite_path=path)
    exp = work / "exp-l.json"
    try:
        # Lite signs its one user in without a token, in its own org.
        seed(src.url, None, "--org", "dev", "--tag", "l", out=exp)
    finally:
        src.stop()
    # Lite's store opens in one process: the index runs while no server holds it.
    code = seed_code(src, "dev", work)
    ch, pg = stores.clickhouse("lite"), stores.postgres("lite", PG_OLD)
    url = f"http://loom@127.0.0.1:{ch}/loom"
    host = stores.sql_surface_host("lite")
    secrets = {
        "LOOM_MOVE_CH_PASSWORD": CH_PASSWORD,
        "LOOM_MOVE_PG_DSN": pg,
        "LOOM_SQL_SURFACE_PG_HOST": host,
    }
    # Without Lite's key the move would run under another root: it points at `loom lite`.
    try:
        src.loom("deployment", "move", "--to-clickhouse", url, extra=secrets)
    except GateFailed as e:
        if "loom lite --move" not in str(e):
            raise
        print("✓ a move of Lite without its key refuses, and names `loom lite --move`")
    else:
        raise GateFailed("a move of Lite without Lite's key ran")
    started = time.monotonic()
    lite_move = ("lite", "--move", "--path", str(path), "--to-clickhouse", url)
    print(src.loom(*lite_move, extra=secrets)[-1500:])  # the plan
    applied = src.loom(*lite_move, "--apply", extra=secrets)
    print(applied[-2500:])
    check_sql_surface(applied)
    if "LOOM_SEALING_SECRET=<the same value as LOOM_JWT_SECRET" not in applied:
        raise GateFailed("the Lite move's settings do not name the root Lite sealed under")
    took = time.monotonic() - started
    dst = Deployment.clickhouse("lite-target", work, ch, pg)
    dst.env["LOOM_SQL_SURFACE_PG_HOST"] = host
    # Lite with auth off sealed its saved credentials under its root secret: the moved
    # deployment keeps that as its sealing root, as the move's settings say, and turns auth
    # on under a root secret of its own, recorded and published as a new root is.
    dst.env["LOOM_SEALING_SECRET"] = (path / "loom.key").read_text().strip()
    dst.loom("signing-key", "record-root")
    dst.loom("deployment", "publish", "--yes")
    _check(dst, exp, {}, ch, took, _lite_token(dst), shape="clickhouse+postgres", code=code)
    dst.stop()
    # The moved directory refuses to serve and names its release on that directory; once
    # released it serves again, every item as it was (the target thrown away, say).
    before = src.log.stat().st_size
    try:
        src.serve(lite_path=path)
    except GateFailed:
        said = src.log.read_text(errors="replace")[before:]
        if lite_release(str(path)) not in said:
            raise GateFailed(
                f"the moved Lite directory exited, not naming its release:\n{said[-3000:]}"
            ) from None
        print("✓ the moved Lite directory refuses to serve, naming its release on that directory")
    else:
        src.stop()
        raise GateFailed("the moved Lite directory served")
    print(src.loom("lite", "--move", "--release-source", "--path", str(path))[-500:])
    src.serve(lite_path=path)
    try:
        scenario("verify", src.url, "", "--expect", str(exp))
    finally:
        src.stop()
    print("✓ released, the Lite directory serves every item again")


def _lite_token(d: Deployment) -> str:
    raw = (
        d.loom(
            "mint-token",
            "--subject",
            "owner",
            "--org",
            "dev",
            "--namespaces",
            "*",
            "--roles",
            "admin",
        )
        .strip()
        .splitlines()[-1]
    )
    return raw.strip()


CENTRAL_SECRET = "central-root-secret-0123456789abcdef"


def consolidate(stores: Stores, work: Path, base: str) -> None:
    """Two team deployments absorbed into a central one that serves an org of its own:
    one by a pass while it serves and a last one once it stopped, the other, which holds
    two orgs, one org at a time, serving its other org in between. On a release base,
    the second team upgrades in place before it is absorbed, and is refused until then
    when this build carries a migration the release lacks. A third merges by its
    address under another name. Every deployment keeps its originals in a bucket of its
    own or under a prefix of its own in the central one's: the absorbed ones are copied
    into the central deployment's, so they read back once the teams' objects are gone.
    Every org then reads back on the central deployment, unrestarted: the absorbed ones
    whole, history and code index included. The teams' deployments refuse to boot, and
    the first, released, refuses its absorbed org."""
    stage("Two team deployments into a central one (loom instance absorb)")
    s3 = stores.s3()
    central_ch = stores.clickhouse("central")
    central = Deployment.clickhouse("central", work, central_ch)
    central.use_roots(CENTRAL_SECRET)
    central.env["LOOM_INSTANCE_TRANSFER_INTERVAL_SECONDS"] = "2"
    central.use_bucket(s3, "central", "loom/originals")
    central.serve()
    own = work / "exp-central.json"
    seed(
        central.url,
        lambda: mint(CENTRAL_SECRET),
        "--org",
        ORG,
        "--tag",
        "c",
        out=own,
        require_label=True,
    )
    tree = ROOT if base == "current" else base_build(work, base)
    # Each team's originals: a bucket of its own, or a prefix of the central one's bucket
    # that shares no key with the central deployment's.
    buckets = {"globex": ("team-globex", "loom/originals"), "initech": ("central", "teams/initech")}
    codes: dict[str, dict[str, Any]] = {}
    expected: dict[str, Path] = {}
    pw = {"LOOM_ABSORB_CH_PASSWORD": CH_PASSWORD}
    # The central team already holds this exact key with two revisions.
    later = {"org": "globex", "namespace": "team", "agent": "agent-c", "memory_key": "fact-c-0"}
    hooli = work / "exp-h.json"
    # Retire each source before starting the next. The central server stays up for all
    # three transfers and must serve every org after its source stores are gone.
    for org, tag in (("globex", "g"), ("initech", "i")):
        on_base = org == "initech" and base != "current"
        # The first team calls its org what the central deployment calls its own.
        source_org = ORG if org == "globex" else org
        with stores.source() as source:
            ch = source.clickhouse(org, release_clickhouse(base) if on_base else CH_IMAGE)
            d = Deployment.clickhouse(org, work, ch)
            secret = f"{org}-root-secret-0123456789abcdef"
            d.use_roots(secret)
            d.use_bucket(s3, *buckets[org])
            d.serve(tree if on_base else ROOT)
            exp = work / f"exp-{tag}.json"
            seed(
                d.url,
                functools.partial(mint, secret, org=source_org),
                "--org",
                source_org,
                "--tag",
                tag,
                out=exp,
                require_label=not on_base,
            )
            code = seed_code(d, source_org, work, tree if on_base else ROOT)
            codes[org] = {**code, "org": org, "source_org": source_org}
            expected[org] = exp
            sli_history_seed(ch, source_org)
            url = f"http://loom@127.0.0.1:{ch}/loom"
            key_file = work / f"{org}.key"
            key_file.write_text(sealing_root(secret))
            absorb = [
                "instance",
                "absorb",
                "--from-clickhouse",
                url,
                "--source-secret-file",
                str(key_file),
            ]
            if on_base:
                d.stop()
                refused_behind(
                    d,
                    base,
                    functools.partial(central.loom, *absorb, extra=pw),
                    SOURCE_OLDER,
                    f"an absorb of a deployment on {base}",
                )
                upgrade_in_place(d, base)
                upgraded = mint(secret, org=org)
                scenario("verify", d.url, upgraded, "--expect", str(exp))
                verify_code(d.url, upgraded, codes[org])
            if org == "initech":
                # A second org on initech's deployment: absorbed after initech, by a run of its own.
                seed(
                    d.url,
                    functools.partial(mint, secret, org="hooli"),
                    "--org",
                    "hooli",
                    "--tag",
                    "h",
                    out=hooli,
                    require_label=True,
                )
                sli_history_seed(ch, "hooli")
            started = time.monotonic()
            selected = [*absorb, "--org", source_org]
            if org == "globex":
                selected += ["--as-org", org]
                print(central.loom(*selected, "--live", extra=pw)[-1500:])
                print(central.loom(*selected, "--live", "--apply", extra=pw)[-1500:])
                refused(
                    functools.partial(
                        central.loom, *absorb, "--org", source_org, "--live", extra=pw
                    ),
                    f"--org {source_org} --as-org {org}",
                    "a retry that omitted the rename",
                )
                # Written after the pass: the last pass brings what changed since. A fresh
                # token has read nothing, so the write declares content from outside Loom.
                late = {**later, "org": source_org, "value": "landed late", "labels": []}
                _call(d.url, mint(secret, org=source_org), "memory.set", late)
            d.stop()
            print(central.loom(*selected, "--apply", extra=pw)[-2500:])
            print(f"absorbed {org} in {time.monotonic() - started:.0f} s")
            if org == "initech":
                _partly_absorbed(d, secret, hooli)
                again = central.loom(*absorb, "--org", org, "--apply", extra=pw)
                if "absorbed here already" not in again:
                    raise GateFailed(f"a rerun after the cutover did not stop: {again[-800:]}")
                d.stop()
                # The last org by the central deployment's servers (`instance.absorb`), as the
                # dashboard runs it: the source, left with no org, refuses to boot.
                hooli_body = {"from_clickhouse": url, "clickhouse_password": CH_PASSWORD}
                _absorb_api(
                    central,
                    {**hooli_body, "source_secret": sealing_root(secret)},
                    orgs=["hooli"],
                    apply=True,
                )
            d.refuses("were absorbed into")
            if org == "globex":
                _released_absorbed(d, secret)
    with stores.source() as source:
        massive = _merge_one(central, source, work)
    # The teams take their buckets away: the central deployment reads its own copies.
    for org in ("globex", "initech", "hooli"):
        if not objects_under(s3, "central", f"loom/originals/{org}/"):
            raise GateFailed(f"no original of {org} was copied into the central bucket")
    for org, (bucket, prefix) in buckets.items():
        print(f"dropped {drop_objects(s3, bucket, prefix)} objects of {org}'s deployment")

    def verify_central() -> None:
        scenario(
            "verify",
            central.url,
            mint(CENTRAL_SECRET, org="massive-dynamic"),
            "--expect",
            str(massive),
            "--rename",
            "massive=massive-dynamic",
            "--merged",
        )
        scenario("verify", central.url, mint(CENTRAL_SECRET), "--expect", str(own))
        _verify_merged_history(central)
        for org, exp in expected.items():
            token = mint(CENTRAL_SECRET, org=org)
            rename = ["--rename", f"{ORG}={org}"] if org == "globex" else []
            scenario("verify", central.url, token, "--expect", str(exp), *rename)
            verify_code(central.url, token, codes[org])
        scenario("verify", central.url, mint(CENTRAL_SECRET, org="hooli"), "--expect", str(hooli))
        got = _call(central.url, mint(CENTRAL_SECRET, org="globex"), "memory.get", later)
        if "landed late" not in json.dumps(got):
            raise GateFailed(f"the write after the live pass did not land: {got}")
        print("✓ the late write landed under its new org and the central key kept its history")
        for org in ("globex", "initech", "hooli"):
            sli_history_verify(central_ch, org)

    try:
        # The running server picks up the landed orgs. A fresh process must read them
        # from the central stores alone.
        verify_central()
        central.stop()
        central.serve()
        verify_central()
        # An empty journal also exports successfully. Check that the new deployment
        # actually signed records and can verify them from its bucket.
        with tempfile.TemporaryDirectory(dir=work) as journal:
            print(central.loom("governance-journal", "export", "--out", journal))
            if not any((Path(journal) / "seq").iterdir()):
                raise GateFailed("the central governance journal has no signed records")
    finally:
        central.stop()


def consolidate_postgres(stores: Stores, work: Path, base: str) -> None:
    """A team deployment on ClickHouse and Postgres, started on the base release, absorbed
    into a central one of that shape: refused until it is upgraded in place when this build
    carries a ClickHouse or Postgres migration the base lacks, then a pass while it serves
    and, once its queues to its ClickHouse drained and it stopped, the last one. Its
    originals, in a bucket of its own, are copied into the central deployment's. The
    central deployment serves the org at once, unrestarted, code index included."""
    stage(f"A team on ClickHouse and Postgres, from {base}, into a central one of that shape")
    s3 = stores.s3()
    central_ch = stores.clickhouse("central-pg")
    central = Deployment.clickhouse(
        "central-pg", work, central_ch, stores.postgres("central", PG_OLD)
    )
    central.use_roots(CENTRAL_SECRET)
    central.env["LOOM_INSTANCE_TRANSFER_INTERVAL_SECONDS"] = "2"
    central.use_bucket(s3, "central-pg", "loom/originals")
    central.serve()
    own = work / "exp-central-pg.json"
    seed(
        central.url,
        lambda: mint(CENTRAL_SECRET),
        "--org",
        ORG,
        "--tag",
        "c",
        out=own,
        require_label=True,
    )
    tree = base_build(work, base)
    ch = stores.clickhouse("umbrella", release_clickhouse(base))
    team_pg = stores.postgres("umbrella", PG_OLD)
    team = Deployment.clickhouse("umbrella", work, ch, team_pg)
    secret = "umbrella-root-secret-0123456789abcdef"
    team.use_roots(secret)
    team.use_bucket(s3, "team-umbrella", "loom/originals")
    team.serve(tree)
    exp = work / "exp-u.json"
    token = mint(secret, org="umbrella")
    seed(team.url, lambda: mint(secret, org="umbrella"), "--org", "umbrella", "--tag", "u", out=exp)
    code = seed_code(team, "umbrella", work, tree)
    # Parked by the base release: a ClickHouse row from a release that kept offloads there
    # alone, which this build's first boot heads in Postgres and the absorb's ClickHouse
    # passes copy, or from one that heads them in Postgres, an object in the team's bucket.
    _park(team.url, token, BY_BASE)
    team.stop()
    sli_history_seed(ch, "umbrella")
    # By the central deployment's servers (`instance.absorb`), as the dashboard runs it; the
    # Postgres DSN carries its password, which the transfer keeps sealed.
    body = {
        "from_clickhouse": f"http://loom@127.0.0.1:{ch}/loom",
        "clickhouse_password": CH_PASSWORD,
        "from_postgres": team_pg,
        "source_secret": sealing_root(secret),
    }
    refused_behind(
        team,
        base,
        lambda: _absorb_api(central, body),
        SOURCE_OLDER,
        f"an absorb of a deployment on {base}",
    )
    no_pg = {k: v for k, v in body.items() if k != "from_postgres"}
    refused(
        lambda: _absorb_api(central, no_pg),
        "name the source's Postgres",
        "an absorb into ClickHouse and Postgres that names no source Postgres",
    )
    # The team upgrades in place, on its type: this build migrates its ClickHouse and its
    # Postgres at boot, and serves what the base release wrote.
    upgrade_in_place(team, base)
    scenario("verify", team.url, token, "--expect", str(exp))
    verify_code(team.url, token, code)
    # The absorb into ClickHouse and Postgres carries a derived shadow.
    derive(team.url, mint(secret, org="umbrella"), exp)
    # Parked by this build as an object in the team's bucket, beside its originals: one
    # more object there, whatever the base parked.
    held = len(objects_under(s3, "team-umbrella", OFFLOADS_OF_UMBRELLA))
    _park(team.url, token, BY_THIS)
    if len(objects_under(s3, "team-umbrella", OFFLOADS_OF_UMBRELLA)) != held + 1:
        raise GateFailed("the team parked its context offload somewhere other than its bucket")
    started = time.monotonic()
    _absorb_api(central, body, live=True, apply=True)
    later = {"org": "umbrella", "namespace": "team", "agent": "agent-u", "memory_key": "after-live"}
    # A fresh token: the one above read both namespaces, which would label this write. One
    # that has read nothing declares content from outside Loom.
    late = {**later, "value": "landed late", "labels": []}
    _call(team.url, mint(secret, org="umbrella"), "memory.set", late)
    # The operator's wait: the source's queues to its ClickHouse empty before it stops.
    # Each check is a dry run, and one that fails ends the gate with its report.
    deadline = time.monotonic() + 600
    while owed := _absorb_api(central, body, live=True)["result"]["owed"]:
        if time.monotonic() > deadline:
            raise GateFailed(f"the source's queues to its ClickHouse did not drain: {owed}")
        time.sleep(2)
    team.stop()
    _absorb_api(central, body, apply=True)
    print(f"absorbed umbrella in {time.monotonic() - started:.0f} s")
    if not objects_under(s3, "central-pg", "loom/originals/umbrella/"):
        raise GateFailed("no original of umbrella was copied into the central bucket")
    if not objects_under(s3, "central-pg", OFFLOADS_OF_UMBRELLA):
        raise GateFailed("umbrella's context offload was not copied into the central bucket")
    removed = drop_objects(s3, "team-umbrella", "loom/originals")
    removed += drop_objects(s3, "team-umbrella", OFFLOADS_OF_UMBRELLA)
    print(f"dropped {removed} objects of umbrella's deployment")
    try:
        for key in (BY_BASE, BY_THIS):
            got = _call(
                central.url,
                mint(CENTRAL_SECRET, org="umbrella"),
                "context.fetch",
                {**PARKED, "blob_key": key, "limit": 64_000},
            )
            if got.get("content") != _parked(key):
                raise GateFailed(f"the context offload {key} does not fetch whole: {got}")
        print("✓ both context offloads fetch whole from the central deployment")
        scenario("verify", central.url, mint(CENTRAL_SECRET), "--expect", str(own))
        central_token = mint(CENTRAL_SECRET, org="umbrella")
        scenario("verify", central.url, central_token, "--expect", str(exp))
        verify_code(central.url, central_token, code)
        got = _call(central.url, central_token, "memory.get", later)
        if "landed late" not in json.dumps(got):
            raise GateFailed(f"the write after the live pass did not land: {got}")
        print("✓ the unrestarted central deployment serves the absorbed org, history included")
        sli_history_verify(central_ch, "umbrella")
    finally:
        central.stop()
    team.refuses("were absorbed into")


# The context offloads of the consolidate-pg stage, and where the team's objects of them sit.
PARKED = {"org": "umbrella", "namespace": "team", "agent": "agent-u"}
BY_BASE, BY_THIS = "parked-by-the-base", "parked-by-this-build"
OFFLOADS_OF_UMBRELLA = "loom/originals-offloads/umbrella/"


def _parked(key: str) -> str:
    return "\n".join(f"line {i} of the tool output {key}" for i in range(200))


def _park(url: str, token: str, key: str) -> None:
    _call(url, token, "context.offload", {**PARKED, "blob_key": key, "content": _parked(key)})


def _absorb_api(central: Deployment, body: dict[str, Any], **flags: Any) -> dict[str, Any]:
    """`instance.absorb` on the central deployment's servers, followed to its end: the
    transfer, which shows its report and names no credential, and, from a last pass (`apply`
    without `live`), that the orgs landed."""
    from scripts.gates.deployment_scenario import Api, ApiError

    admin = mint(central.env["LOOM_JWT_SECRET"], platform=True)
    t = _call(central.url, admin, "instance.absorb", {**body, **flags})
    api = Api(central.url, admin)
    deadline = time.monotonic() + 900
    while t["status"] in ("queued", "running"):
        if time.monotonic() > deadline:
            raise GateFailed(f"instance.absorb {flags} did not end: {t['status']}")
        time.sleep(2)
        try:
            t = api.retry("instance.transfer.get", {"transfer_id": t["id"]}, tries=4, wait=5)
        except ApiError as e:
            raise GateFailed(str(e)) from e
    report = "\n".join(t["result"].get("lines", []))
    if t["status"] != "done":
        raise GateFailed(f"instance.absorb {flags}: {t['status']}: {t['error']}\n{report[-2500:]}")
    named = json.dumps(t)
    if any(s and s in named for s in (CH_PASSWORD, body.get("source_secret"))):
        raise GateFailed(f"the absorb's transfer names a credential: {named[:400]}")
    print(f"instance.absorb {flags}:\n{report[-2500:]}")
    if flags.get("apply") and not flags.get("live") and not t["result"]["landed"]:
        raise GateFailed(f"the last pass did not land the orgs: {t['result']}")
    return t


def _merge_one(central: Deployment, stores: Stores, work: Path) -> Path:
    """A third team merged in by its address while it serves, under another org name: the
    plan first, then the plan reviewed (`loom instance merge`). What it seeded, to verify."""
    target = {"org": ORG, "namespace": "team-west"}
    _call(
        central.url,
        mint(CENTRAL_SECRET),
        "namespace.register",
        {**target, "owner_email": "", "conversation_logging_enabled": True},
    )
    _call(
        central.url,
        mint(CENTRAL_SECRET),
        "memory.set",
        {
            **target,
            "agent": "agent-m",
            "memory_key": "fact-m-0",
            "value": "Central team value",
            "labels": [],
        },
    )
    team = Deployment.clickhouse("massive", work, stores.clickhouse("massive"))
    secret = "massive-root-secret-0123456789abcdef"
    team.use_roots(secret)
    team.serve()
    exp = work / "exp-m.json"
    seed(
        team.url,
        lambda: mint(secret, org="massive"),
        "--org",
        "massive",
        "--tag",
        "m",
        out=exp,
        label=False,
    )
    token_file = work / "massive.token"
    token_file.write_text(mint(secret, platform=True))
    # The subjects that hold grants but no account in the bundle, which the plan asks the
    # operator about: nobody here is them, so their grants stay behind.
    map_file = work / "massive-map.yaml"
    map_file.write_text("subjects:\n  massive/viewer-m: drop\n  massive/moves-gate: drop\n")
    merge = [
        "instance",
        "merge",
        "--from",
        team.url,
        "--from-token-file",
        str(token_file),
        "--org",
        "massive=massive-dynamic",
        "--map",
        str(map_file),
        "--work",
        str(work / "merge-massive"),
    ]
    planned = central.loom(*merge)
    print(planned[-1500:])
    digest = re.search(r"^plan (\S+)$", planned, re.M)
    if digest is None:
        raise GateFailed(f"the merge's dry run named no plan: {planned[-800:]}")
    print(central.loom(*merge, "--apply", "--expect-plan", digest.group(1))[-1500:])
    if (work / "merge-massive").exists():
        raise GateFailed("the merge left its work directory behind after it applied")
    _seed_owned_activity(team, "massive")
    team.stop()
    _merge_with_history(central, team, work, "massive")
    return exp


def _seed_owned_activity(team: Deployment, org: str) -> None:
    """The transfer must preserve a saved turn and stop a second worker taking a claim."""
    base = {"org": org, "namespace": "team", "agent": "agent-m"}
    token = mint(team.env["LOOM_JWT_SECRET"], org=org)
    _call(
        team.url,
        token,
        "conversation.save_message",
        {
            **base,
            "conversation_id": "thread-m",
            "message_id": "saved-turn",
            "user_id": "reader",
            "role": "user",
            "content": "Saved by the incoming team",
        },
    )
    _call(
        team.url,
        token,
        "task.create",
        {**base, "inbox": "inbox-m-team", "kind": "todo", "title": "Work in progress"},
    )
    task_id = ch_sql(
        int(team.env["LOOM_CH_PORT"]),
        f"SELECT task_id FROM loom.tasks FINAL WHERE org = '{org}' "
        "AND namespace = 'team' AND title = 'Work in progress'",
    )
    _call(team.url, token, "task.claim", {**base, "task_id": task_id, "lease_seconds": 3600})


def _history_map(org: str) -> str:
    from scripts.gates.deployment_scenario import vol_user

    # The fixture uses one issuer for both installations. Each volume user keeps its id.
    kept = "".join(f"  {org}/user:{vol_user('m', u)}: keep\n" for u in range(VOLUME["users"]))
    return (
        f"namespaces:\n  {org}/team: {{merge: team-west}}\n"
        f"subjects:\n  {org}/viewer-m: drop\n  {org}/moves-gate: drop\n"
        f"  {org}/user:reader: 'user:reader-west'\n{kept}"
    )


def _merge_with_history(central: Deployment, team: Deployment, work: Path, org: str) -> None:
    """Bring a namespace into an org that already holds the source namespace's name."""
    bundle = work / "history-bundle"
    team.loom(
        "instance",
        "export",
        "--org",
        org,
        "--namespace",
        "team",
        "--with-memory-history",
        "--with-activity",
        "--out",
        str(bundle),
    )
    mapping = work / "history-map.yaml"
    mapping.write_text(_history_map(org))
    merge = [
        "instance",
        "merge",
        "--from-bundle",
        str(bundle),
        "--org",
        f"{org}={ORG}",
        "--map",
        str(mapping),
        "--work",
        str(work / "history-merge"),
    ]
    planned = central.loom(*merge)
    digest = re.search(r"^plan (\S+)$", planned, re.M)
    if digest is None:
        raise GateFailed(f"the history import named no plan: {planned[-800:]}")
    receipt = central.loom(*merge, "--apply", "--expect-plan", digest.group(1))
    for section, n in (("turns_imported", 3), ("tasks_created", 1), ("tasks_for_review", 1)):
        if not re.search(rf'"{section}":\s*{n}\b', receipt):
            raise GateFailed(f"missing imported activity {section}: {receipt[-1600:]}")
    print(receipt[-1500:])


def _verify_merged_history(central: Deployment) -> None:
    history = _call(
        central.url,
        mint(CENTRAL_SECRET),
        "memory.history",
        {"org": ORG, "namespace": "team-west", "agent": "agent-m", "memory_key": "fact-m-0"},
    )
    if not all(f"revision {n}" in json.dumps(history) for n in (1, 2)):
        raise GateFailed(f"the namespace merge lost a memory revision: {history}")
    if not history.get("rows") or history["rows"][0]["value"] != "Central team value":
        raise GateFailed("memory.history lost the current destination value")
    current = _call(
        central.url,
        mint(CENTRAL_SECRET),
        "memory.get",
        {"org": ORG, "namespace": "team-west", "agent": "agent-m", "memory_key": "fact-m-0"},
    )
    if "Central team value" not in json.dumps(current):
        raise GateFailed("a source revision replaced the current destination value")
    print("✓ the current value and both histories survived the merge")
    _verify_merged_activity(central)


def _verify_merged_activity(central: Deployment) -> None:
    """Find the ids assigned by the importer and read the work as the destination."""
    port = int(central.env["LOOM_CH_PORT"])
    scope = f"WHERE org = '{ORG}' AND namespace = 'team-west'"
    thread = ch_sql(port, f"SELECT DISTINCT thread_id FROM loom.conversations {scope}")
    task = ch_sql(
        port,
        f"SELECT task_id FROM loom.tasks FINAL {scope} AND from_subject = '' AND status = 'todo'",
    )
    if not thread or not task or "\n" in thread + task:
        raise GateFailed("the activity merge must land one thread and one unclaimed task")
    base = {"org": ORG, "namespace": "team-west", "agent": "agent-m"}
    turns = _call(
        central.url,
        mint(CENTRAL_SECRET),
        "conversation.get",
        {**base, "thread_id": thread, "include_messages": True},
    )
    todo = _call(central.url, mint(CENTRAL_SECRET), "task.get", {**base, "task_id": task})
    if not all(text in json.dumps(turns) for text in ("hello m", "reply cvmx")):
        raise GateFailed("the merged thread lost a message")
    if "scenario task m" not in json.dumps(todo):
        raise GateFailed("the merged task is unreadable")
    _verify_owned_activity(port, "team-west")
    print("✓ the merged turns and task read back on the destination")


def _verify_owned_activity(port: int, namespace: str) -> None:
    scope = f"WHERE org = '{ORG}' AND namespace = '{namespace}'"
    saved = ch_sql(
        port,
        f"SELECT user_id FROM loom.conversations {scope} AND msg_id = 'saved-turn' "
        "AND is_saved AND isNotNull(saved_at)",
    )
    if saved != "reader-west":
        raise GateFailed("the saved turn did not follow its owner")
    review = ch_sql(
        port,
        f"SELECT status FROM loom.tasks FINAL {scope} AND title = 'Work in progress' "
        "AND empty(owner) AND lease_until IS NULL AND fence = 0 AND attempt = 0",
    )
    if review != "triage":
        raise GateFailed("the transferred claim must wait for the new owner to accept it")


def _released_absorbed(d: Deployment, secret: str) -> None:
    """A source released after an absorb took its only org: it serves again, but its own
    directory still holds that org suspended, so it refuses it while the central
    deployment serves it."""
    said = d.loom("deployment", "move", "--release-source")
    if "suspended here" not in said:
        raise GateFailed(f"the release did not say the absorbed org stays suspended: {said}")
    d.serve()
    try:
        r = httpx.post(
            f"{d.url}/v1/memory.list",
            json={"org": ORG, "namespace": "team", "agent": "agent-g", "limit": 1},
            timeout=60,
            headers={"Authorization": f"Bearer {mint(secret, org=ORG)}"},
        )
    finally:
        d.stop()
    if r.status_code != 403 or "ORG_SUSPENDED" not in r.text:
        raise GateFailed(
            f"a released source served the org absorbed: {r.status_code} {r.text[:300]}"
        )
    print("✓ a released source serves again and refuses the org absorbed from it")


def _partly_absorbed(d: Deployment, secret: str, kept: Path) -> None:
    """The source of an absorb that left an org behind: it serves that org whole, and
    refuses the org it gave away, which its own directory now holds suspended."""
    d.serve()
    scenario("verify", d.url, mint(secret, org="hooli"), "--expect", str(kept))
    r = httpx.post(
        f"{d.url}/v1/memory.list",
        json={"org": "initech", "namespace": "team", "agent": "agent-i", "limit": 1},
        timeout=60,
        headers={"Authorization": f"Bearer {mint(secret, org='initech')}"},
    )
    if r.status_code != 403 or "ORG_SUSPENDED" not in r.text:
        raise GateFailed(f"the source served the org it gave away: {r.status_code} {r.text[:300]}")
    print("✓ the source serves the org it kept and refuses the one absorbed")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument(
        "--base",
        help="seed release, or current with --stage consolidate (default: newest release)",
    )
    p.add_argument(
        "--bulk", type=int, default=0, help="agent events to add, and memories up to 3000"
    )
    p.add_argument(
        "--stage",
        action="append",
        choices=["all", "ladder", "lite", "consolidate", "consolidate-pg"],
        help="the upgrade and the server moves (ladder), Loom Lite's move (lite), team "
        "deployments absorbed into a central one (consolidate), the same on ClickHouse and "
        "Postgres (consolidate-pg), or all of them (the default); repeat to run several",
    )
    p.add_argument("--work", help="the directory for logs and data (default: a new one)")
    p.add_argument("--keep", action="store_true", help="leave the containers running")
    p.add_argument(
        "--require",
        action="store_true",
        help="fail rather than skip without Docker",
    )
    for name, value in VOLUME.items():
        p.add_argument(f"--{name}", type=int, default=value, help=f"volume (default {value})")
    p.add_argument(
        "--code-files",
        type=int,
        default=CODE["files"],
        help=f"files of each indexed repository (default {CODE['files']})",
    )
    args = p.parse_args(argv)
    stages = set(args.stage or ["all"])
    if args.base == "current" and stages != {"consolidate"}:
        p.error("--base current needs --stage consolidate alone")
    VOLUME.update(users=args.users, memories=args.memories, documents=args.documents)
    CODE["files"] = args.code_files
    if subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
        print(
            "deployment-moves gate " + ("cannot run" if args.require else "skipped") + ": no Docker"
        )
        return 1 if args.require else 0
    base = args.base or latest_release()
    stores = Stores(args.keep)
    work = Path(args.work) if args.work else Path(tempfile.mkdtemp(prefix="loom-moves-"))
    work.mkdir(parents=True, exist_ok=True)
    head = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True)
    print(f"deployment-moves gate at {head.stdout.decode().strip() or 'an unknown commit'}")
    started = time.monotonic()
    try:
        if stages & {"all", "ladder"}:
            ladder(stores, work, base, args.bulk)
        if stages & {"all", "lite"}:
            lite(stores, work)
        if stages & {"all", "consolidate"}:
            consolidate(stores, work, base)
        if stages & {"all", "consolidate-pg"}:
            consolidate_postgres(stores, work, base)
    except GateFailed as e:
        print(f"\n✗ {e}\nlogs: {work}")
        return 1
    finally:
        Deployment.stop_all()
        stores.close()
    ran = ", ".join(args.stage or ["all"])
    print(f"\n✓ stages {ran} passed in {time.monotonic() - started:.0f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
