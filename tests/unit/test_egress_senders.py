"""The senders that are no httpx client check the outbound host allowlist before they
connect: `vet_host` (and the webhook, tracker and classifier paths that share it) before
any lookup, a guarded boto3 client before each send, the model download and the cloud
credential refresh before they open a connection."""

from __future__ import annotations

import hashlib
import io
import urllib.request
import urllib.response
from collections.abc import Iterator
from email.message import Message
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
    # With the implicit listing off the endpoint setting lists nothing.
    monkeypatch.setattr(settings, "outbound_hosts_implicit", False)
    with no_sockets(), pytest.raises(EgressRefused, match=r"^objects\.acme\.example is not"):
        endpoint.get_object(Bucket="acme-docs", Key="k")
    assert len(sent) == 2 and enforce == ["objects.acme.example"]
    monkeypatch.setattr(settings, "outbound_hosts_implicit", True)
    enforce.clear()
    aws = hosts.guard_boto_client(session.client("s3"))
    with no_sockets(), pytest.raises(EgressRefused, match=r"^acme-docs\.s3\.eu-west-1\."):
        aws.put_object(Bucket="acme-docs", Key="k", Body=b"x")
    assert enforce == ["acme-docs.s3.eu-west-1.amazonaws.com"]


class _Hub(urllib.request.HTTPSHandler):
    """The model hub redirects each file to its file host, which answers it; `asked`
    holds each URL either was asked for."""

    def __init__(self) -> None:
        super().__init__()
        self.asked: list[str] = []

    def https_open(self, req: urllib.request.Request) -> urllib.response.addinfourl:
        self.asked.append(req.full_url)
        headers, body, code = Message(), b"weights", 200
        if req.host == "huggingface.co":
            headers["Location"], body, code = "https://files.unlisted.example.com/f", b"", 302
        answer = urllib.response.addinfourl(io.BytesIO(body), headers, req.full_url, code)
        answer.msg = "Found" if code == 302 else "OK"  # type: ignore[attr-defined]
        return answer


@pytest.fixture
def hub(monkeypatch: pytest.MonkeyPatch) -> _Hub:
    """The download's opener, sending to `_Hub` instead of the network."""
    from server.embedding import local_models

    hub = _Hub()
    monkeypatch.setattr(
        local_models, "_OPENER", urllib.request.build_opener(local_models._EgressChecked, hub)
    )
    return hub


def _download(dest: Any) -> None:
    from server.embedding import local_models

    body = hashlib.sha256(b"weights").hexdigest()
    model = local_models.PinnedModel("0" * 40, {"model.onnx": body}, max_input_tokens=512)
    local_models._fetch("acme/model", model, "model.onnx", dest, staging=None)


def test_the_model_download_checks_before_it_opens(
    enforce: list[str], hub: _Hub, tmp_path: Any
) -> None:
    with pytest.raises(EgressRefused, match=r"^huggingface\.co is not on the outbound host"):
        _download(tmp_path / "model.onnx")
    assert hub.asked == [] and list(tmp_path.iterdir()) == []


