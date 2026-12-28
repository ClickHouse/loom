"""`knowledge.source.locate` against a running server. One call answers, in the order
asked, a document's stored link (`indexed`), a document on its source's exclusion list, a
document a person erasure keeps out whole with no copy left (`excluded` with `person` and
the entry), a link no form or document names (`unrecognised`), and a link two sources'
documents store (a match for each, with its source). HTTP, MCP `loom_op` and
`loom knowledge source locate --json` give the same answer. A viewer of the namespace is
refused at the role gate, and a token without the namespace is refused as for a namespace
nobody has. A source assigned to a worker subject answers links by its spec's link pattern
only once a namespace admin approved a revision that declares one and qualified.

The sources, documents, exclusion list and keep-out entry are written in this process, as
a sync and a person erasure leave them. Skips without LOOM_BASE_URL; the refusals need a
server that requires sign-in. The reads a running server cannot be made to fail are
`tests/unit/test_source_locate_handler.py`'s."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from server.transport.lean_results import lean
from tests.integration._consolidation import process_stores
from tests.integration._resources import auth_on_sync, unique_org

OP = "knowledge.source.locate"


@dataclass(frozen=True)
class Seeded:
    org: str
    namespace: str
    runbook_link: str
    runbook: str
    excluded: str
    kept: str
    entry_id: str
    nothing_link: str
    shared_link: str
    shared: tuple[str, str]

    @property
    def entries(self) -> list[str]:
        return [self.runbook_link, self.excluded, self.kept, self.nothing_link, self.shared_link]


async def _keep_out(org: str, namespace: str, address: str) -> str:
    """A person erasure's active entry in `namespace` that keeps `address` out whole, as the
    erasure writes it; the entry's id."""
    from server.erasure.app import speaker_entries
    from server.erasure.store import speaker_suppressions
    from server.knowledge.app.removal_audit import address_sha256

    erasure_id = str(uuid.uuid4())
    entry_id = speaker_entries.entry_id_of(erasure_id, namespace)
    await speaker_suppressions.insert_entry(
        org,
        namespace,
        entry_id=entry_id,
        erasure_id=erasure_id,
        reference="R-1",
        emails=[],
        slack_ids=[],
        names=[],
        title_tokens=[],
        retitled=[],
        kept_titles=[],
        selected={},
        decision_reach=[namespace],
        include_naming_decisions=False,
        retitle_later=False,
        counts={"emails": 0, "slack_user_ids": 0, "speaker_names": 0},
        added=[address_sha256(address)],
    )
    return entry_id


async def _seed(base: str) -> Seeded:
    """Two sources every reader of the namespace reads, `wiki` and `pages`: wiki's runbook
    stores its link, a page each stores one shared link, wiki's list excludes one address,
    and a person erasure's entry keeps another out whole."""
    from server.knowledge.domain.source_exclusions import Exclusion, encode
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import source_exclusions, sources
    from tests.integration._mirrored_copy import document

    tag = uuid.uuid4().hex[:8]
    org, ns = unique_org("locate"), f"locate-{tag}"
    seeded = Seeded(
        org=org,
        namespace=ns,
        runbook_link=f"https://wiki-{tag}.example.com/runbook",
        runbook=f"gdrive:runbook-{tag}",
        excluded=f"gdrive:excluded-{tag}",
        kept=f"gdrive:kept-{tag}",
        entry_id="",
        nothing_link=f"https://nothing-{tag}.example.com/page",
        shared_link=f"https://pages-{tag}.example.com/shared",
        shared=(f"gdrive:shared-a-{tag}", f"gdrive:shared-b-{tag}"),
    )
    now = datetime.now(UTC).replace(microsecond=0)
    ids = {name: str(uuid.uuid4()) for name in ("wiki", "pages")}
    async with process_stores(base):
        for name, source_id in ids.items():
            await sources.insert_source(
                KnowledgeSource(
                    org=org,
                    namespace=ns,
                    name=name,
                    kind="gdrive",
                    source_id=source_id,
                    created_at=now,
                    items=[{"type": "file", "id": f"{name}-file"}],
                    active=True,
                )
            )
        stored = [
            (seeded.runbook, "wiki", seeded.runbook_link),
            (seeded.shared[0], "wiki", seeded.shared_link),
            (seeded.shared[1], "pages", seeded.shared_link),
        ]
        for uri, name, link in stored:
            await document(
                org,
                ns,
                uri,
                f"The {name} page at {uri}.",
                title=f"Page {uri}",
                tags=(f"source:{name}",),
                metadata={"source_link": link},
            )
        await source_exclusions.write(
            org,
            ns,
            "wiki",
            source_id=ids["wiki"],
            detail=encode([Exclusion(seeded.excluded, "excluded", "Excluded page")]),
        )
        entry_id = await _keep_out(org, ns, seeded.kept)
    return replace(seeded, entry_id=entry_id)


