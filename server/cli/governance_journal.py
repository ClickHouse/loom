"""`loom governance-journal export --out DIR`: the governance journal as files a standard
signed-note verifier reads, so a third party checks the chain offline: each record's note
at `DIR/seq/<n>`, and each audit key of the key history at `DIR/keys/<kid>.vkey` in the
verifier key format (`<name>+<hash>+<key>`). The chain is verified from record 1 first;
a journal that does not verify is not exported."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from server.cli._ch import reads, run_connected


def _add_governance_journal_parser(sub: Any) -> None:
    p = sub.add_parser(
        "governance-journal",
        help="Read the governance journal: the signed, append-only record of every "
        "governance change, on the document bucket or in Postgres.",
    )
    jsub = p.add_subparsers(dest="journal_cmd", required=True, metavar="COMMAND")
    export = jsub.add_parser(
        "export",
        help="Verify the journal from record 1, then write each record's signed note to "
        "`DIR/seq/<n>` and each audit key of its key history to `DIR/keys/<kid>.vkey`, for "
        "an offline check with a standard signed-note verifier.",
    )
    export.add_argument("--out", required=True, help="an empty or new directory")
    export.set_defaults(func=_cmd_export)


def _cmd_export(args: argparse.Namespace) -> int:
    out = Path(args.out)
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        print(
            f"loom governance-journal export: {out} is not an empty or new directory",
            file=sys.stderr,
        )
        return 2

    async def _go(_ch: Any) -> int:
        return await export(out)

    return run_connected(_go, org_free=reads("exports the deployment's governance journal"))


async def export(out: Path) -> int:
    """Write the journal under `out`; the exit code."""
    from server.core import audit_keys
    from server.core import governance_journal_store as journal_store

    st = journal_store.open_store(read_only=True)
    if st is None:
        print("loom governance-journal export: no governance journal store", file=sys.stderr)
        return 2
    checked = await journal_store.verify_range(st)
    if not checked.ok:
        print(
            f"loom governance-journal export: {checked.at} does not verify: "
            f"{checked.reason}; nothing was exported",
            file=sys.stderr,
        )
        return 4
    (out / "seq").mkdir(parents=True, exist_ok=True)
    (out / "keys").mkdir(exist_ok=True)
    written = 0
    # The records verified above, never one appended since.
    async for record in st.read(1, checked.last):
        (out / "seq" / f"{record.seq:020d}").write_bytes(record.note)
        written += 1
    history = await st.key_history()
    for entry in history.entries:
        vkey = audit_keys.vkey(entry.public_key)
        (out / "keys" / f"{entry.kid}.vkey").write_text(vkey + "\n")
    print(f"exported {written} records and {len(history.entries)} keys to {out}")
    return 0
