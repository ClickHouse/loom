"""The compiler tier from a build host: convert an `index.scip` into the delta
`code.scip_ingest` accepts (`write_delta_file`), and upload it in parts (`send_delta`) and
wait for its apply (`wait_for_apply`; `upload_delta` runs the two). `loom scip-upload`
runs them all.

The conversion reads the index with protobuf: `pip install 'clickhouse-loom[scip]'`.
The converter itself (`scip_to_delta.py`, with the helpers it imports and the vendored
`scip_pb2` bindings) is the one the server's compiler-tier harness runs
(`scripts/scip_harness/`), so a delta built here is the one an in-server pass builds.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from loom.scip.scip_to_delta import (
    _MAX_PART_BYTES,
    delta_version_for,
    open_stream,
    write_delta,
)

if TYPE_CHECKING:
    from loom.agent import Agent
    from loom.ops import CodeScipIngestBody, CodeScipStatusBody

__all__ = [
    "MAX_PART_BYTES",
    "PRODUCERS",
    "Upload",
    "send_delta",
    "split_parts",
    "upload_delta",
    "wait_for_apply",
    "write_delta_file",
]

# The most bytes of one part by default: the server's default cap
# (`code_scip_max_part_bytes`, 8 MiB) less the request's own fields.
MAX_PART_BYTES = _MAX_PART_BYTES
# The producers an upload names, by indexer: each advances its own tier's watermark
# (`scip-clang` the C++ one).
PRODUCERS = {
    "clang": "scip-clang",
    "typescript": "scip-typescript",
    "go": "scip-go",
    "python": "scip-python",
}
# How long `upload_delta` waits for the apply by default, and how often it asks.
WAIT_S = 600.0
POLL_S = 5.0


def write_delta_file(
    index: str | Path,
    out: str | Path,
    *,
    commit: str,
    producer: str,
    base: str = "",
    changed_files: Collection[str] | None = None,
    deleted_files: Collection[str] = (),
    source_root: str | Path | None = None,
    full: bool = False,
    path_prefix: str = "",
    exclude_generated: bool = False,
) -> dict[str, object]:
    """Convert the SCIP index at `index` into the delta JSON at `out`; the counts the
    converter reports (files, symbols, edges, skipped documents, features, sha256).

    `changed_files`: the paths of the window the index was built for (None: every
    document of the index). `deleted_files`: the paths the window deleted, whose rows
    the apply removes. `source_root`: the directory the index's document paths are
    relative to (default the index's own project root; "" reads none). `full`: the
    index covers the whole repository. `path_prefix`: the repository directory of the
    module the index was built in (one scip-go run per `go.mod`): every path of the delta
    is then repository-relative, `changed_files` and `deleted_files` are too (a path
    outside the module's directory is not the index's and is left out), and
    `source_root` names the repository checkout (ValueError without one, and for Go
    without the module's `go.mod` in it, unless the window only deletes).
    `exclude_generated`: leave out the documents whose source says they are generated (Go's
    `// Code generated … DO NOT EDIT.`, a leading `@generated`), as the entry's own
    `exclude_generated` does in the parser tier. The options map onto the converter as
    the harness's command line maps its flags (`open_stream`). A TypeScript index
    converts only when the checkout's workspace declares each package it defines files
    of exactly once, at the index's own directory; otherwise ValueError names the
    package."""
    module = path_prefix.strip("/")
    if module and (changed_files is None or changed_files):
        # the index's project root is the module's directory, not the repository's, and a
        # checkout without the module holds no package clause to name a Go symbol by
        go = producer == PRODUCERS["go"]
        if source_root is None or (
            go and not (source_root and Path(source_root, module, "go.mod").is_file())
        ):
            raise ValueError(
                "a path prefix needs the repository checkout as source_root"
                + (f" (with {module}/go.mod in it)" if go else "")
            )
    stream = open_stream(
        str(index),
        changed_files,
        deleted_files,
        commit,
        base,
        path_prefix=path_prefix,
        source_root=None if source_root is None else str(source_root),
        full=full,
        exclude_generated=exclude_generated,
        delta_version=delta_version_for(producer),
        whole_checkout=True,
    )
    with Path(out).open("w", encoding="utf-8") as fh:
        return write_delta(stream, fh)


def split_parts(data: bytes, part_bytes: int) -> list[str]:
    """`data` (UTF-8 text) as parts of at most `part_bytes` bytes each, never cut inside
    a character; one empty part for an empty delta."""
    if part_bytes < 4:
        raise ValueError("part_bytes must be at least 4: one UTF-8 character")
    parts = []
    start = 0
    while start < len(data):
        end = min(start + part_bytes, len(data))
        while end < len(data) and data[end] & 0xC0 == 0x80:  # a continuation byte
            end -= 1
        parts.append(data[start:end].decode("utf-8"))
        start = end
    return parts or [""]


@dataclass(frozen=True)
class Upload:
    """An uploaded batch: its id, how many parts it took, and its status when the wait
    ended (`applied`, `failed` with the apply's `error`, or `pending`)."""

    batch_id: str
    parts: int
    status: str
    error: str = ""


async def send_delta(
    agent: Agent,
    delta: str | Path,
    *,
    namespace: str,
    producer: str,
    commit: str,
    base: str = "",
    org: str = "",
    part_bytes: int = MAX_PART_BYTES,
    entry_lease_holder: str = "",
) -> Upload:
    """Send the delta file at `delta` to `namespace` through `code.scip_ingest`, in parts
    of at most `part_bytes` under one batch id; the batch, `pending`. `org` names another
    org than the agent's; "" sends the agent's. `entry_lease_holder`: the holder of the
    entry's lease the delta was built under (`loom code entry-lock` hands it to its
    command as LOOM_ENTRY_LEASE_HOLDER), sent on every part so that the server refuses a
    part once the lease moved. A refused part raises the server's error; sending the same
    batch again is idempotent."""
    parts = split_parts(await asyncio.to_thread(Path(delta).read_bytes), part_bytes)
    batch_id = uuid.uuid4().hex
    for seq, payload in enumerate(parts):
        part: CodeScipIngestBody = {
            "namespace": namespace,
            "batch_id": batch_id,
            "seq": seq,
            "total_parts": len(parts),
            "commit_sha": commit,
            "base_sha": base,
            "producer": producer,
            "payload": payload,
        }
        if org:  # an empty org in the body would replace the agent's
            part["org"] = org
        if entry_lease_holder:
            part["entry_lease_holder"] = entry_lease_holder
        await agent.client.code.scip_ingest(part)
    return Upload(batch_id, len(parts), "pending")


async def wait_for_apply(
    agent: Agent,
    sent: Upload,
    *,
    namespace: str,
    org: str = "",
    wait_s: float = WAIT_S,
    poll_s: float = POLL_S,
) -> Upload:
    """Ask `code.scip_status` about the batch `sent` at once and every `poll_s` seconds
    after until it is applied or failed, for at most `wait_s` seconds, a request in
    flight included (0: no request, `pending`). The apply runs on the server's
    `code_scip_apply` worker. A refused status request raises the server's error."""
    asked: CodeScipStatusBody = {"namespace": namespace, "batch_id": sent.batch_id}
    if org:
        asked["org"] = org
    deadline = time.monotonic() + wait_s
    while (left := deadline - time.monotonic()) > 0:
        try:
            status = await asyncio.wait_for(agent.client.code.scip_status(asked), left)
        except TimeoutError:
            break
        if status["status"] in ("applied", "failed"):
            return Upload(sent.batch_id, sent.parts, status["status"], status.get("error", ""))
        await asyncio.sleep(min(poll_s, max(deadline - time.monotonic(), 0.0)))
    return sent


async def upload_delta(
    agent: Agent,
    delta: str | Path,
    *,
    namespace: str,
    producer: str,
    commit: str,
    base: str = "",
    org: str = "",
    part_bytes: int = MAX_PART_BYTES,
    wait_s: float = WAIT_S,
    poll_s: float = POLL_S,
    entry_lease_holder: str = "",
) -> Upload:
    """`send_delta`, then `wait_for_apply`: the delta uploaded in parts under one batch
    id, and its status when the wait ended."""
    sent = await send_delta(
        agent,
        delta,
        namespace=namespace,
        producer=producer,
        commit=commit,
        base=base,
        org=org,
        part_bytes=part_bytes,
        entry_lease_holder=entry_lease_holder,
    )
    return await wait_for_apply(
        agent, sent, namespace=namespace, org=org, wait_s=wait_s, poll_s=poll_s
    )
