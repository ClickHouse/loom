"""A long-tail upstream no Loom code knows, enabled end to end against ClickHouse and a
running server: its spec, drafted for it alone (`source_worker/tests/longtail_fakes.py`
and the fixtures beside it), passes `spec-check` and qualifies offline on its recorded
fixtures; the mounted profile's digest, as `--check` prints it, is assigned at rung
`none`; an administrator asks for its qualification, which the worker's turn runs live,
reading the upstream with a token it minted from the spec's client credentials, before
it puts the documents; the assignment preview then shows what the spec is proven to do,
the rung it reaches is chosen, and a reader finds a seeded phrase. When the upstream
moves to another API version the source is held, with the reviewed and the reported
version shown, until the profile reviewed against that version, mounted beside the
assigned one, qualifies and is approved by assigning its digest.

The tests import the worker package, which is installed beside the server:
`uv pip install --python .venv/bin/python --no-deps -e ./source_worker`."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from functools import partial
from pathlib import Path
from typing import Any

from loom_source_worker import spec_check, sync_main
from loom_source_worker._startup import read_token
from loom_source_worker.loom_client import HttpLoom
from loom_source_worker.readers.http_mapped import HttpSite
from loom_source_worker.service_backend import ServiceBackend, parse_profile

from tests.integration._resources import unique_org
from tests.integration._sources import assign_acknowledged
from tests.integration.test_service_worker_turn import _until_idle
from tests.integration.test_source_worker_turn_ch import HOST, _post

# The worker tests' one fake of the upstream, loaded by path: those tests are no package.
_FAKES = Path(__file__).parents[2] / "source_worker" / "tests" / "longtail_fakes.py"
_spec = importlib.util.spec_from_file_location("longtail_fakes", _FAKES)
assert _spec is not None and _spec.loader is not None
longtail = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(longtail)

SERVICE = "sa:ledger-sync"
DOCS = "team-ledger"
NAME = "ledger"
QUERY = "ferrovane ledger third bell"
# The one data set of a spec that declares none.
DATA_SET = "documents"


def _backend(ledger: Any, *raws: bytes) -> ServiceBackend:
    """A worker that mounts the profiles `raws` and reads the upstream `ledger`."""
    profiles = [parse_profile(raw, transport=ledger, resolve=ledger.resolve) for raw in raws]
    return ServiceBackend(profiles, {"http_mapped": partial(HttpSite, **ledger.options())})


def _worker(*arguments: str, env: dict[str, str]) -> str:
    """What `loom-source-sync` prints with `arguments`; it must exit 0."""
    done = subprocess.run(
        [sys.executable, "-m", "loom_source_worker.sync_main", *arguments],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    return done.stdout


def _qualified_offline(profile: Path) -> dict[str, Any]:
    """The report `loom-source-sync qualify --offline --json` prints for `profile`."""
    env = {key: value for key, value in os.environ.items() if key != sync_main.CONFIG_VARIABLE}
    printed = _worker("qualify", "--offline", "--profile", str(profile), "--json", env=env)
    return dict(json.loads(printed))


def _checked(profiles: Path) -> str:
    """What `loom-source-sync --check` prints for the profiles mounted in `profiles`: a
    digest and a file name a line. The settings it reads name a token file that does not
    exist, which `--check` never reads."""
    settings = profiles.parent / "sync.json"
    settings.write_text(
        json.dumps(
            {
                "loom_origin": "https://loom.example.com",
                "loom_token_file": str(profiles.parent / "no-token"),
                "org": "acme",
                "profiles_dir": str(profiles),
            }
        )
    )
    return _worker("--check", env={**os.environ, sync_main.CONFIG_VARIABLE: str(settings)})


async def test_a_long_tail_upstream_is_enabled_from_its_spec(
    control_plane_url: str,
    mint_test_token: Any,
    worker_source_org: Any,
    tmp_path: Path,
) -> None:
    """Fails when the drafted spec does not pass `spec-check` or qualify offline,
    `--check` does not print the mounted profile's digest, the turn asked to qualify does
    not qualify it live or does not put the notes it read with a minted token, the
    preview does not show the spec's version, words and ceiling, the rung those words
    prove is refused, a reader does not find a seeded phrase, an upstream on another API
    version is read on or not shown held with both versions, the profile reviewed against
    that version is approved before it qualified, or its approval does not end the
    hold."""
    base = control_plane_url
    org = worker_source_org(unique_org("longtail"))
    checked, findings = spec_check.check_profile(longtail.PROFILE.read_bytes())
    assert checked is not None and findings == []
    raw = longtail.longtail_profile(tmp_path)
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    mounted = profiles / "ledger.json"
    mounted.write_bytes(raw)
    offline = _qualified_offline(mounted)
    proven = {result["word"] for result in offline["results"] if result["outcome"] == "proven"}
    assert (offline["api_version"], proven) == ("2026-01", {"listing", "service_auth"})
    digest = offline["spec_digest"]
    assert _checked(profiles) == f"{digest}  ledger.json\n"

    ledger = longtail.Ledger()
    backend = _backend(ledger, raw)
    assert backend.digests == [digest]
    administrator = mint_test_token(
        org=org, namespaces=[DOCS], roles=["admin"], subject=HOST, is_service_account=False
    )
    assignment = {
        "org": org,
        "namespace": DOCS,
        "name": NAME,
        "worker_subject": SERVICE,
        "upstream_rights": "none",
        "reader": "http_mapped",
        "ref": "ledger",
        "generation": 1,
        "profile_digest": digest,
        "selection": "listed",
        "items": [{"id": "notes"}],
    }
    # No rung above `none` until the spec is proven here.
    unproven = {**assignment, "modes": {DATA_SET: {"name": "none"}}}
    made = assign_acknowledged(base, administrator, unproven)
    assert made.status_code == 200 and made.json()["created"], made.text[:300]
    at = {"org": org, "namespace": DOCS, "name": NAME}
    asked = _post(base, administrator, "knowledge.source.sync_now", {**at, "qualify": True})
    assert asked.status_code == 200, asked.text[:300]
    token = tmp_path / "loom-token"
    token.write_text(mint_test_token(org=org, namespaces=[DOCS], roles=["writer"], subject=SERVICE))
    token.chmod(0o400)
    loom = HttpLoom(origin=base, org=org, token=partial(read_token, token))
    reader = mint_test_token(org=org, namespaces=[DOCS], roles=["viewer"], subject="vera")

    def shown() -> dict[str, Any]:
        listed = _post(base, reader, "knowledge.source.list", {"org": org, "namespace": DOCS})
        assert listed.status_code == 200, listed.text[:300]
        (source,) = listed.json()["sources"]
        return dict(source["sync"])

    try:
        await _until_idle(loom, backend)
        sync = shown()
        assert (sync["status"], sync["changed"], sync.get("api_version_held")) == ("ok", 2, None)
        assert ledger.granted == ["ledger-token-1"]
        # The turn qualified the spec live: the preview shows what it proved here.
        preview = _post(base, administrator, "knowledge.source.worker_assign_preview", assignment)
        assert preview.status_code == 200, preview.text[:300]
        spec = preview.json()["spec"]
        assert spec is not None, preview.text[:300]
        assert (spec["api_version"], spec["transport"], spec["ceiling"]) == (
            "2026-01",
            "http",
            "rolling",
        )
        assert [
            (data_set["name"], data_set["declared_words"]) for data_set in spec["data_sets"]
        ] == [(DATA_SET, ["listing", "service_auth"])]
        assert spec["qualified_at"]
        # The proven words admit the rung the spec reaches.
        widened = _post(
            base,
            administrator,
            "knowledge.source.update",
            {**at, "modes": {DATA_SET: {"name": "rolling", "days": 30}}},
        )
        assert widened.status_code == 200, widened.text[:300]
        (data_set,) = widened.json()["contract"]["data_sets"]
        mode = data_set["mode"]
        assert (mode["admin_choice"]["name"], mode["computed"]["name"]) == ("rolling", "rolling")
        search = {"org": org, "namespace": DOCS, "query": QUERY, "top_k": 5}
        found = _post(base, reader, "knowledge.search", search)
        assert found.status_code == 200, found.text[:300]
        ids = {
            hit["synced_from"]["document_id"]
            for hit in found.json()["results"]
            if hit.get("synced_from")
        }
        assert "n-1" in ids, found.text[:300]

        # The upstream moves to another version: the next turn holds the source.
        ledger.version = "2026-07"
        writer = mint_test_token(org=org, namespaces=[DOCS], roles=["writer"], subject="wes")
        asked = _post(base, writer, "knowledge.source.sync_now", at)
        assert asked.status_code == 200, asked.text[:300]
        await _until_idle(loom, backend)
        sync = shown()
        assert (sync["status"], sync["reason"]) == ("blocked", "api_version_changed")
        held = sync["api_version_held"]
        assert (held["approved"], held["reported"]) == ("2026-01", "2026-07") and held["at"]
        assert sync["next_due_at"] == ""
        assert "ledger-token" not in json.dumps(sync)

        # A person reviews the mapping against that version, records its fixtures again
        # and mounts it beside the assigned profile: a revision, refused until it
        # qualifies under its own digest.
        await backend.aclose()
        backend = _backend(ledger, raw, longtail.longtail_profile(tmp_path, value="2026-07"))
        (reviewed,) = set(backend.digests) - {digest}
        again = {**assignment, "profile_digest": reviewed}
        early = _post(base, administrator, "knowledge.source.worker_assign", again)
        assert early.status_code == 422, early.text[:300]
        assert early.json()["detail"]["reason"] == "revision_unqualified", early.text[:300]
        revision = {**at, "qualify": True, "profile_digest": reviewed}
        asked = _post(base, administrator, "knowledge.source.sync_now", revision)
        assert asked.status_code == 200, asked.text[:300]
        await _until_idle(loom, backend)
        # The revision qualified, and the source is still held on the assigned profile.
        sync = shown()
        assert (sync["status"], sync["reason"]) == ("blocked", "api_version_changed")
        assert sync["api_version_held"]["reported"] == "2026-07"
        # Its approval carries its report over and ends the hold.
        changed = assign_acknowledged(base, administrator, again)
        assert changed.status_code == 200 and changed.json()["changed"], changed.text[:300]
        await _until_idle(loom, backend)
        sync = shown()
        assert (sync["status"], sync.get("api_version_held")) == ("ok", None)
    finally:
        await backend.aclose()
        await loom.aclose()
