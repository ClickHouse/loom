"""What `loom docs search` prints, run as a subprocess against a running server and its
ClickHouse, beside what HTTP answers the same search: an exact text matched as a whole
identifier lists exactly the documents that hold it whole; `--json` prints each hit's
creation time, grade and origin as HTTP serves the hit and `knowledge.get` the read of
its document; and the coverage sentence of a search that read a source behind its sync
goes to standard error word for word as HTTP serves it, standard output naming none of
it.

Each test writes into an org of its own, so its sources' states and documents are the
only ones its searches read."""

from __future__ import annotations

import json
import subprocess
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.fixtures.read_surface import WHOLE_ID_DECOY, WHOLE_ID_MATCH, WHOLE_ID_NEEDLE
from tests.integration._docs_search_cli import docs_search
from tests.integration._resources import past_rate_limit_sync, unique_org
from tests.integration._source_states import rewrite_detail
from tests.integration._sources import seed_source

pytestmark = pytest.mark.usefixtures("ch_target_required")

EVIDENCE = ("created_at", "authority", "synced_from")
MATCH = {f"docs/match-{n}.md" for n in range(len(WHOLE_ID_MATCH))}
DECOY = {f"docs/decoy-{n}.md" for n in range(len(WHOLE_ID_DECOY))}


class Place:
    """One org's namespace and a writer's token for it, read over HTTP and by the CLI."""

    def __init__(self, base: str, mint: Any, label: str) -> None:
        self.base, self.org = base, unique_org(label)
        self.ns = f"rs-{uuid.uuid4().hex[:8]}"
        self.token = str(mint(org=self.org, namespaces=[self.ns], roles=["writer"], subject="rita"))

    def post(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self.token}"}
        payload = {"org": self.org, "namespace": self.ns, **body}
        r = past_rate_limit_sync(
            lambda: httpx.post(f"{self.base}/v1/{op}", json=payload, headers=headers, timeout=120)
        )
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        return dict(r.json())

    def loom(self, *argv: str) -> subprocess.CompletedProcess[str]:
        """`loom docs search <argv>` in this place, as the CLI a person runs."""
        return docs_search(self.base, self.token, self.org, self.ns, *argv)


def _listed(stdout: str) -> set[str]:
    """The address of each hit the CLI printed: the first field of each hit's first line."""
    return {row.split("\t")[0] for row in stdout.splitlines() if "\t" in row and row[:1] != " "}


def test_an_exact_identifier_matched_whole_lists_exactly_the_documents_holding_it(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when the CLI lists a document where the identifier continues into a longer
    one, leaves out one that holds it whole, or does not run as its help shows it."""
    place = Place(control_plane_url, mint_test_token, "surface-whole")
    texts = {
        **{f"docs/match-{n}.md": text for n, text in enumerate(WHOLE_ID_MATCH)},
        **{f"docs/decoy-{n}.md": text for n, text in enumerate(WHOLE_ID_DECOY)},
    }
    entries = [{"source_uri": uri, "title": uri, "content": text} for uri, text in texts.items()]
    place.post("knowledge.bulk_add", {"entries": entries, "replace": True})
    # As the command's help shows it: an empty query lists by date.
    listing = ("", "--exact", WHOLE_ID_NEEDLE, "--order", "recent", "--top-k", "20")
    whole = place.loom(*listing, "--whole")
    assert whole.returncode == 0, whole.stderr[-2000:]
    assert _listed(whole.stdout) == MATCH
    substring = place.loom(*listing)
    assert substring.returncode == 0, substring.stderr[-2000:]
    assert _listed(substring.stdout) == MATCH | DECOY


def test_the_json_hits_carry_the_evidence_http_serves_and_the_read_of_their_documents(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when `loom docs search --json` prints another creation time, grade or origin
    for a hit than HTTP serves for the same search, or than `knowledge.get` answers for
    the hit's document."""
    place = Place(control_plane_url, mint_test_token, "surface-evidence")
    created = {"source_created_at": "2030-03-04T05:06:07Z"}
    rota = "The quillfeather lamp is trimmed at dusk by the keeper on watch."
    tides = "The quillfeather sluice opens two hours before the spring tide."
    place.post(
        "knowledge.add", {"source_uri": "docs/rota.md", "content": rota, "metadata": created}
    )
    place.post("knowledge.add", {"source_uri": "docs/tides.md", "content": tides})
    query = "quillfeather lamp sluice"
    http = place.post("knowledge.search", {"query": query, "namespace_scope": "this"})
    done = place.loom(query, "--json", "namespace_scope=this")
    assert done.returncode == 0, done.stderr[-2000:]
    printed = {hit["source_uri"]: hit for hit in json.loads(done.stdout)["results"]}
    served = {hit["source_uri"]: hit for hit in http["results"]}
    assert set(printed) == set(served) == {"docs/rota.md", "docs/tides.md"}
    for uri, hit in printed.items():
        read = place.post("knowledge.get", {"source_uri": uri})
        evidence = [
            {name: answer[name] for name in EVIDENCE} for answer in (hit, served[uri], read)
        ]
        assert evidence[0] == evidence[1] == evidence[2], uri
    assert printed["docs/rota.md"]["created_at"] == "2030-03-04T05:06:07+00:00"
    assert printed["docs/tides.md"]["created_at"] is None


def test_a_source_behind_its_sync_is_named_on_standard_error_as_http_words_it(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when the CLI leaves out the coverage sentence of a search that read a source
    behind its sync, words it otherwise than HTTP, or prints it on standard output."""
    place = Place(control_plane_url, mint_test_token, "surface-behind")
    seed_source(ch_client, place.org, place.ns, "archive")
    synced = (datetime.now(UTC) - timedelta(days=30)).replace(microsecond=0).isoformat()
    rewrite_detail(
        ch_client,
        place.org,
        place.ns,
        "archive",
        lambda d: {**d, "status": "ok", "last_synced_at": synced},
    )
    query = "kiln firing"
    coverage = place.post("knowledge.search", {"query": query, "namespace_scope": "this"})[
        "coverage"
    ]
    assert coverage["complete"] is False and "archive" in coverage["summary"], coverage
    done = place.loom(query, "namespace_scope=this")
    assert done.returncode in (0, 1), done.stderr[-2000:]
    assert coverage["summary"] in done.stderr.splitlines()
    assert coverage["summary"] not in done.stdout
