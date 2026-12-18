"""The senders that are no httpx client check the outbound host allowlist before they
connect: `vet_host` (and the webhook, tracker and classifier paths that share it) before
any lookup, a guarded boto3 client before each send, the model download and the cloud
credential refresh before they open a connection."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from server.core import hosts, webhooks
from server.core.errors import EgressRefused
from server.settings import settings
from tests.unit import _hosts
from tests.unit.no_egress import no_sockets

REFUSED = "unlisted.example.com is not on the outbound host allowlist (outbound_hosts_mode=enforce)"


@pytest.fixture
def enforce(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    seen: list[str] = []
    monkeypatch.setattr(hosts, "_observers", [lambda h, c, m: seen.append(h)])
    monkeypatch.setattr(settings, "outbound_hosts_allowlist", "hooks.example.com")
    monkeypatch.setattr(settings, "outbound_hosts_mode", "enforce")
    hosts._allow_cache.clear()
    yield seen
    hosts._allow_cache.clear()


@pytest.mark.asyncio
async def test_vet_host_refuses_an_unlisted_host_before_any_lookup(enforce: list[str]) -> None:
    with no_sockets():
        assert await hosts.vet_host("unlisted.example.com") == (REFUSED, "")
        assert await hosts.vet_host("unlisted.example.com", allow_private=True) == (REFUSED, "")
    assert enforce == ["unlisted.example.com", "unlisted.example.com"]


@pytest.mark.asyncio
async def test_vet_host_still_checks_a_listed_host_is_public(
    enforce: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _hosts.resolves(monkeypatch, lambda host: ["10.0.0.5"])
    refusal, address = await hosts.vet_host("hooks.example.com")
    assert "private or local address" in refusal and address == ""
    _hosts.resolves(monkeypatch, lambda host: ["93.184.216.34"])
    assert await hosts.vet_host("hooks.example.com") == ("", "93.184.216.34")
    assert enforce == []


@pytest.mark.asyncio
async def test_report_mode_looks_the_host_up_and_tells_the_observers(
    enforce: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "outbound_hosts_mode", "report")
    _hosts.resolves(monkeypatch, lambda host: ["93.184.216.34"])
    assert await hosts.vet_host("unlisted.example.com") == ("", "93.184.216.34")
    assert enforce == ["unlisted.example.com"]


@pytest.mark.asyncio
async def test_a_webhook_url_on_an_unlisted_host_is_refused_at_its_check(
    enforce: list[str],
) -> None:
    """A webhook's registration and each delivery run `pinned_target`."""
    with no_sockets():
        refusal, *_ = await webhooks.pinned_target("https://unlisted.example.com/hook")
        delivery = await webhooks.post(
            None, "https://unlisted.example.com/hook", {}, b"{}", ack_timeout_seconds=5
        )
    assert refusal == REFUSED
    assert not delivery.ok and delivery.error == f"refused: {REFUSED}"


class _Events:
    def __init__(self) -> None:
        self.handlers: dict[str, Any] = {}

    def register(self, event: str, handler: Any) -> None:
        self.handlers[event] = handler


class _BotoClient:
    def __init__(self) -> None:
        self.meta = type("Meta", (), {"events": _Events()})()


class _Request:
    def __init__(self, url: str) -> None:
        self.url = url


def test_a_guarded_boto3_client_checks_each_send(enforce: list[str]) -> None:
    client = hosts.guard_boto_client(_BotoClient())
    before_send = client.meta.events.handlers["before-send"]
    assert before_send(request=_Request("https://hooks.example.com/bucket/key")) is None
    with pytest.raises(EgressRefused, match="unlisted.example.com"):
        before_send(request=_Request("https://unlisted.example.com/bucket/key"))


def test_a_real_boto3_client_is_refused_before_it_connects(enforce: list[str]) -> None:
    boto3 = pytest.importorskip("boto3")
    session = boto3.session.Session(
        aws_access_key_id="AKIDEXAMPLE", aws_secret_access_key="secret", region_name="us-east-1"
    )
    client = hosts.guard_boto_client(
        session.client("s3", endpoint_url="https://unlisted.example.com")
    )
    with no_sockets(), pytest.raises(EgressRefused):
        client.list_buckets()