def _admin(mint: Any, seeded: Seeded, roles: tuple[str, ...] = ("admin",)) -> str:
    return str(
        mint(
            org=seeded.org,
            namespaces=[seeded.namespace],
            roles=list(roles),
            subject=f"{roles[0]}-{seeded.namespace}",
            is_service_account=False,
            session_id=str(uuid.uuid4()),
        )
    )


def _http(base: str, token: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{base}/v1/{OP}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=60
    )


def _mcp(base: str, token: str, body: dict[str, Any]) -> dict[str, Any]:
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "loom_op", "arguments": {"op": OP, "arguments": body}},
    }
    answered = httpx.post(
        f"{base}/mcp?toolset=all",
        json=call,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        timeout=60,
    )
    assert answered.status_code == 200 and "error" not in answered.json(), answered.text[:400]
    result = answered.json()["result"]
    assert result["isError"] is False, result
    return dict(result["structuredContent"])


def _cli(base: str, token: str, seeded: Seeded, home: Path) -> Any:
    """`loom knowledge source locate ... --json` with an empty home, as a person runs it."""
    # Nothing of this process's own sign-in decides the call: the token is the flag's.
    deciding = ("LOOM_SESSION_PROTECTION", "LOOM_CLIENT_ID", "LOOM_API_KEY", "LOOM_API_KEY_FILE")
    env = {k: v for k, v in os.environ.items() if k not in deciding} | {"HOME": str(home)}
    command = [
        *(sys.executable, "-m", "server.cli", "knowledge", "source", "locate"),
        *seeded.entries,
        *("--namespace", seeded.namespace, "--org", seeded.org),
        *("--server-url", base, "--token", token, "--json"),
    ]
    done = subprocess.run(
        command, capture_output=True, stdin=subprocess.DEVNULL, env=env, timeout=180, check=False
    )
    assert done.returncode == 0, done.stderr.decode()[:400]
    return json.loads(done.stdout)


async def test_one_call_answers_every_entry_alike_over_http_mcp_and_the_cli(
    control_plane_url: str, mint_test_token: Any, tmp_path: Path
) -> None:
    """Fails when an entry is answered out of order or with another state, reason, rule,
    source or address than its stored state gives, when the kept-out document does not
    name its entry or is answered `not_seen`, when the link nothing names is answered
    anything but `unrecognised`, when the shared link does not answer each source's copy,
    or when HTTP, MCP and the CLI answer differently."""
    seeded = await _seed(control_plane_url)
    token = _admin(mint_test_token, seeded)
    body = {"org": seeded.org, "namespace": seeded.namespace, "entries": seeded.entries}

    http = _http(control_plane_url, token, body)
    assert http.status_code == 200, http.text[:400]
    answer = http.json()
    assert [e["entry"] for e in answer["entries"]] == seeded.entries
    runbook, excluded, kept, nothing, shared = answer["entries"]

    def lines(entry: dict[str, Any]) -> list[tuple[str, str, str, str, str]]:
        return [
            (m["state"], m["source"], m["address"], m["reason"], m["rule_id"])
            for m in entry["matches"]
        ]

    assert lines(runbook) == [("indexed", "wiki", seeded.runbook, "", "")]
    # Nothing but wiki's exclusion list places the address: that list names its source.
    assert lines(excluded) == [("excluded", "wiki", seeded.excluded, "excluded", "exclude_list")]
    [(state, _, address, reason, _)] = lines(kept)
    assert (state, address, reason) == ("excluded", seeded.kept, "person")
    assert [(h["entry_id"], h["whole"]) for h in kept["matches"][0]["holders"]] == [
        (seeded.entry_id, True)
    ]
    assert nothing["matches"] == [] and nothing["more"] is False
    assert nothing["unrecognised"]["state"] == "unrecognised"
    assert nothing["unrecognised"]["message"].startswith("link not recognised")
    assert nothing["unrecognised"]["kinds_not_reading"] == []
    assert lines(shared) == [
        ("indexed", "wiki", seeded.shared[0], "", ""),
        ("indexed", "pages", seeded.shared[1], "", ""),
    ]

    assert _mcp(control_plane_url, token, body) == lean(answer)  # MCP leaves out empty fields
    assert _cli(control_plane_url, token, seeded, tmp_path) == answer