def test_the_model_download_checks_each_redirect_before_it_follows_it(
    enforce: list[str], hub: _Hub, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """A listed model hub that redirects to an unlisted file host is refused at the
    redirect, before the file host is asked; in report mode the redirect is followed and
    the file host reported."""
    monkeypatch.setattr(settings, "outbound_hosts_allowlist", "huggingface.co")
    hosts._allow_cache.clear()
    dest = tmp_path / "model.onnx"
    with pytest.raises(EgressRefused, match=r"^files\.unlisted\.example\.com is not"):
        _download(dest)
    assert hub.asked == [f"https://huggingface.co/acme/model/resolve/{'0' * 40}/model.onnx"]
    assert list(tmp_path.iterdir()) == []
    monkeypatch.setattr(settings, "outbound_hosts_mode", "report")
    _download(dest)
    assert dest.read_bytes() == b"weights"
    assert hub.asked[1:] == [hub.asked[0], "https://files.unlisted.example.com/f"]
    assert enforce == ["files.unlisted.example.com"] * 2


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
    """The refusal is a fixed sentence an entry's viewers may read; the observers, which
    feed Health, have the host."""
    from server.code.domain.index.state import EGRESS_REMOTE_REFUSAL

    with pytest.raises(EgressRefused) as refused:
        await _git_job(remote)
    assert str(refused.value) == EGRESS_REMOTE_REFUSAL
    assert spawned == [] and enforce == ["unlisted.example.com"]
    await _git_job("https://hooks.example.com/acme/w.git")
    assert len(spawned) == 1


# A port of more digits than the interpreter converts to a number in one call.
LONG_PORT = "https://git.example:" + "1" * 4301 + "/acme/api.git"

# Network remotes `code.repo.add` does not take. Two are an SSH URL whose user info
# ends with a `:`, one has a port written with a digit outside ASCII, one a port of
# 4,301 digits, two read as the name of an entry added by path, two name port 0, and
# two are a `login@host:path` whose path starts with `//` or whose login starts with
# `-`. The last nineteen hold user info: three `https://` URLs the parser refuses for a
# user name, or a user name and a token, alone (the user name of the third holds a
# percent-encoded percent sign before `2F`), four it also refuses for a query, for
# their path, for the name of an entry added by path or for port 0, nine whose user
# info holds, written or percent-encoded, a `/`, an `@`, a second `@`, a space, a `?`,
# a `#`, a square bracket, a backslash or a control character, two whose scheme is
# written in upper case or stands after white space, and an SSH URL with a password.
NOT_TAKEN = [
    "ssh://v1.made-up%2Fteam@git.example/acme/api.git",
    "ssh://[git.example]@v1.made-up:2222/acme/api.git",
    "ssh://git%3Aci@git.example:2222/acme/api.git",
    "ssh://git:@git.example:2222/acme/api.git",
    "ssh://:@git.example/acme/api.git",
    "git@git.example:acme/[team].git",
    "https://git.example/acme/[team]/api.git",
    "git+ssh://git@git.example/acme/api.git",
    "git.example:acme/api.git",
    "https://git.example:\u00b2/acme/api.git",
    pytest.param(LONG_PORT, id="a port of 4,301 digits"),
    "https://local/0123456789/api.git",
    "git@local:0123456789/api.git",
    "https://git.example:0/acme/api.git",
    "ssh://git@[2001:db8::1]:00/acme/api.git",
    "git@git.example://acme/api.git",
    "-git@git.example:acme/api.git",
    "https://ci@git.example/acme/api.git",
    "https://ci:made-up@git.example:8443/acme/api.git",
    "https://ci%252Fteam@git.example/acme/api.git",
    "https://ci@git.example/acme/api.git?ref=main",
    "https://ci@git.example/acme/[team]/api.git",
    "https://ci@local/0123456789/api.git",
    "https://ci:made-up@git.example:0/acme/api.git",
    "https://ci%2Fteam@git.example/acme/api.git",
    "https://ci%40v1.made-up@git.example/acme/api.git",
    "https://ci@v1.made-up@git.example/acme/api.git",
    "https://ci:made%20up@git.example/acme/api.git",
    "https://ci%3Fteam@git.example/acme/api.git",
    "https://ci:made%23up@git.example/acme/api.git",
    "https://ci%5Bteam%5D@git.example/acme/api.git",
    "https://ci%5Cteam@git.example/acme/api.git",
    "https://ci:made%0Aup@git.example/acme/api.git",
    "HTTPS://ci@git.example/acme/api.git",
    " https://ci@git.example/acme/api.git",
    "ssh://git:made-up@git.example/acme/api.git",
]
# Network remotes that hold a character that does not print: a tab, DEL and another
# control character, a character that renders as nothing, a separator other than the
# ASCII space, a private-use code point. Git is handed a remote as the entry holds it.
NOT_PRINTING = [
    pytest.param("https:\t//git.example/acme/api.git", id="a tab after the scheme"),
    pytest.param("https:/\t/git.example/acme/api.git", id="a tab between the slashes"),
    pytest.param(
        "https:\t//[2001:db8::1]:8443/acme/api.git", id="a tab before an address and a port"
    ),
    pytest.param("ssh:\t//git@git.example/acme/api.git", id="a tab after the ssh scheme"),
    pytest.param("ssh://git@git.example/acme/\tapi.git", id="a tab in the path of an SSH URL"),
    pytest.param("git@git.example:acme/a\u200bpi.git", id="a zero-width space in the path"),
    pytest.param("git@git.example:acme/api\x7f.git", id="DEL in the path"),
    pytest.param("https://ci@git.example/acme/a\tpi.git", id="a tab in the path after user info"),
    pytest.param("https://git.example/acme/api.git\u00a0", id="a no-break space at the end"),
    pytest.param("\x01https://git.example/acme/api.git", id="a control character at the start"),
    pytest.param("ssh://git@git.example:\t2222/acme/api.git", id="a tab before the port"),
    pytest.param("git@git.example:acme/api\ue000.git", id="a private-use code point in the path"),
    pytest.param("https://git.example/acme/api.git\u2028", id="a line separator at the end"),
]
# Network remotes of printing characters alone that a job starts for: an ASCII space in
# the path, a letter outside ASCII, a port written with leading zeros, a `:` with no
# port, port 65535.
PRINTING = [
    "ssh://git@git.example/acme/my repo.git",
    "git@git.example:acme/caf\u00e9.git",
    "https://git.example:008443/acme/api.git",
    "ssh://git@git.example:/acme/api.git",
    "https://git.example:65535/acme/api.git",
]


async def _no_job_starts(
    remote: str, spawned: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A job for `remote` is refused with the one fixed sentence and starts nothing,
    and the outbound host check is not asked, with the check off and under enforce."""
    from server.code.domain.index.state import UNREAD_REMOTE_REFUSAL

    asked: list[str] = []
    check = hosts.egress_check

    def _asked(host: str, **kw: Any) -> str:
        asked.append(host)
        return check(host, **kw)

    monkeypatch.setattr(hosts, "egress_check", _asked)
    for mode in ("off", "enforce"):
        monkeypatch.setattr(settings, "outbound_hosts_mode", mode)
        monkeypatch.setattr(settings, "outbound_hosts_allowlist", "git.example,v1.made-up")
        hosts._allow_cache.clear()
        with pytest.raises(EgressRefused) as refused:
            await _git_job(remote)
        assert str(refused.value) == UNREAD_REMOTE_REFUSAL
    hosts._allow_cache.clear()
    assert spawned == [] and asked == []


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", NOT_TAKEN)
async def test_no_job_starts_for_a_network_remote_code_repo_add_does_not_take(
    remote: str, spawned: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a job starts for a network remote `code.repo.add` does not take, when
    the refusal is another text than the one fixed sentence, or when the outbound host
    check is asked about such a remote, with the check off and under enforce."""
    await _no_job_starts(remote, spawned, monkeypatch)


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", NOT_PRINTING)
async def test_no_job_starts_for_a_network_remote_that_holds_a_character_that_does_not_print(
    remote: str, spawned: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a job starts for a network remote that holds a character that does not
    print, anywhere in the text as the entry holds it, when the refusal is another text
    than the one fixed sentence, or when the outbound host check is asked about such a
    remote, with the check off and under enforce."""
    await _no_job_starts(remote, spawned, monkeypatch)


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", PRINTING)
async def test_a_job_starts_for_a_network_remote_of_printing_characters(
    remote: str, spawned: list[list[str]]
) -> None:
    """Fails when no job starts for a network remote `code.repo.add` takes that holds an
    ASCII space, a letter outside ASCII, a port written with leading zeros, a `:` with
    no port or port 65535, or when git is handed another text than the entry's own: a
    remote is refused for a character that does not print or for port 0, not for every
    white space character, every character outside ASCII or every port."""
    await _git_job(remote)
    assert [argv[-1] for argv in spawned] == [remote]


@pytest.mark.asyncio
async def test_a_host_with_the_sandbox_starts_no_job_for_a_remote_code_repo_add_does_not_take(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the sandbox is handed a job for a network remote `code.repo.add` does
    not take, or is not handed the job of one it takes."""
    from server.code.app.index import sandbox
    from server.code.domain.index.state import UNREAD_REMOTE_REFUSAL

    handed: list[str] = []

    async def _sandboxed(argv: list[str], **_job: Any) -> Any:
        handed.append(argv[-1])
        return sandbox.JobResult(0, b"", b"")

    monkeypatch.setattr(sandbox, "sandbox_available", lambda: True)
    monkeypatch.setattr(sandbox, "run_sandboxed", _sandboxed)
    with pytest.raises(EgressRefused) as refused:
        await _git_job(NOT_TAKEN[0])
    assert str(refused.value) == UNREAD_REMOTE_REFUSAL and handed == []
    taken = "ssh://git@git.example:2222/acme/api.git"
    await _git_job(taken)
    assert handed == [taken]


@pytest.mark.asyncio
async def test_with_the_listing_off_an_operator_repositorys_remote_needs_an_entry(
    enforce: list[str], spawned: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`code_git_remote` lists its host only while the implicit listing is on: with it off
    the operator's own remote is refused before git starts, until the allowlist names it."""
    from server.code.domain.index.state import EGRESS_REMOTE_REFUSAL

    remote = "https://git.acme.example/acme/w.git"
    monkeypatch.setattr(settings, "code_git_remote", remote)
    hosts._allow_cache.clear()
    await _git_job(remote)
    assert len(spawned) == 1 and enforce == []
    monkeypatch.setattr(settings, "outbound_hosts_implicit", False)
    with pytest.raises(EgressRefused) as refused:
        await _git_job(remote)
    assert str(refused.value) == EGRESS_REMOTE_REFUSAL
    assert len(spawned) == 1 and enforce == ["git.acme.example"]
    monkeypatch.setattr(settings, "outbound_hosts_allowlist", "git.acme.example")
    await _git_job(remote)
    assert len(spawned) == 2


@pytest.fixture
def git_proxy(monkeypatch: pytest.MonkeyPatch) -> str:
    """Network git goes through an operator's proxy: the proxy's host."""
    monkeypatch.setattr(settings, "code_git_proxy_url", "http://gitproxy.acme.example:3128")
    monkeypatch.setattr(settings, "code_git_proxy_identity", "loom")
    monkeypatch.setattr(settings, "code_git_proxy_token_file", "")
    hosts._allow_cache.clear()
    return "gitproxy.acme.example"


@pytest.mark.asyncio
async def test_with_the_listing_off_a_plain_git_job_needs_the_git_proxys_host_listed(
    enforce: list[str], spawned: list[list[str]], git_proxy: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Git that goes through the proxy connects to the proxy, whose host the check is
    asked for beside the remote's. `code_git_proxy_url` lists it while the implicit
    listing is on; with it off the job is refused before git starts, until the allowlist
    names the proxy's host."""
    from server.code.domain.index.state import EGRESS_PROXY_REFUSAL

    remote = "https://hooks.example.com/acme/w.git"
    await _git_job(remote)
    assert len(spawned) == 1 and enforce == []
    monkeypatch.setattr(settings, "outbound_hosts_implicit", False)
    with pytest.raises(EgressRefused) as refused:
        await _git_job(remote)
    assert str(refused.value) == EGRESS_PROXY_REFUSAL
    assert len(spawned) == 1 and enforce == [git_proxy]
    monkeypatch.setattr(settings, "outbound_hosts_allowlist", f"hooks.example.com,{git_proxy}")
    await _git_job(remote)
    assert len(spawned) == 2 and enforce == [git_proxy]


@pytest.mark.asyncio
async def test_report_names_the_git_proxys_host_only_with_the_listing_off(
    enforce: list[str], spawned: list[list[str]], git_proxy: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the listing on the proxy is the deployment's own configuration, so report
    counts no new host; with it off the proxy's host is reported, and the job runs."""
    monkeypatch.setattr(settings, "outbound_hosts_mode", "report")
    remote = "https://hooks.example.com/acme/w.git"
    await _git_job(remote)
    assert len(spawned) == 1 and enforce == []
    monkeypatch.setattr(settings, "outbound_hosts_implicit", False)
    await _git_job(remote)
    assert len(spawned) == 2 and enforce == [git_proxy]


@pytest.mark.asyncio
async def test_report_names_the_git_proxys_host_for_a_git_job_that_names_no_remote(
    enforce: list[str],
    spawned: list[list[str]],
    git_proxy: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """A submodule update follows the URLs `.gitmodules` names, so it has no remote to ask
    the check for, and it still connects to the proxy: with the listing off report names
    the proxy's host, and the job runs."""
    from server.code.app.index import compiler_tier

    monkeypatch.setattr(settings, "outbound_hosts_mode", "report")
    monkeypatch.setattr(settings, "outbound_hosts_implicit", False)
    await compiler_tier.git(tmp_path, "submodule", "update", network=True)
    assert len(spawned) == 1 and enforce == [git_proxy]


@pytest.mark.asyncio
async def test_a_job_that_runs_no_git_never_asks_for_the_git_proxys_host(
    enforce: list[str], spawned: list[list[str]], git_proxy: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dependency download does not go through the git proxy, so the proxy's host is
    not its to report."""
    from server.code.app.index import sandbox

    monkeypatch.setattr(settings, "outbound_hosts_mode", "report")
    monkeypatch.setattr(settings, "outbound_hosts_implicit", False)
    await sandbox.run_job(["go", "mod", "download"], env={}, timeout_s=5, network=True)
    assert len(spawned) == 1 and enforce == []


@pytest.mark.asyncio
async def test_a_plain_git_job_with_no_git_proxy_asks_for_its_remote_alone(
    enforce: list[str], spawned: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "outbound_hosts_implicit", False)
    await _git_job("https://hooks.example.com/acme/w.git")
    assert len(spawned) == 1 and enforce == []


@pytest.mark.asyncio
async def test_a_plain_network_job_that_names_no_remote_is_refused_under_enforce(
    enforce: list[str], spawned: list[list[str]], monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """No proxy sees a plain job's connections: a harness's downloads and a submodule
    update's remotes cannot be checked, so enforce refuses them and report runs them."""
    from server.code.app.index import compiler_tier, sandbox
    from server.code.app.index.tier_health import ToolOutputError
    from server.code.domain.index.state import UNCHECKED_NETWORK_REFUSAL

    with pytest.raises(EgressRefused, match="names no remote"):
        await sandbox.run_job(["go", "mod", "download"], env={}, timeout_s=5, network=True)
    # a tier's jobs fail as the tier's own error, which its record keeps
    with pytest.raises(ToolOutputError) as submodules:
        await compiler_tier.git(tmp_path, "submodule", "update", network=True)
    with pytest.raises(ToolOutputError) as harness:
        await compiler_tier.run_harness(
            tmp_path / "run.sh", tmp_path, [], {}, out_dir=tmp_path, timeout_s=5, network=True
        )
    assert str(submodules.value) == str(harness.value) == UNCHECKED_NETWORK_REFUSAL
    assert spawned == []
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
    assert reason == state.EGRESS_REMOTE_REFUSAL and "unlisted" not in reason
    assert state.shown_clone_reason(reason) == reason and spawned == []


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["registry", "config"])
async def test_a_clone_of_a_remote_code_repo_add_does_not_take_answers_the_fixed_reason(
    source: str, spawned: list[list[str]], monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """Fails when a clone starts for an entry whose network remote `code.repo.add` does
    not take, a row of the registry or an operator's entry, when its reason is another
    text than the fixed sentence, when the stage's detail shows another reason to a
    viewer, or when the refused clone leaves a directory behind."""
    import json
    import os

    from server.code.app.index import bootstrap, repo_registry
    from server.code.domain.index import state
    from tests.unit.code_fixtures import repo_config

    monkeypatch.setattr(settings, "code_repos_root", str(tmp_path))
    if source == "registry":
        row = {"org": "org-a", "namespace": "code-api", "repo": "git.example/acme/api"}
        cfg = repo_registry.row_to_config({**row, "git_remote": NOT_TAKEN[0], "git_branch": "main"})
    else:
        cfg = repo_config(git_dir=str(tmp_path / "clone.git"), git_remote=NOT_TAKEN[0])
    assert cfg.source == source
    reason = await bootstrap.clone_mirror(cfg)
    assert reason == state.UNREAD_REMOTE_REFUSAL
    assert state.shown_clone_reason(reason) == reason
    detail = json.dumps({"reason": reason})
    assert state.shown_detail(state.STAGE_KEY, detail) == detail
    assert spawned == [] and os.listdir(tmp_path) == [f"{os.path.basename(cfg.git_dir)}.clone-lock"]


@pytest.mark.asyncio
async def test_loom_code_init_names_the_entry_it_clones_by_its_org_and_namespace(
    spawned: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Any,
) -> None:
    """Fails when `loom code init`, for an operator's entry whose network remote no job
    starts for, prints a part of the remote, names the entry it clones by another text
    than its org and namespace, exits with another code than 1, prints another reason
    than the fixed sentence or starts a job."""
    import argparse

    from server.cli import code_maintenance
    from server.code.domain.index.state import UNREAD_REMOTE_REFUSAL
    from tests.unit.code_fixtures import repo_config

    cfg = repo_config(
        org="org-a",
        namespace="code-api",
        git_dir=str(tmp_path / "clone.git"),
        git_remote=NOT_TAKEN[-1],
    )
    monkeypatch.setattr(code_maintenance, "_repo_cfg", lambda args: cfg)
    assert await code_maintenance._init(argparse.Namespace()) == 1
    printed = capsys.readouterr()
    (line,) = printed.out.splitlines()
    assert line.startswith(f"cloning org-a/code-api -> {cfg.git_dir} (bare; ")
    assert printed.err == UNREAD_REMOTE_REFUSAL + "\n"
    for part in ("git.example", "made-up", "acme", "ssh://"):
        assert part not in printed.out and part not in printed.err
    assert spawned == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("written", "source"),
    [
        pytest.param(
            "https://local/{digest}/api.git", "registry", id="a path's name, a remote read as it"
        ),
        pytest.param(
            "https://git.example/acme/api.git",
            "registry",
            id="a path's name, a remote an add takes",
        ),
        pytest.param("acme/api", "config", id="an operator's two-part name"),
    ],
)
async def test_an_entry_is_cloned_and_fetched_by_its_remote_whatever_its_name(
    written: str,
    source: str,
    spawned: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """Fails when the clone or the fetch of a row of the registry named as an entry
    added by path starts a job for a network remote that reads as such a name, or
    starts none, or hands git another text, for a network remote `code.repo.add` takes;
    or when an operator's entry whose remote is a two-part name is read as anything but
    a path on the server: git is handed the absolute path and the job has no network."""
    import os

    from server.code.app.index import bootstrap, gitrepo
    from server.code.domain.index.remote import path_repo_name
    from server.code.domain.index.state import UNREAD_REMOTE_REFUSAL
    from tests.unit.code_fixtures import repo_config

    monkeypatch.chdir(tmp_path)
    name = path_repo_name("/srv/git/api")
    cfg = repo_config(
        org="org-a",
        namespace="code-api",
        repo=name if source == "registry" else "acme/api",
        git_dir=str(tmp_path / "clone.git"),
        git_remote=written.format(digest=name.split("/")[1]),
        git_branch="main",
        source=source,
    )
    assert not gitrepo.is_path_entry(cfg)
    reason = await bootstrap.clone_mirror(cfg)
    if "{digest}" in written:
        assert reason == UNREAD_REMOTE_REFUSAL
        with pytest.raises(gitrepo.GitError) as refused:
            await gitrepo.fetch(cfg.git_dir, cfg.git_remote, "main")
        assert str(refused.value) == UNREAD_REMOTE_REFUSAL and spawned == []
        return
    assert reason == ""
    await gitrepo.fetch(cfg.git_dir, cfg.git_remote, "main")
    handed = gitrepo.job_remote(cfg.git_remote)
    assert [argv.count(handed) for argv in spawned] == [1, 1]
    if source == "registry":
        assert handed == cfg.git_remote
        return
    assert handed == os.path.join(os.getcwd(), "acme", "api")
    assert all("acme/api" not in argv for argv in spawned)
    assert set(gitrepo.remote_access(handed)) == {"readonly"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "remote",
    [
        pytest.param(NOT_TAKEN[-1], id="an SSH URL with a password"),
        pytest.param(LONG_PORT, id="a port of 4,301 digits"),
    ],
)
@pytest.mark.parametrize("indexed", [False, True], ids=["not indexed yet", "indexed"])
async def test_the_clone_step_of_a_pass_writes_no_part_of_a_remote_no_job_starts_for(
    remote: str,
    indexed: bool,
    spawned: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Any,
) -> None:
    """Fails when the clone step of a pass, for an entry whose network remote
    `code.repo.add` does not take, writes a stage or a log line that holds a part of the
    remote, starts a job or leaves anything on the disk: it answers the fixed sentence,
    which an entry not indexed yet shows as its `error` stage and the log shows beside
    the entry's label."""
    import json
    import logging
    import os

    from server.code.app.index import bootstrap
    from server.code.domain.index import state
    from tests.unit.code_fixtures import repo_config

    writes: list[tuple[str, str, str]] = []

    class _State:
        async def get_state(self, org: str, ns: str, key: str) -> str:
            return "a" * 40 if indexed and key == "git_head" else ""

        async def set_state(
            self, org: str, ns: str, key: str, value: str, detail: str = ""
        ) -> None:
            writes.append((key, value, detail))

    monkeypatch.setattr(bootstrap, "_MIRROR_JOBS", {})
    cfg = repo_config(
        org="org-a",
        namespace="code-api",
        git_dir=str(tmp_path / "clone.git"),
        git_remote=remote,
    )
    with caplog.at_level(logging.DEBUG, logger="loom.code_index"):
        await bootstrap.clone_in_background(cfg, _State())
        job, _started = bootstrap._MIRROR_JOBS["clone", cfg.git_dir]
        assert await job == state.UNREAD_REMOTE_REFUSAL
        again = await bootstrap.clone_in_background(cfg, _State())
    assert again == (False, state.UNREAD_REMOTE_REFUSAL)
    shown = json.dumps({"reason": state.UNREAD_REMOTE_REFUSAL})
    assert writes == ([] if indexed else [(state.STAGE_KEY, "error", shown)])
    assert f"mirror clone of {cfg.label} failed: {state.UNREAD_REMOTE_REFUSAL}" in caplog.text
    for part in ("git.example", "made-up", "acme", "ssh://"):
        assert part not in caplog.text
    assert spawned == [] and os.listdir(tmp_path) == []


def _path_under_a_listed_directory(tmp_path: Any) -> tuple[Any, str]:
    """(a directory to list, a directory under it), both made, the first with its links
    resolved as the load of LOOM_CODE_LOCAL_ROOTS resolves them."""
    import os
    from pathlib import Path

    listed = Path(os.path.realpath(tmp_path)) / "srv"
    path = listed / "git" / "api"
    path.mkdir(parents=True)
    return listed, str(path)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "sandboxed"),
    [("registry", True), ("registry", False), ("config", False)],
    ids=["added by path, in the sandbox", "added by path, no sandbox", "an operator's"],
)
async def test_the_clone_step_of_a_pass_asks_the_check_of_no_path_on_the_server(
    source: str,
    sandboxed: bool,
    spawned: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """Fails when the clone step of a pass asks the check of a job's remote about an
    entry over a path on the server, or looks at the disk for what a job mounts on the
    event loop: a path names no network remote, and the clone finds its mount off the
    loop when it builds the job. Fails too when the job of such an entry is refused or
    given the network where it starts (an entry added by path in the sandbox under a
    listed directory, an operator's entry), or when a host without the sandbox starts a
    job for an entry added by path or answers another reason than that entry's own."""
    import threading
    from pathlib import Path

    from server.code.app.index import bootstrap, gitrepo, sandbox
    from server.code.domain.index.remote import path_repo_name
    from tests.unit.code_fixtures import repo_config

    class _State:
        async def get_state(self, org: str, ns: str, key: str) -> str:
            return ""

        async def set_state(
            self, org: str, ns: str, key: str, value: str, detail: str = ""
        ) -> None:
            return None

    on_loop, looked, asked, handed = threading.current_thread(), [], [], []
    access, check = gitrepo.remote_access, sandbox.unread_remote_refusal

    def _access(remote: str, *args: Any, **kwargs: Any) -> Any:
        looked.append(threading.current_thread() is on_loop)
        return access(remote, *args, **kwargs)

    def _check(job: Any) -> str:
        asked.append(job)
        return check(job)

    async def _sandboxed(argv: list[str], **_job: Any) -> Any:
        handed.append(argv)
        return sandbox.JobResult(0, b"", b"")

    listed, path = _path_under_a_listed_directory(tmp_path)
    monkeypatch.setattr(gitrepo, "remote_access", _access)
    monkeypatch.setattr(sandbox, "unread_remote_refusal", _check)
    monkeypatch.setattr(sandbox, "run_sandboxed", _sandboxed)
    monkeypatch.setattr(sandbox, "_available", sandboxed)
    monkeypatch.setattr(settings, "code_git_fetch_ledger_merges", False)
    monkeypatch.setattr(settings, "code_local_roots", str(listed) if sandboxed else "")
    cfg = repo_config(
        org="org-a",
        namespace="code-api",
        repo=path_repo_name(path),
        git_dir=str(tmp_path / "clone.git"),
        git_remote=path,
        source=source,
    )
    assert gitrepo.is_path_entry(cfg) == (source == "registry")
    reason = await bootstrap.staged_clone(cfg, _State())
    started = [argv[-2] for argv in (*spawned, *handed)]
    assert looked == [False]
    if source == "registry" and not sandboxed:
        assert reason == gitrepo.PATH_NOT_MOUNTED and asked == [] and started == []
        return
    assert reason == "" and started == [path]
    (job,) = asked
    assert job["readonly"] == [listed if sandboxed else Path(path)]
    assert "network" not in job and "network_git" not in job


@pytest.mark.asyncio
async def test_an_entry_another_instance_indexes_is_never_asked_for_its_remote(
    spawned: list[list[str]], monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """Fails when the check of a job's remote is asked for an entry another Loom
    instance indexes, for which this deployment runs no git: its clone and its fetch
    answer that it is indexed elsewhere, whatever its remote is, and the pass drops the
    entry and its `fetch` record before it fetches."""
    from server.code.app.index import bootstrap, ingest_pass, registry, sandbox, tier_health
    from server.code.domain.index.repos import INDEXED_ELSEWHERE
    from tests.unit.code_fixtures import repo_config

    asked: list[Any] = []
    forgotten: list[tuple[str, ...]] = []

    async def _not_erased(org: str, namespace: str) -> bool:
        return False

    async def _registered(cfg: Any) -> None:
        return None

    async def _forget(repo: Any, org: str, namespace: str, tiers: tuple[str, ...]) -> None:
        forgotten.append((org, namespace, *tiers))

    monkeypatch.setattr(sandbox, "unread_remote_refusal", lambda job: asked.append(job) or "")
    monkeypatch.setattr(ingest_pass.erasing, "being_erased", _not_erased)
    monkeypatch.setattr(registry, "ensure_registered", _registered)
    monkeypatch.setattr(tier_health, "forget", _forget)
    cfg = repo_config(
        org="org-a",
        namespace="code-api",
        git_dir=str(tmp_path / "clone.git"),
        git_remote="https://2001:db8::1/acme/api.git",
        git_branch="main",
        indexer="external",
    )
    assert await bootstrap.clone_mirror(cfg) == INDEXED_ELSEWHERE
    assert await bootstrap.fetch_mirror(cfg) == INDEXED_ELSEWHERE
    assert await ingest_pass._without_indexed_elsewhere([cfg]) == []
    assert forgotten == [("org-a", "code-api", "fetch")]
    assert asked == [] and spawned == []


@pytest.mark.asyncio
async def test_a_clone_refused_for_the_git_proxys_host_answers_its_own_fixed_reason(
    enforce: list[str],
    spawned: list[list[str]],
    git_proxy: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    from server.code.app.index import bootstrap
    from server.code.domain.index import state
    from tests.unit.code_fixtures import repo_config

    monkeypatch.setattr(settings, "outbound_hosts_implicit", False)
    cfg = repo_config(
        git_dir=str(tmp_path / "clone.git"), git_remote="https://hooks.example.com/acme/w.git"
    )
    reason = await bootstrap.clone_mirror(cfg)
    assert reason == state.EGRESS_PROXY_REFUSAL and git_proxy not in reason
    assert state.shown_clone_reason(reason) == reason and spawned == []


@pytest.mark.asyncio
async def test_a_refused_mirror_fetch_fails_alone_and_the_pass_goes_on(
    enforce: list[str], spawned: list[list[str]], tmp_path: Any
) -> None:
    """A shared mirror on an unlisted host fails its batched fetch with the fixed reason,
    and its entry's own fetch is a fetch failure; the mirror on a listed host fetches."""
    from server.code.app.index import pass_fetch
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.code.domain.index.state import EGRESS_REMOTE_REFUSAL
    from tests.unit.code_fixtures import repo_config

    def entries(name: str, host: str) -> list[Any]:
        (tmp_path / f"{name}.git").mkdir()
        return [
            repo_config(
                namespace=f"{name}-{branch}",
                git_dir=str(tmp_path / f"{name}.git"),
                git_remote=f"https://{host}/acme/{name}.git",
                git_branch=branch,
            )
            for branch in ("main", "next")
        ]

    refused, listed = entries("w", "unlisted.example.com"), entries("v", "hooks.example.com")
    result = CodeIngestResult()
    assert await pass_fetch.prefetch_mirrors([*refused, *listed], result) == 1
    assert result.errors == [f"mirror fetch {refused[0].git_dir}: {EGRESS_REMOTE_REFUSAL}"]
    assert [argv[-3:] for argv in spawned] == [
        [
            "https://hooks.example.com/acme/v.git",
            *(f"+refs/heads/{b}:refs/heads/{b}" for b in ("main", "next")),
        ]
    ]
    assert not await pass_fetch.fetch_entry(refused[0], refused[0].git_dir, None, result)
    assert result.tier_outcomes[("o", "w-main", "fetch")].endswith(EGRESS_REMOTE_REFUSAL)
    assert enforce == ["unlisted.example.com"] * 2 and len(spawned) == 1


@pytest.mark.asyncio
async def test_a_fetch_of_a_remote_code_repo_add_does_not_take_records_the_sentence_alone(
    spawned: list[list[str]], tmp_path: Any
) -> None:
    """Fails when a fetch starts for an entry whose network remote `code.repo.add` does
    not take, or when the `fetch` tier's record, its error line or its fix holds a part
    of the remote: the pass records the fixed sentence alone, and every other failure
    keeps its form, the step and the remote before the reason."""
    from datetime import UTC, datetime

    from server.code.app.index import pass_fetch
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.code.domain.index import tier_health
    from server.code.domain.index.state import UNREAD_REMOTE_REFUSAL
    from tests.unit.code_fixtures import repo_config

    (tmp_path / "api.git").mkdir()
    cfg = repo_config(
        org="org-a",
        namespace="code-api",
        git_dir=str(tmp_path / "api.git"),
        git_remote=NOT_TAKEN[0],
        git_branch="main",
    )
    result = CodeIngestResult()
    assert not await pass_fetch.fetch_entry(cfg, cfg.git_dir, None, result)
    assert result.errors == [f"fetch: {UNREAD_REMOTE_REFUSAL}"] and spawned == []
    outcome = result.tier_outcomes[("org-a", "code-api", "fetch")]
    assert outcome == UNREAD_REMOTE_REFUSAL
    record = tier_health.failed(None, "fetch", outcome, datetime(2026, 1, 1, tzinfo=UTC))
    assert record.kind == "egress"
    for text in (record.error, record.fix, tier_health.error_line(record.kind, record.error)):
        assert not any(part in text for part in ("git.example", "v1.made-up", "ssh://"))
    clone = CodeIngestResult()
    clone.fetch_failed(cfg, "clone", cfg.git_remote, UNREAD_REMOTE_REFUSAL)
    assert clone.tier_outcomes == {("org-a", "code-api", "fetch"): UNREAD_REMOTE_REFUSAL}
    other = CodeIngestResult()
    other.fetch_failed(cfg, "clone", cfg.git_remote, "git clone failed (exit 128)")
    assert other.tier_outcomes == {
        ("org-a", "code-api", "fetch"): f"clone {NOT_TAKEN[0]}: git clone failed (exit 128)"
    }


def test_an_outbound_host_refusal_reads_as_an_egress_failure_with_its_fix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fix names the sandbox only where the sandbox would run the job: under the git
    proxy setting it refuses network git, so a git job's one remedy is the list."""
    from datetime import UTC, datetime

    from server.code.domain.index import tier_health
    from server.code.domain.index.state import EGRESS_REFUSALS, UNCHECKED_NETWORK_REFUSAL

    sandbox = ", or run the workers where the sandbox runs."
    for proxy in ("", "http://gitproxy.acme.example:3128"):
        monkeypatch.setattr(settings, "code_git_proxy_url", proxy)
        for reason in EGRESS_REFUSALS:
            record = tier_health.failed(None, "fetch", f"GitError: {reason}", datetime.now(UTC))
            assert record.kind == "egress" and record.error.endswith(reason)
            assert "outbound_hosts_allowlist" in record.fix and "git proxy" not in record.fix
            if proxy and reason != UNCHECKED_NETWORK_REFUSAL:
                assert record.fix.endswith("List the host."), (proxy, reason)
            else:
                assert record.fix.endswith("List the host" + sandbox), (proxy, reason)