def test_a_bucket_request_goes_to_the_host_the_endpoint_setting_lists(
    enforce: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With an endpoint setting, botocore addresses a bucket by path on the endpoint's own
    host, which the setting lists; with none, it sends to the bucket's AWS host, which no
    setting names."""
    boto3 = pytest.importorskip("boto3")
    monkeypatch.setattr(settings, "document_s3_endpoint_url", "https://objects.acme.example")
    hosts._allow_cache.clear()
    sent: list[str] = []

    class Sent(Exception):
        pass

    def would_send(request: Any, **_: Any) -> None:  # after the guard: the send it let go
        sent.append(request.url)
        raise Sent

    session = boto3.session.Session(
        aws_access_key_id="AKIDEXAMPLE", aws_secret_access_key="secret", region_name="eu-west-1"
    )
    endpoint = hosts.guard_boto_client(
        session.client("s3", endpoint_url=settings.document_s3_endpoint_url)
    )
    endpoint.meta.events.register("before-send", would_send)
    with no_sockets():
        with pytest.raises(Sent):
            endpoint.put_object(Bucket="acme-docs", Key="k", Body=b"x")
        with pytest.raises(Sent):
            endpoint.get_object(Bucket="acme-docs", Key="k")
    assert sent == ["https://objects.acme.example/acme-docs/k"] * 2 and enforce == []
    aws = hosts.guard_boto_client(session.client("s3"))
    with no_sockets(), pytest.raises(EgressRefused, match=r"^acme-docs\.s3\.eu-west-1\."):
        aws.put_object(Bucket="acme-docs", Key="k", Body=b"x")
    assert enforce == ["acme-docs.s3.eu-west-1.amazonaws.com"]


def test_the_model_download_checks_before_it_opens(
    enforce: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    from server.embedding import local_models

    def opened(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("urlopen ran for an unlisted host")

    monkeypatch.setattr(local_models.urllib.request, "urlopen", opened)
    model = local_models.PinnedModel(
        revision="0" * 40, files={"model.onnx": "0" * 64}, max_input_tokens=512
    )
    with pytest.raises(EgressRefused, match="is not on the outbound host allowlist"):
        local_models._fetch("acme/model", model, "model.onnx", tmp_path / "model.onnx")
    assert list(tmp_path.iterdir()) == []


def test_the_credential_refresh_checks_each_request(enforce: list[str]) -> None:
    from server.llm import vertex_auth

    sent: list[str] = []

    def request(url: str, **kwargs: Any) -> Any:
        sent.append(url)
        return "answer"

    bounded = vertex_auth._BoundedRequest(request, deadline=float("inf"))
    with pytest.raises(EgressRefused):
        bounded("https://unlisted.example.com/token")
    assert bounded("https://hooks.example.com/token") == "answer"
    assert sent == ["https://hooks.example.com/token"]


# ------------------------------------------------------------------ repository jobs


@pytest.fixture
def spawned(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """A repository job without the sandbox records its argv and exits 0, starting nothing."""
    from server.code.app.index import sandbox

    argvs: list[list[str]] = []

    async def _exec(*argv: str, **_kw: Any) -> object:
        argvs.append(list(argv))
        return object()

    async def _result(proc: object, job: Any, secrets: object) -> Any:
        return sandbox.JobResult(0, b"", b"")

    monkeypatch.setattr(sandbox, "_available", False)
    monkeypatch.setattr(sandbox.asyncio, "create_subprocess_exec", _exec)
    monkeypatch.setattr(sandbox, "_result", _result)
    return argvs


async def _git_job(remote: str) -> Any:
    from server.code.app.index import gitrepo, sandbox

    return await sandbox.run_job(
        ["git", "ls-remote", remote], env={}, timeout_s=5, **gitrepo.remote_access(remote)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "remote", ["https://unlisted.example.com/acme/w.git", "git@unlisted.example.com:acme/w.git"]
)
async def test_a_plain_git_job_to_an_unlisted_remote_is_refused_before_it_starts(
    remote: str, enforce: list[str], spawned: list[list[str]]
) -> None:
    with pytest.raises(EgressRefused, match="unlisted.example.com"):
        await _git_job(remote)
    assert spawned == [] and enforce == ["unlisted.example.com"]
    await _git_job("https://hooks.example.com/acme/w.git")
    assert len(spawned) == 1


@pytest.mark.asyncio
async def test_a_plain_network_job_that_names_no_remote_is_refused_under_enforce(
    enforce: list[str], spawned: list[list[str]], monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """No proxy sees a plain job's connections: a harness's downloads and a submodule
    update's remotes cannot be checked, so enforce refuses them and report runs them."""
    from server.code.app.index import compiler_tier, sandbox
    from server.code.domain.index.state import UNCHECKED_NETWORK_REFUSAL

    with pytest.raises(EgressRefused, match="names no remote"):
        await sandbox.run_job(["go", "mod", "download"], env={}, timeout_s=5, network=True)
    with pytest.raises(EgressRefused) as submodules:
        await compiler_tier.git(tmp_path, "submodule", "update", network=True)
    assert str(submodules.value) == UNCHECKED_NETWORK_REFUSAL and spawned == []
    await sandbox.run_job(["go", "build"], env={}, timeout_s=5)
    monkeypatch.setattr(settings, "outbound_hosts_mode", "report")
    await sandbox.run_job(["go", "mod", "download"], env={}, timeout_s=5, network=True)
    await _git_job("https://unlisted.example.com/acme/w.git")
    assert len(spawned) == 3 and enforce == ["unlisted.example.com"]


@pytest.mark.asyncio
async def test_a_refused_clone_answers_a_fixed_reason_without_the_host(
    enforce: list[str], spawned: list[list[str]], tmp_path: Any
) -> None:
    from server.code.app.index import bootstrap
    from server.code.domain.index import state
    from tests.unit.code_fixtures import repo_config

    cfg = repo_config(
        git_dir=str(tmp_path / "clone.git"), git_remote="https://unlisted.example.com/acme/w.git"
    )
    reason = await bootstrap.clone_mirror(cfg)
    assert reason == state.EGRESS_CLONE_REFUSAL and "unlisted" not in reason
    assert state.shown_clone_reason(reason) == reason and spawned == []