async def test_only_an_admin_of_the_namespace_may_ask(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when a viewer of the namespace is answered, or when a token without the
    namespace is refused otherwise than for a namespace nobody has, but for the name and
    the request's id."""
    if not auth_on_sync(control_plane_url):
        pytest.skip("who may ask is checked only where sign-in is required")
    seeded = await _seed(control_plane_url)
    body = {"org": seeded.org, "namespace": seeded.namespace, "entries": [seeded.runbook]}

    viewer = _http(control_plane_url, _admin(mint_test_token, seeded, ("viewer",)), body)
    assert viewer.status_code == 403, viewer.text[:300]
    assert viewer.json()["detail"]["code"] == "AUTH_INSUFFICIENT"

    outsider = _admin(mint_test_token, replace(seeded, namespace=f"{seeded.namespace}-other"))
    held = _http(control_plane_url, outsider, body)
    nobodys = _http(control_plane_url, outsider, {**body, "namespace": f"{seeded.namespace}-x"})
    assert held.status_code == nobodys.status_code == 403, held.text[:300]
    assert held.json()["detail"]["code"] == nobodys.json()["detail"]["code"]
    assert held.json()["detail"]["message"].replace(seeded.namespace, "<ns>") == nobodys.json()[
        "detail"
    ]["message"].replace(f"{seeded.namespace}-x", "<ns>")
    assert seeded.runbook not in held.text


async def test_a_link_pattern_answers_once_a_namespace_admin_approved_it(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """A source assigned to a worker subject whose spec declares no link pattern stores one
    page with its link; a person erasure keeps out a page it never stored. Fails when,
    before a pattern is approved, the stored link does not answer its copy `indexed`, or a
    link to a page no copy stores, held or not, answers anything but `unrecognised` naming
    the source; when a revision that declares a pattern and qualified changes any answer
    before its approval; or when, once approved, the stored link does not still answer its
    one copy, the unheld page `not_seen` at its copy address, and the kept-out page
    `excluded` with `person`, its entry and its copy address."""
    from server.knowledge.domain.assigned_source import assigned_uri
    from tests.integration.test_source_qualification import _ended, _report
    from tests.integration.test_source_revision import (
        _ASSIGN,
        PASSED,
        PATTERN,
        REVISION,
        _assignment,
    )
    from tests.integration.test_source_worker_turn_ch import (
        DIGEST,
        HOME,
        HOST,
        _assigned,
        _claimed,
        _post,
        _upload,
        qualify_revision,
    )

    base = control_plane_url
    org, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "locate-pattern")
    admin = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    stored_link, unheld_link, kept_link = (
        PATTERN.format(id=i) for i in ("page-1", "page-9", "page-8")
    )
    # The assigned spec's first turn stores page 1 with its link and proves its words.
    turn = _claimed(base, worker, org)
    source_id = turn["source"]["source_id"]
    mine = {"org": org, "namespace": HOME, "name": "notes", "claim": turn["claim"]}
    put = _post(
        base,
        worker,
        "knowledge.source.worker.put",
        {**mine, **_upload("page-1", "The first page.", source_link=stored_link)},
    )
    assert put.status_code == 200, put.text[:300]
    stored = put.json()["source_uri"]
    assert _ended(base, worker, org, turn["claim"], qualification=_report())["qualification"] == (
        "stored"
    )
    kept = assigned_uri(source_id, "page-8")
    async with process_stores(base):
        entry_id = await _keep_out(org, HOME, kept)

    entries = [stored_link, unheld_link, kept_link]

    def answered() -> list[dict[str, Any]]:
        r = _post(base, admin, OP, {"org": org, "namespace": HOME, "entries": entries})
        assert r.status_code == 200, r.text[:300]
        return list(r.json()["entries"])

    def lines(entry: dict[str, Any]) -> list[tuple[str, str, str, str]]:
        return [(m["state"], m["source"], m["address"], m["reason"]) for m in entry["matches"]]

    before = answered()
    assert lines(before[0]) == [("indexed", "notes", stored, "")]
    for entry in before[1:]:
        assert entry["matches"] == [], entry
        assert entry["unrecognised"]["message"].startswith("link not recognised"), entry
        assert entry["unrecognised"]["sources_without_pattern"] == ["notes"], entry

    qualify_revision(
        base,
        admin,
        worker,
        org,
        held=DIGEST,
        digest=REVISION,
        link_pattern=PATTERN,
        link_pattern_check=PASSED,
    )
    assert answered() == before

    approved = _post(base, admin, _ASSIGN, _assignment(org, REVISION))
    assert approved.status_code == 200 and approved.json()["changed"], approved.text[:300]
    found, unheld, held = answered()
    assert [lines(e) for e in (found, unheld, held)] == [
        [("indexed", "notes", stored, "")],
        [("not_seen", "notes", assigned_uri(source_id, "page-9"), "not_listed")],
        [("excluded", "notes", kept, "person")],
    ]
    assert [(h["entry_id"], h["whole"]) for h in held["matches"][0]["holders"]] == [
        (entry_id, True)
    ]
