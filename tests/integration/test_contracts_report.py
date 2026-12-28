"""`loom contracts report` on a server's ledger: two bots in two orgs, each signed in with
its own key and calling a stable and an experimental op, are each reported from their own
org's rows, and a census naming a bot under another org than the registry's is refused;
the experimental call fails the report of a migrated bot and warns for one before its
cutover, and a ClickHouse that cannot be reached exits 2 with no report."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from loom.machine import MachineLogin  # noqa: E402

from tests.integration._eventually import eventually  # noqa: E402
from tests.integration._ports import free_port  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402
from tests.integration._spawn import loom_server  # noqa: E402

pytestmark = pytest.mark.slow

STABLE, EXPERIMENTAL = "memory.get", "memory.keys"


@dataclass(frozen=True)
class Bot:
    name: str
    org: str
    namespace: str


@pytest.fixture(scope="module")
def base() -> Iterator[str]:
    with loom_server("contracts", {"LOOM_AUTH_REQUIRED": "true"}) as url:
        yield url


def _registered(
    base: str, ch_client: Any, mint_test_token: Callable[..., str], tmp_path: Path
) -> tuple[Bot, Path]:
    """A bot in an org of its own, with a writer role on a namespace of its own, and its
    key file."""
    bot = Bot(f"c{uuid.uuid4().hex[:8]}", unique_org("contracts"), f"ns-{uuid.uuid4().hex[:6]}")
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    ch_client.insert(
        "loom.namespaces",
        [[bot.org, bot.namespace, "ops@example.com", "contracts e2e", True, now, now]],
        column_names=[
            "org",
            "namespace",
            "owner_email",
            "description",
            "active",
            "created_at",
            "updated_at",
        ],
    )
    admin = mint_test_token(
        org="ops",
        namespaces=["*"],
        roles=["platform_admin"],
        subject="ops@example.com",
        is_service_account=False,
    )
    body = {
        "name": bot.name,
        "org": bot.org,
        "namespace_roles": [f"{bot.namespace}=writer"],
        "generate_key": True,
    }
    r = httpx.post(
        f"{base}/v1/admin/bots.create",
        json=body,
        headers={"Authorization": f"Bearer {admin}"},
        timeout=30.0,
    )
    assert r.status_code == 200, r.text
    key = tmp_path / f"{bot.name}.pem"
    key.write_text(r.json()["private_key_pem"])
    return bot, key


def _call_both(base: str, bot: Bot, key: Path) -> None:
    """One call of the stable op and one of the experimental op, on a token the bot takes
    with its key (`client_credentials`)."""
    headers = {"Authorization": f"Bearer {MachineLogin(base, bot.name, key_file=str(key)).token()}"}
    at = {"org": bot.org, "namespace": bot.namespace}
    for op, body in ((STABLE, {**at, "memory_key": "bot/fact/1"}), (EXPERIMENTAL, at)):
        r = httpx.post(f"{base}/v1/{op}", json=body, headers=headers, timeout=30.0)
        assert r.status_code in (200, 404), r.text  # a missing key is still a call


def _ledgered(ch_client: Any, bot: Bot) -> None:
    async def landed() -> bool:
        [[n]] = ch_client.query(
            "SELECT count() FROM loom.agent_events WHERE org = {o:String} "
            "AND subject = {s:String} AND kind = 'request'",
            parameters={"o": bot.org, "s": f"sa:{bot.name}"},
            settings={"select_sequential_consistency": 1},
        ).result_rows
        return int(n) == 2

    asyncio.run(eventually(landed, max_wait=30.0, description=f"{bot.name}'s two calls ledgered"))


def _report(census: Path, **env: str) -> subprocess.CompletedProcess[str]:
    """`loom contracts report --json` as an operator runs it, on the suite's ClickHouse
    unless `env` says otherwise, with no settings file."""
    return subprocess.run(
        [sys.executable, "-m", "server.cli", "contracts", "report", "--json"]
        + ["--census", str(census)],
        env={**os.environ, "LOOM_ENV_FILE": "", **env},
        capture_output=True,
        text=True,
        cwd=ROOT,
        timeout=120,
    )


def _census(tmp_path: Path, *principals: dict[str, Any]) -> Path:
    path = tmp_path / f"census-{uuid.uuid4().hex[:6]}.yaml"
    path.write_text(yaml.safe_dump({"version": 1, "principals": list(principals)}))
    return path


def _rows(ran: subprocess.CompletedProcess[str]) -> dict[str, set[tuple[str, int, str]]]:
    return {
        p["principal"]: {(r["op"], r["calls"], r["verdict"]) for r in p["rows"]}
        for p in json.loads(ran.stdout)["principals"]
    }


@pytest.mark.usefixtures("ch_target_required")  # the CLI reads LOOM_CH_* itself
def test_each_bot_is_reported_from_its_own_org_and_a_migrated_experimental_call_fails(
    base: str, ch_client: Any, mint_test_token: Callable[..., str], tmp_path: Path
) -> None:
    first, first_key = _registered(base, ch_client, mint_test_token, tmp_path)
    second, second_key = _registered(base, ch_client, mint_test_token, tmp_path)
    for bot, key in ((first, first_key), (second, second_key)):
        _call_both(base, bot, key)
        _ledgered(ch_client, bot)
    covered = {"ops": [{"op": STABLE}]}
    first_migrated = {"principal": first.name, "org": first.org, "migrated": True, **covered}

    # The second bot under the first's org: refused, the registry holding it in its own.
    misplaced = _report(
        _census(tmp_path, first_migrated, {"principal": second.name, "org": first.org, **covered})
    )

    assert (misplaced.returncode, misplaced.stdout) == (2, ""), misplaced.stderr
    assert f"{second.name} is a bot of org {second.org}, not {first.org}" in misplaced.stderr

    ran = _report(
        _census(tmp_path, first_migrated, {"principal": second.name, "org": second.org, **covered})
    )

    assert ran.returncode == 1, ran.stderr
    called = {(STABLE, 1, "ok"), (EXPERIMENTAL, 1, "not_in_census")}
    assert _rows(ran) == {first.name: called, second.name: called}
    assert f"{first.name}\t{EXPERIMENTAL}\tnot_in_census\t" in ran.stderr, ran.stderr
    assert f"warning: {second.name}\t{EXPERIMENTAL}\t" in ran.stderr, ran.stderr

    before_cutover = _report(
        _census(tmp_path, {"principal": second.name, "org": second.org, **covered})
    )
    assert before_cutover.returncode == 0, before_cutover.stderr
    assert _rows(before_cutover) == {second.name: called}
    assert f"warning: {second.name}\t{EXPERIMENTAL}\t" in before_cutover.stderr


@pytest.mark.usefixtures("ch_target_required")
def test_a_clickhouse_that_cannot_be_reached_exits_2_with_no_report(tmp_path: Path) -> None:
    census = _census(tmp_path, {"principal": "example-support-bot", "org": "acme", "ops": []})

    # Nothing listens on a port the kernel just handed out and took back.
    ran = _report(census, LOOM_CH_HOST="127.0.0.1", LOOM_CH_PORT=str(free_port()))

    assert (ran.returncode, ran.stdout) == (2, ""), ran.stderr
    assert "could not connect to ClickHouse at 127.0.0.1:" in ran.stderr, ran.stderr
