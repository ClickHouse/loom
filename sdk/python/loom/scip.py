"""Feed a code namespace's compiler tier from a build host: `convert` a finished
`index.scip` of the whole repository into a delta file, `send` a delta file in parts under
one batch, and `wait` for the server to apply it. `loom scip-upload` runs the three.

A delta file may come from anywhere: `convert`, a script of the repository's
`scripts/scip_harness`, or a tool of your own
(https://loom.clickhouse.com/docs/guides/feed-the-compiler-tier/).
"""

from __future__ import annotations

import json
import os
import runpy
import subprocess
import sys
import uuid
from asyncio import sleep, timeout
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from loom.agent import Agent
    from loom.ops import CodeScipIngestBody, CodeScipStatusOutput

__all__ = ["PART_BYTES", "PRODUCERS", "convert", "send", "wait"]

# The indexers, by the name an upload gives: each moves its own tier's watermark.
PRODUCERS = ("scip-clang", "scip-go", "scip-python", "scip-typescript")
# The most bytes of a part by default: under the server's cap (`code_scip_max_part_bytes`).
PART_BYTES = 8 * 1024 * 1024 - 4096
POLL_S = 5.0

# The harness's converter, run as the harness runs it: in the package a build made
# (sdk/python/hatch_build.py), and in a source checkout where the repository keeps it.
_PACKAGE = Path(__file__).resolve().parent
_CONVERTERS = (
    _PACKAGE / "_scip_harness" / "scip_to_delta.py",
    _PACKAGE.parent.parent.parent / "scripts" / "scip_harness" / "scip_to_delta.py",
)


def _converter() -> str:
    """The path of the converter this build of the SDK carries."""
    converter = next((path for path in _CONVERTERS if path.is_file()), None)
    if converter is None:
        raise FileNotFoundError("this build of the SDK carries no SCIP converter")
    return str(converter)


def convert(
    index: str | Path,
    out: str | Path,
    *,
    producer: str,
    commit: str,
    source_root: str | Path | None = None,
) -> None:
    """Write to `out` the delta of `index`, a SCIP index `producer` built of the whole
    repository at `commit`. `source_root`: the checkout it was built in (default: the
    directory the index names). Install the converter with `pip install 'clickhouse-loom[scip]'`.
    The converter prints its counts and warnings; subprocess.CalledProcessError when it
    fails, ValueError when the index holds no file, or no file of it kept a symbol."""
    argv = [sys.executable, _converter(), "--full", "--index", str(index)]
    argv += ["--commit", commit, "--producer", producer, "--dry-run", str(out)]
    if source_root is not None:
        argv += ["--source-root", str(source_root)]
    if producer == "scip-go":  # the Go harness's default
        argv.append("--exclude-generated")
    subprocess.run(argv, check=True)
    delta = json.loads(Path(out).read_bytes())
    files = delta["files"]
    if not files and not delta["skipped_files"]:  # an empty index would move the tier
        raise ValueError(f"no file of {index} was converted")
    if not any(file["symbols"] for file in files):  # its upload would remove every file's rows
        raise ValueError(
            f"no definition of {index} was converted: the source root must be the checkout "
            f"of {commit} the index was built in, with its package files"
        )


def _read(delta: str | Path, producer: str, commit: str) -> tuple[bytes, str, str]:
    """The delta file's bytes and the commit and base it names; ValueError when it is no
    delta, or not `producer`'s or `commit`'s."""
    if producer not in PRODUCERS:
        raise ValueError(f"unknown producer {producer}: one of {', '.join(PRODUCERS)}")
    data = Path(delta).read_bytes()
    try:
        fields = json.loads(data)
        named, base = str(fields["commit"]), str(fields.get("base", ""))
        version = int(fields.get("delta_version", 1))
        symbols = (
            s.get("scip_symbol") for f in fields.get("files", ()) for s in f.get("symbols", ())
        )
        # (scheme, package manager), the first two words of a symbol
        heads = {tuple(symbol.split(" ", 2)[:2]) for symbol in symbols if symbol}
        schemes = {head[0] for head in heads}
        schemes = {"scip-clang" if scheme == "cxx" else scheme for scheme in schemes}
    except (AttributeError, KeyError, TypeError, ValueError) as e:
        raise ValueError(f"{delta} is not a SCIP delta: {type(e).__name__}: {e}") from e
    if commit and commit != named:
        raise ValueError(f"{delta} is the delta of commit {named}, not {commit}")
    for scheme in sorted(
        schemes & set(PRODUCERS) - {producer}
    ):  # it would move the wrong watermark
        raise ValueError(f"{delta} holds {scheme} symbols, not {producer}'s")
    known = runpy.run_path(_converter())
    if version == known["JVM_DELTA_VERSION"] or any(  # one of deletions alone has no symbol
        (scheme, known["JVM_MANAGER"]) in heads for scheme in known["JVM_SCHEMES"]
    ):
        raise ValueError(f"{delta} is a JVM delta, not {producer}'s")
    return data, named, base


def _parts(data: bytes, part_bytes: int) -> list[str]:
    """`data` (UTF-8) in parts of at most `part_bytes` bytes, cut between characters."""
    if part_bytes < 4:
        raise ValueError("a part takes at least 4 bytes, one character")
    parts = []
    start = 0
    while start < len(data):
        end = min(start + part_bytes, len(data))
        while end < len(data) and data[end] & 0xC0 == 0x80:  # inside a character
            end -= 1
        parts.append(data[start:end].decode())
        start = end
    return parts


async def send(
    agent: Agent,
    delta: str | Path,
    *,
    namespace: str,
    producer: str,
    commit: str = "",
    part_bytes: int = PART_BYTES,
) -> str:
    """Upload the delta file to `namespace` through `code.scip_ingest`, in parts of at most
    `part_bytes` under one batch; the batch's id. The commit and base are the file's own;
    ValueError when it names another commit than `commit` or holds another indexer's
    symbols, or when `namespace` is blank. A refused part raises the server's error."""
    if not namespace.strip():  # the server would take its default code namespace
        raise ValueError("the namespace is empty")
    data, commit, base = _read(delta, producer, commit)
    parts = _parts(data, part_bytes)
    batch_id = uuid.uuid4().hex
    for seq, payload in enumerate(parts):
        body: CodeScipIngestBody = {
            "namespace": namespace,
            "batch_id": batch_id,
            "seq": seq,
            "total_parts": len(parts),
            "commit_sha": commit,
            "base_sha": base,
            "producer": producer,
            "payload": payload,
            # set by `loom code entry-lock`: a part is refused once its lease moved
            "entry_lease_holder": os.environ.get("LOOM_ENTRY_LEASE_HOLDER", ""),
        }
        await agent.client.code.scip_ingest(body)
    return batch_id


async def wait(
    agent: Agent, batch_id: str, *, namespace: str, seconds: float = 600.0
) -> CodeScipStatusOutput:
    """Ask `code.scip_status` until the batch is `applied` or `failed` (with its `error`),
    for at most `seconds`, a question under way included; its last answer, `pending` when
    none came in time."""
    answer: CodeScipStatusOutput = {
        "batch_id": batch_id,
        "status": "pending",
        "parts_received": 0,
        "total_parts": 0,
    }
    try:
        async with timeout(seconds) as bound:
            while True:
                answer = await agent.client.code.scip_status(
                    {"namespace": namespace, "batch_id": batch_id}
                )
                if answer["status"] != "pending":
                    break
                await sleep(POLL_S)
    except TimeoutError:
        if not bound.expired():
            raise
    return answer
