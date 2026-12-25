"""The local embedding models' and local rerankers' files: pinned by revision and sha256,
fetched at the pin, and refused when what is on disk is not the pinned file. A missing
file whose download fails is logged once with the directory to copy in."""

from __future__ import annotations

import dataclasses
import email.message
import enum
import errno
import hashlib
import http.client
import io
import json
import logging
import os
import ssl
import subprocess
import sys
import tempfile
import threading
import types
import urllib.error
import urllib.request
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

import pytest

from server.core import hosts
from server.core.errors import EgressRefused
from server.embedding import local_models
from server.embedding.local_models import (
    EMBEDDERS,
    PINNED,
    PINNED_RERANKERS,
    RERANKERS,
    Listing,
    ModelFileMismatch,
    PinnedModel,
)
from server.settings import settings
from server.settings.catalog import (
    DEFAULT_LOCAL_RERANK_MODEL,
    LOCAL_EMBEDDING_MODELS,
    LOCAL_RERANK_MODELS,
    fastembed_installed,
)
from tests.unit.clock_fake import ManualClock
from tests.unit.no_egress import no_sockets
from tests.unit.not_public import NOT_PUBLIC, NotPublic, not_public, unfiltered_lines

_REPO = Path(__file__).resolve().parents[2]
_BODY = {"model.onnx": b"weights", "tokenizer.json": b"{}"}
_TOY = PinnedModel(
    revision="r1",
    files={name: hashlib.sha256(body).hexdigest() for name, body in _BODY.items()},
    max_input_tokens=512,
)


@pytest.fixture(autouse=True)
def _no_failed_download_logged(monkeypatch: pytest.MonkeyPatch) -> None:
    """The module logs a failed download once per process: each test starts with none."""
    monkeypatch.setattr(local_models, "_DOWNLOAD_FAILED_LOGGED", set())


@pytest.fixture
def toy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    """A pinned toy model under tmp_path; returns the URLs fetched."""
    fetched: list[str] = []

    def urlopen(url: str, timeout: float) -> io.BytesIO:
        fetched.append(url)
        return io.BytesIO(_BODY[url.split("/r1/", 1)[1]])

    monkeypatch.setitem(PINNED, "toy", _TOY)
    monkeypatch.setattr(local_models, "_source", lambda alias, family=None: "org/toy")
    monkeypatch.setattr(settings, "local_embedding_model_dir", str(tmp_path))
    monkeypatch.setattr(local_models._OPENER, "open", urlopen)
    return fetched


def test_every_local_alias_is_pinned_to_a_commit_and_file_hashes() -> None:
    assert set(PINNED) == set(LOCAL_EMBEDDING_MODELS)
    assert set(PINNED_RERANKERS) == set(LOCAL_RERANK_MODELS)
    for model in [*PINNED.values(), *PINNED_RERANKERS.values()]:
        assert len(model.revision) == 40 and all(len(sha) == 64 for sha in model.files.values())


def test_every_pinned_name_is_a_relative_path_inside_its_directory() -> None:
    for model in [*PINNED.values(), *PINNED_RERANKERS.values()]:
        for name in model.files:
            path = PurePosixPath(name)
            assert not path.is_absolute() and ".." not in path.parts and "\\" not in name


def test_a_token_budget_holds_a_text_at_the_input_limit() -> None:
    """A query cut to the limit, or a document at it, is always one inference."""
    for model in PINNED.values():
        assert model.max_batch_tokens is None or model.max_batch_tokens >= model.max_input_tokens


def test_a_query_lane_sits_beside_a_token_budget_and_holds_an_eighth_of_it_at_most() -> None:
    """A query on the lane runs beside one budget's inference, so the memory the guides
    give a process holds both: activations grow with the input and its square, so a query
    of an eighth of the budget holds at most an eighth of one budget's. A query is cut to
    the lane, so the lane is within the input limit. Qwen3's lane is the longest query
    the deployment guide times inside a search's bound beside a document at the input
    limit; a longer lane needs that timing again."""
    for model in PINNED.values():
        if model.query_lane_tokens is not None:
            assert model.max_batch_tokens is not None
            assert 8 * model.query_lane_tokens <= model.max_batch_tokens
            assert model.query_lane_tokens <= model.max_input_tokens
    assert PINNED["qwen3-0.6b"].query_lane_tokens == 96


def test_fastembed_knows_each_alias_source_and_files() -> None:
    """Also checked by the image build (`fetch`), where fastembed is installed."""
    pytest.importorskip("fastembed")
    local_models.check_listing()
    assert all("/" in local_models._source(alias) for alias in PINNED)
    assert all("/" in local_models._source(alias, RERANKERS) for alias in PINNED_RERANKERS)


@pytest.mark.parametrize("family", local_models.FAMILIES, ids=lambda f: f.label)
def test_a_file_fastembed_loads_but_the_pins_lack_is_refused(
    monkeypatch: pytest.MonkeyPatch, family: local_models.Family
) -> None:
    listing = {"model_file": "model.onnx", "additional_files": ["model.onnx_data"]}
    monkeypatch.setattr(
        local_models, "FAMILIES", (dataclasses.replace(family, pins={"toy": _TOY}),)
    )
    monkeypatch.setattr(local_models, "_described", lambda alias, family=None: listing)
    with pytest.raises(ModelFileMismatch, match=f"{family.label}:toy pins no .*model.onnx_data"):
        local_models.check_listing()


def test_missing_files_are_fetched_at_the_pinned_revision(toy: list[str], tmp_path: Path) -> None:
    where = local_models.model_dir("toy")
    assert where == tmp_path / "toy" / "r1"
    assert sorted(toy) == [
        "https://huggingface.co/org/toy/resolve/r1/model.onnx",
        "https://huggingface.co/org/toy/resolve/r1/tokenizer.json",
    ]
    assert (where / "model.onnx").read_bytes() == b"weights"
    local_models.model_dir("toy")
    assert len(toy) == 2  # checked on disk, not fetched again


def test_a_fetched_file_that_is_not_the_pinned_one_never_lands(
    toy: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setitem(_BODY, "model.onnx", b"other weights")
    with pytest.raises(ModelFileMismatch):
        local_models.model_dir("toy")
    assert list((tmp_path / "toy" / "r1").iterdir()) == []  # nor its temp file


def test_service_download_stages_only_unverified_bytes(
    toy: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    staging = tmp_path / "download"
    staging.mkdir()

    def observe(url: str, timeout: float) -> io.BytesIO:
        assert len(list(staging.glob("*.partial"))) == 1
        return io.BytesIO(_BODY[url.rsplit("/", 1)[1]])

    monkeypatch.setattr(local_models._OPENER, "open", observe)
    where = local_models.model_dir("toy", staging=staging)
    assert (where / "model.onnx").read_bytes() == b"weights"
    assert not list(staging.iterdir())


def test_a_download_cut_off_leaves_nothing_behind(
    toy: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class CutOff(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            raise ConnectionResetError("cut off")

    monkeypatch.setattr(local_models._OPENER, "open", lambda url, timeout: CutOff())
    with pytest.raises(ConnectionResetError):
        local_models.model_dir("toy")
    assert list((tmp_path / "toy" / "r1").iterdir()) == []


def _status(code: int, retry_after: str | None = None) -> urllib.error.HTTPError:
    headers = email.message.Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return urllib.error.HTTPError("https://huggingface.co/", code, "status", headers, None)


# The answers queued for each file before its body, and the pauses between them.
_Answers = tuple[dict[str, list[urllib.error.HTTPError]], ManualClock]


@pytest.fixture
def answers(toy: list[str], monkeypatch: pytest.MonkeyPatch) -> _Answers:
    """`model.onnx`'s answers before its file, an error each (raised in order), the
    requests in `toy`, and the pauses between them on a manual clock."""
    queued: dict[str, list[urllib.error.HTTPError]] = {"model.onnx": []}
    clock = ManualClock()

    def urlopen(url: str, timeout: float) -> io.BytesIO:
        toy.append(url)
        name = url.rsplit("/", 1)[1]
        if queued.get(name):
            raise queued[name].pop(0)
        return io.BytesIO(_BODY[name])

    monkeypatch.setattr(local_models._OPENER, "open", urlopen)
    monkeypatch.setattr(local_models.time, "sleep", clock.sleep)
    return queued, clock


def test_a_busy_host_is_asked_again_after_its_retry_after(
    toy: list[str], answers: _Answers
) -> None:
    queued, clock = answers
    queued["model.onnx"] = [_status(429, "3"), _status(503)]
    where = local_models.model_dir("toy")
    assert (where / "model.onnx").read_bytes() == b"weights"  # checked by its sha256
    assert sum(u.endswith("/model.onnx") for u in toy) == 3
    assert clock.sleeps == [3.0, 2.0]  # its Retry-After, then the backoff's second pause


def test_a_gateway_that_found_the_host_busy_or_slow_is_asked_again(
    toy: list[str], answers: _Answers
) -> None:
    queued, clock = answers
    queued["model.onnx"] = [_status(504), _status(502)]
    where = local_models.model_dir("toy")
    assert (where / "model.onnx").read_bytes() == b"weights"
    assert sum(u.endswith("/model.onnx") for u in toy) == 3
    assert clock.sleeps == [1.0, 2.0]  # no Retry-After: the backoff's pauses


def test_a_host_busy_every_time_is_asked_a_bounded_number_of_times(
    toy: list[str], answers: _Answers, tmp_path: Path
) -> None:
    queued, clock = answers
    queued["model.onnx"] = [_status(429, "600") for _ in range(5)]
    with pytest.raises(urllib.error.HTTPError, match="429"):
        local_models.model_dir("toy")
    assert sum(u.endswith("/model.onnx") for u in toy) == local_models._FETCH_ATTEMPTS
    assert clock.sleeps == [local_models._RETRY_PAUSE_MAX_S] * 2  # the Retry-After, capped
    assert not (tmp_path / "toy" / "r1" / "model.onnx").exists()


@pytest.mark.parametrize("code", [404, 500])
def test_any_other_status_is_raised_at_once(toy: list[str], answers: _Answers, code: int) -> None:
    queued, clock = answers
    queued["model.onnx"] = [_status(code), _status(code)]
    with pytest.raises(urllib.error.HTTPError, match=str(code)):
        local_models.model_dir("toy")
    assert sum(u.endswith("/model.onnx") for u in toy) == 1 and clock.sleeps == []


_NESTED = {"onnx/model.onnx": b"graph", "onnx/model.onnx_data": b"weights", "tokenizer.json": b"{}"}


@pytest.fixture
def nested(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    """A pinned toy model whose files sit in a subdirectory of its repository."""
    fetched: list[str] = []

    def urlopen(url: str, timeout: float) -> io.BytesIO:
        fetched.append(url)
        return io.BytesIO(_NESTED[url.split("/r1/", 1)[1]])

    pin = PinnedModel(
        revision="r1",
        files={name: hashlib.sha256(body).hexdigest() for name, body in _NESTED.items()},
        max_input_tokens=512,
    )
    monkeypatch.setitem(PINNED, "toy", pin)
    monkeypatch.setattr(local_models, "_source", lambda alias, family=None: "org/toy")
    monkeypatch.setattr(settings, "local_embedding_model_dir", str(tmp_path))
    monkeypatch.setattr(local_models._OPENER, "open", urlopen)
    return fetched


def test_a_file_in_a_subdirectory_is_fetched_into_it(nested: list[str], tmp_path: Path) -> None:
    where = local_models.model_dir("toy")
    assert "https://huggingface.co/org/toy/resolve/r1/onnx/model.onnx" in nested
    assert (where / "onnx" / "model.onnx").read_bytes() == b"graph"
    assert (where / "onnx" / "model.onnx_data").read_bytes() == b"weights"
    assert sorted(p.name for p in (where / "onnx").iterdir()) == ["model.onnx", "model.onnx_data"]


def test_a_file_in_a_subdirectory_is_staged_flat_and_lands_in_it(
    nested: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A service download stages each file's bytes in the staging directory itself, named
    by the file's own name, so `onnx/model.onnx` needs no `onnx` directory there."""
    staging = tmp_path / "download"
    staging.mkdir()
    staged: list[str] = []

    def observe(url: str, timeout: float) -> io.BytesIO:
        staged.extend(p.name for p in staging.iterdir())
        return io.BytesIO(_NESTED[url.split("/r1/", 1)[1]])

    monkeypatch.setattr(local_models._OPENER, "open", observe)
    where = local_models.model_dir("toy", staging=staging)
    assert (where / "onnx" / "model.onnx").read_bytes() == b"graph"
    assert (where / "onnx" / "model.onnx_data").read_bytes() == b"weights"
    # One partial at each download: `.<name>.<random>.partial`.
    assert sorted(n.rsplit(".", 2)[0] for n in staged) == [
        ".model.onnx",
        ".model.onnx_data",
        ".tokenizer.json",
    ]
    assert all(n.endswith(".partial") for n in staged)
    assert not list(staging.iterdir())


def test_a_cut_off_download_leaves_nothing_in_the_subdirectory(
    nested: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class CutOff(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            raise ConnectionResetError("cut off")

    monkeypatch.setattr(local_models._OPENER, "open", lambda url, timeout: CutOff())
    with pytest.raises(ConnectionResetError):
        local_models.model_dir("toy")
    assert list((tmp_path / "toy" / "r1" / "onnx").iterdir()) == []


def test_a_changed_file_on_disk_is_refused(toy: list[str], tmp_path: Path) -> None:
    where = local_models.model_dir("toy")
    (where / "model.onnx").write_bytes(b"tampered")
    with pytest.raises(ModelFileMismatch, match="model.onnx"):
        local_models.model_dir("toy")


_PAGE = "docs/operations/run-with-no-network.md"
_REFUSED = "huggingface.co is not on the outbound host allowlist (outbound_hosts_mode=enforce)"


def _line(model: str, where: Path, cause: str) -> str:
    """The line a failed download of `model`'s file into `where` logs for `cause`."""
    return (
        f"{model}: a model file is missing from {where} and its download failed ({cause}); "
        f"with no network, copy that directory in from a machine that has it ({_PAGE})"
    )


def _logged(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The module's own log lines, each an error."""
    records = [r for r in caplog.records if r.name == local_models.log.name]
    assert all(r.levelno == logging.ERROR for r in records)
    return [r.getMessage() for r in records]


def _fails_with(monkeypatch: pytest.MonkeyPatch, cause: BaseException) -> None:
    """Every download request raises `cause`."""

    def unreachable(url: str, timeout: float) -> io.BytesIO:
        raise cause

    monkeypatch.setattr(local_models._OPENER, "open", unreachable)


def _cut_short_by(monkeypatch: pytest.MonkeyPatch, cause: BaseException) -> None:
    """Every request is answered and the read of its response raises `cause`."""

    class CutShort(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            raise cause

    monkeypatch.setattr(local_models._OPENER, "open", lambda url, timeout: CutShort())


def _main_runs_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """`main` without fastembed: no listing check, and a fetched model is not run."""
    monkeypatch.setattr(local_models, "check_listing", lambda: None)
    for command, (family, _) in list(local_models._CHECKS.items()):
        monkeypatch.setitem(local_models._CHECKS, command, (family, lambda alias, where: None))


@pytest.fixture
def loopback_only(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """The outbound host check enforcing with the implicit listing off and no allowlist
    entry, and the download's own opener in place of the fixtures' stand-in; yields the
    hosts the check refused."""
    refused: list[str] = []
    monkeypatch.setattr(hosts, "_observers", [lambda host, component, mode: refused.append(host)])
    monkeypatch.setattr(settings, "outbound_hosts_mode", "enforce")
    monkeypatch.setattr(settings, "outbound_hosts_implicit", False)
    monkeypatch.setattr(settings, "outbound_hosts_allowlist", "")
    monkeypatch.setattr(
        local_models, "_OPENER", urllib.request.build_opener(local_models._EgressChecked)
    )
    hosts._allow_cache.clear()
    yield refused
    hosts._allow_cache.clear()


@pytest.mark.parametrize(
    "cause",
    [
        urllib.error.URLError("[Errno -3] Temporary failure in name resolution"),
        TimeoutError("timed out"),
        _status(404),
        # The request was sent and no response came: the library raises it unwrapped.
        http.client.RemoteDisconnected("Remote end closed connection without response"),
    ],
    ids=lambda cause: type(cause).__name__,
)
def test_a_failed_download_names_the_directory_to_copy_and_is_raised_unchanged(
    toy: list[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    cause: Exception,
) -> None:
    _fails_with(monkeypatch, cause)
    with caplog.at_level(logging.ERROR, logger=local_models.log.name):
        with pytest.raises(type(cause)) as raised:
            local_models.model_dir("toy")
    assert raised.value is cause  # not wrapped: callers test its type
    where = tmp_path / "toy" / "r1"
    assert _logged(caplog) == [_line("local:toy", where, f"{type(cause).__name__}: {cause}")]


def test_a_download_the_outbound_host_check_refused_is_logged_and_stays_an_egress_refusal(
    toy_reranker: list[str],
    loopback_only: list[str],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The reranker's unready note counts no provider failure for an `EgressRefused`
    (`server.memory.app.rerank._note_unready`), so the load raises that type itself."""
    with caplog.at_level(logging.ERROR, logger=local_models.log.name), no_sockets():
        with pytest.raises(EgressRefused) as raised:
            local_models.model_dir("toy", RERANKERS)
    assert type(raised.value) is EgressRefused and str(raised.value) == _REFUSED
    where = tmp_path / "rerank" / "toy" / "r2"
    assert _logged(caplog) == [_line("builtin:local:toy", where, f"EgressRefused: {_REFUSED}")]
    assert loopback_only == ["huggingface.co"] and toy_reranker == []


def test_a_failed_download_is_logged_once_per_model_and_error_type(
    toy: list[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A load is tried again at every embed: the second failure of a kind adds no line."""
    where = tmp_path / "toy" / "r1"
    first = _line("local:toy", where, "URLError: <urlopen error no route to host>")
    with caplog.at_level(logging.ERROR, logger=local_models.log.name):
        for _ in range(2):
            _fails_with(monkeypatch, urllib.error.URLError("no route to host"))
            with pytest.raises(urllib.error.URLError):
                local_models.model_dir("toy")
            with pytest.raises(urllib.error.URLError):
                local_models.tokenizer_dir("toy")
        assert _logged(caplog) == [first]
        _fails_with(monkeypatch, TimeoutError("timed out"))
        with pytest.raises(TimeoutError):
            local_models.model_dir("toy")
    assert _logged(caplog) == [first, _line("local:toy", where, "TimeoutError: timed out")]


async def test_an_embedder_whose_files_cannot_be_downloaded_names_the_directory_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The session loads on a thread of its own (`local._LOADS`), and every embed tries the
    load again: each raises the download's error, and the line is logged once."""
    from server.embedding.local import LocalEmbedder

    fastembed = types.ModuleType("fastembed")
    fastembed.TextEmbedding = object  # type: ignore[attr-defined]  # never built: no files
    monkeypatch.setitem(sys.modules, "fastembed", fastembed)
    monkeypatch.setattr(local_models, "_source", lambda alias, family=None: "org/bge")
    monkeypatch.setattr(settings, "local_embedding_model_dir", str(tmp_path))
    _fails_with(monkeypatch, urllib.error.URLError("no route to host"))
    embedder = LocalEmbedder("local")
    with caplog.at_level(logging.ERROR, logger=local_models.log.name):
        for _ in range(2):
            with pytest.raises(urllib.error.URLError):
                await embedder._ensure_loaded()
    where = tmp_path / "bge-small" / PINNED["bge-small"].revision
    cause = "URLError: <urlopen error no route to host>"
    assert _logged(caplog) == [_line("local:bge-small", where, cause)]


@pytest.mark.parametrize(
    "cause",
    [
        ConnectionResetError(errno.ECONNRESET, os.strerror(errno.ECONNRESET)),
        http.client.IncompleteRead(b"", 7),
        ssl.SSLError(1, "[SSL] record layer failure"),
    ],
    ids=lambda cause: type(cause).__name__,
)
def test_a_response_cut_short_names_the_directory_and_fetch_returns_1(
    toy: list[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    cause: Exception,
) -> None:
    """A connection lost after the request was sent is no `URLError`: the read raises the
    reset, the short response or the TLS error as it is."""
    _main_runs_nothing(monkeypatch)
    _cut_short_by(monkeypatch, cause)
    where = tmp_path / "toy" / "r1"
    line = _line("local:toy", where, f"{type(cause).__name__}: {cause}")
    with caplog.at_level(logging.ERROR, logger=local_models.log.name):
        assert local_models.main(["fetch", "toy"]) == 1
        assert _logged(caplog) == [line]
        with pytest.raises(type(cause)) as raised:
            local_models.model_dir("toy")
    assert raised.value is cause and _logged(caplog) == [line]
    assert list(where.iterdir()) == []


def test_each_model_and_family_logs_its_own_line_for_the_same_error_type(
    toy: list[str],
    toy_reranker: list[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The line is kept once per family and alias, not per error type alone: one model's
    failure does not silence another's line, nor an embedder's a reranker's of its name."""
    monkeypatch.setitem(PINNED, "toy-2", _TOY)
    _fails_with(monkeypatch, urllib.error.URLError("no route to host"))
    with caplog.at_level(logging.ERROR, logger=local_models.log.name):
        for _ in range(2):
            for alias, family in (("toy", EMBEDDERS), ("toy-2", EMBEDDERS), ("toy", RERANKERS)):
                with pytest.raises(urllib.error.URLError):
                    local_models.model_dir(alias, family)
    cause = "URLError: <urlopen error no route to host>"
    assert _logged(caplog) == [
        _line("local:toy", tmp_path / "toy" / "r1", cause),
        _line("local:toy-2", tmp_path / "toy-2" / "r1", cause),
        _line("builtin:local:toy", tmp_path / "rerank" / "toy" / "r2", cause),
    ]


@pytest.mark.parametrize("kind", NOT_PUBLIC)
def test_a_failure_where_diagnostics_are_not_public_leaves_the_line_to_a_public_one(
    toy: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: NotPublic
) -> None:
    """Under private work or a mirror-marked request the handlers drop the line: a key
    kept there would silence the line of every later failure."""
    lines = unfiltered_lines(monkeypatch, local_models.log)
    _fails_with(monkeypatch, urllib.error.URLError("no route to host"))
    with not_public(kind), pytest.raises(urllib.error.URLError):
        local_models.model_dir("toy")
    assert lines == []
    with pytest.raises(urllib.error.URLError):
        local_models.model_dir("toy")
    where = tmp_path / "toy" / "r1"
    assert lines == [_line("local:toy", where, "URLError: <urlopen error no route to host>")]


_TEMPORARY_FILE = tempfile.NamedTemporaryFile  # the library's, while a test replaces it


class _FullDisk:
    """A temporary file that takes no byte, as on a disk with no space left."""

    def __init__(self, **named: Any) -> None:
        self._file = _TEMPORARY_FILE(**named)
        self.name = self._file.name

    def __enter__(self) -> _FullDisk:
        return self

    def __exit__(self, *exc: object) -> None:
        self._file.close()

    def write(self, block: bytes) -> int:
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))


def _unwritable(**named: Any) -> Any:
    raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), named["dir"])


@pytest.mark.parametrize(
    ("temporary_file", "error"),
    [(_FullDisk, errno.ENOSPC), (_unwritable, errno.EACCES)],
    ids=["full-disk", "unwritable-directory"],
)
def test_a_failed_write_keeps_its_own_error_and_logs_no_copy_step(
    toy: list[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    temporary_file: Any,
    error: int,
) -> None:
    """The network answered: copying the directory in would not help, and the line would
    hide the disk's error. `main` lets it through with its traceback."""
    _main_runs_nothing(monkeypatch)
    monkeypatch.setattr(local_models.tempfile, "NamedTemporaryFile", temporary_file)
    with caplog.at_level(logging.ERROR, logger=local_models.log.name):
        with pytest.raises(OSError) as raised:
            local_models.model_dir("toy")
        assert raised.value.errno == error
        with pytest.raises(OSError) as raised:
            local_models.main(["fetch", "toy"])
        assert raised.value.errno == error
    assert not isinstance(raised.value, local_models._DOWNLOAD_ERRORS)
    assert _logged(caplog) == []
    assert list((tmp_path / "toy" / "r1").iterdir()) == []


def test_a_directory_that_cannot_be_made_keeps_its_own_error_and_logs_no_copy_step(
    toy_reranker: list[str], tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """`onnx/model.onnx` needs the directory `onnx`, and a file holds that name."""
    where = tmp_path / "rerank" / "toy" / "r2"
    where.mkdir(parents=True)
    (where / "onnx").write_bytes(b"")
    with caplog.at_level(logging.ERROR, logger=local_models.log.name):
        with pytest.raises(FileExistsError):
            local_models.model_dir("toy", RERANKERS)
    assert _logged(caplog) == []


@pytest.mark.parametrize("step", ["directory", "hash"])
def test_a_timeout_that_is_no_download_propagates_from_fetch_with_no_line(
    toy: list[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    step: str,
) -> None:
    """A model directory on a mount that timed out raises the type a stalled download
    does. No line was logged for it, so a return of 1 would print nothing at all."""
    _main_runs_nothing(monkeypatch)
    where = tmp_path / "toy" / "r1"
    timed_out = TimeoutError(errno.ETIMEDOUT, os.strerror(errno.ETIMEDOUT))

    def raises(*args: object, **named: object) -> None:
        raise timed_out

    if step == "hash":
        local_models.model_dir("toy")  # its files are on the disk: a load hashes them
        monkeypatch.setattr(local_models, "_sha256", raises)
    else:
        make = Path.mkdir
        monkeypatch.setattr(
            Path, "mkdir", lambda self, *a, **k: raises() if self == where else make(self, *a, **k)
        )
    with caplog.at_level(logging.ERROR, logger=local_models.log.name):
        with pytest.raises(TimeoutError) as raised:
            local_models.main(["fetch", "toy"])
    assert raised.value is timed_out and _logged(caplog) == []


@pytest.mark.parametrize("kind", NOT_PUBLIC)
def test_fetch_where_diagnostics_are_not_public_raises_the_failure_with_no_line(
    toy: list[str], monkeypatch: pytest.MonkeyPatch, kind: NotPublic
) -> None:
    """No line is logged there and no key is kept, so a return of 1 would print nothing:
    the failed download is raised."""
    _main_runs_nothing(monkeypatch)
    lines = unfiltered_lines(monkeypatch, local_models.log)
    cause = urllib.error.URLError("no route to host")
    _fails_with(monkeypatch, cause)
    with not_public(kind), pytest.raises(urllib.error.URLError) as raised:
        local_models.main(["fetch", "toy"])
    assert raised.value is cause and lines == []
    assert local_models._DOWNLOAD_FAILED_LOGGED == set()


def test_fetch_returns_1_for_a_failed_download_and_raises_nothing(
    toy: list[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _main_runs_nothing(monkeypatch)
    _fails_with(monkeypatch, urllib.error.URLError("no route to host"))
    with caplog.at_level(logging.ERROR, logger=local_models.log.name):
        assert local_models.main(["fetch", "toy"]) == 1
    where = tmp_path / "toy" / "r1"
    assert _logged(caplog) == [
        _line("local:toy", where, "URLError: <urlopen error no route to host>")
    ]
    assert capsys.readouterr().out == ""  # no directory is printed for a model not fetched


def test_fetch_with_only_loopback_listed_returns_1_and_opens_no_connection(
    toy: list[str],
    loopback_only: list[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`outbound_hosts_mode=enforce` with `outbound_hosts_implicit=false` and a file
    missing: the model host is refused before any lookup or connection."""
    _main_runs_nothing(monkeypatch)
    with caplog.at_level(logging.ERROR, logger=local_models.log.name), no_sockets():
        assert local_models.main(["fetch", "toy"]) == 1
    where = tmp_path / "toy" / "r1"
    assert _logged(caplog) == [_line("local:toy", where, f"EgressRefused: {_REFUSED}")]
    assert loopback_only == ["huggingface.co"] and list(where.iterdir()) == []


def test_files_already_on_disk_are_loaded_with_no_request_and_no_line(
    toy_tokenizer: list[str],
    loopback_only: list[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The directory copied in: a start with only loopback listed asks no host."""
    where = tmp_path / "toy" / "r2"
    where.mkdir(parents=True)
    for name, body in _TOKENIZER_BODY.items():
        (where / name).write_bytes(body)
    _main_runs_nothing(monkeypatch)
    with caplog.at_level(logging.DEBUG, logger=local_models.log.name), no_sockets():
        assert local_models.model_dir("toy") == where
        assert local_models.tokenizer_dir("toy") == where
        assert local_models.main(["fetch", "toy"]) == 0
    assert _logged(caplog) == [] and loopback_only == [] and toy_tokenizer == []
    assert capsys.readouterr().out.strip() == str(where)


# The fetch command, as Loom Lite's start runs it, less the two calls that need fastembed.
_FETCH_COMMAND = """
import sys
from server.embedding import local_models
local_models.check_listing = lambda: None
local_models._source = lambda alias, family=None: "org/model"
raise SystemExit(local_models.main(sys.argv[1:]))
"""


def test_the_fetch_command_writes_the_line_to_stderr_and_exits_1(tmp_path: Path) -> None:
    """Loom Lite's start drops the command's stdout and passes its stderr through, and
    the command configures no logging: the line must reach stderr, with no traceback
    under it."""
    models = tmp_path / "models"
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "PYTHONPATH": str(_REPO),
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "LOOM_ENV_FILE": "",
        "LOOM_LOCAL_EMBEDDING_MODEL_DIR": str(models),
        # The refusal comes before any lookup: the test asks no host.
        "LOOM_OUTBOUND_HOSTS_MODE": "enforce",
        "LOOM_OUTBOUND_HOSTS_IMPLICIT": "false",
        # Were the check broken, the request would go to this closed loopback port, which
        # the download connects through, and fail there instead of reaching the model host.
        "HTTPS_PROXY": "http://127.0.0.1:9",
    }
    if sys.platform == "win32":
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]  # Python does not start without it
    done = subprocess.run(
        [sys.executable, "-c", _FETCH_COMMAND, "fetch", "bge-small"],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    where = models / "bge-small" / PINNED["bge-small"].revision
    assert done.returncode == 1, done.stderr
    assert done.stdout == ""
    assert _line("local:bge-small", where, f"EgressRefused: {_REFUSED}") in done.stderr.splitlines()
    assert "Traceback" not in done.stderr


def test_a_checked_file_is_hashed_again_only_once_it_changed(
    toy: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rebuild builds its target embedder for each page it embeds: a model file of over
    a gigabyte is hashed once per process, once more after this process downloaded it,
    not once per page. One replaced since, even by a file of the same size, is hashed
    again and refused."""
    hashed: list[str] = []
    sha256 = local_models._sha256

    def counted(path: Path) -> str:
        hashed.append(path.name)
        return sha256(path)

    monkeypatch.setattr(local_models, "_sha256", counted)
    monkeypatch.setattr(local_models, "_VERIFIED", {})
    where = local_models.model_dir("toy")  # fetched, its hash checked as it downloads
    # Every later check an hour after the download; the first hashes each file once more.
    later = local_models.time.time_ns() + 3600 * 1_000_000_000
    monkeypatch.setattr(local_models.time, "time_ns", lambda: later)
    local_models.model_dir("toy")
    local_models.model_dir("toy")
    assert sorted(hashed) == ["model.onnx", "tokenizer.json"]
    hashed.clear()
    local_models._VERIFIED.clear()  # as in another process
    local_models.model_dir("toy")
    local_models.model_dir("toy")
    assert sorted(hashed) == ["model.onnx", "tokenizer.json"]
    swap = where / "swap"
    swap.write_bytes(b"WEIGHTS")  # the size of b"weights"
    swap.replace(where / "model.onnx")
    with pytest.raises(ModelFileMismatch, match="model.onnx"):
        local_models.model_dir("toy")
    assert sorted(hashed) == ["model.onnx", "model.onnx", "tokenizer.json"]


def test_on_windows_every_check_hashes_the_files(
    toy: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows reports the creation time as `st_ctime_ns`: a same-size rewrite with its
    mtime set back leaves the stat unchanged, so the stat is not trusted there."""
    hashed: list[str] = []
    sha256 = local_models._sha256

    def counted(path: Path) -> str:
        hashed.append(path.name)
        return sha256(path)

    monkeypatch.setattr(local_models, "_sha256", counted)
    monkeypatch.setattr(local_models, "_VERIFIED", {})
    local_models.model_dir("toy")  # fetched, its hash checked as it downloads
    monkeypatch.setattr(sys, "platform", "win32")
    local_models.model_dir("toy")
    local_models.model_dir("toy")
    assert sorted(hashed) == ["model.onnx", "model.onnx", "tokenizer.json", "tokenizer.json"]


def test_a_file_changed_just_before_a_check_is_hashed_at_every_check(
    toy: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The kernel stamps change times from a clock that ticks every few milliseconds, so a
    same-size rewrite within the tick of the last change keeps the stat: fails when the
    stat of a file changed less than two seconds before a check is trusted. Once the
    change is older, one more hash records it."""
    hashed: list[str] = []
    sha256 = local_models._sha256

    def counted(path: Path) -> str:
        hashed.append(path.name)
        return sha256(path)

    monkeypatch.setattr(local_models, "_sha256", counted)
    monkeypatch.setattr(local_models, "_VERIFIED", {})
    where = local_models.model_dir("toy")  # fetched, its hash checked as it downloads
    changed = [(where / name).stat().st_ctime_ns for name in ("model.onnx", "tokenizer.json")]
    now = [min(changed) + 1_900_000_000]
    monkeypatch.setattr(local_models.time, "time_ns", lambda: now[0])
    local_models.model_dir("toy")
    local_models.model_dir("toy")
    assert sorted(hashed) == ["model.onnx", "model.onnx", "tokenizer.json", "tokenizer.json"]
    hashed.clear()
    now[0] = max(changed) + 2_000_000_000
    local_models.model_dir("toy")
    local_models.model_dir("toy")
    assert sorted(hashed) == ["model.onnx", "tokenizer.json"]


def test_a_file_whose_change_time_is_whole_seconds_is_hashed_at_every_check(
    toy: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A filesystem that keeps change times in whole seconds keeps them through a same-size
    rewrite within that second: fails when such a stat is trusted."""
    hashed: list[str] = []
    sha256 = local_models._sha256

    def counted(path: Path) -> str:
        hashed.append(path.name)
        return sha256(path)

    monkeypatch.setattr(local_models, "_sha256", counted)
    monkeypatch.setattr(local_models, "_VERIFIED", {})
    local_models.model_dir("toy")  # fetched, its hash checked as it downloads
    # An hour after the download: the whole second alone makes each check hash.
    later = local_models.time.time_ns() + 3600 * 1_000_000_000
    monkeypatch.setattr(local_models.time, "time_ns", lambda: later)

    class Coarse:
        """`os` as `local_models` reads it, on a filesystem that keeps whole seconds."""

        def fstat(self, fd: int) -> Any:
            st = os.fstat(fd)
            fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_mode")
            whole = st.st_ctime_ns - st.st_ctime_ns % 1_000_000_000
            return types.SimpleNamespace(**{f: getattr(st, f) for f in fields}, st_ctime_ns=whole)

        def __getattr__(self, name: str) -> Any:
            return getattr(os, name)

    monkeypatch.setattr(local_models, "os", Coarse())
    local_models.model_dir("toy")
    local_models.model_dir("toy")
    assert sorted(hashed) == ["model.onnx", "model.onnx", "tokenizer.json", "tokenizer.json"]


def test_a_replacement_a_cached_stat_hides_is_hashed_and_refused(
    toy: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A network filesystem's client can answer a plain stat from attributes it cached for
    up to a minute, so a file another client replaced keeps its old stat there: fails when
    the check reads that stat (`os.stat`, which `Path.stat` calls) rather than an open
    descriptor's, whose open revalidates."""
    monkeypatch.setattr(local_models, "_VERIFIED", {})
    where = local_models.model_dir("toy")  # fetched, its hash checked as it downloads
    later = local_models.time.time_ns() + 3600 * 1_000_000_000
    monkeypatch.setattr(local_models.time, "time_ns", lambda: later)
    local_models.model_dir("toy")  # hashed once more, its stat recorded
    model = where / "model.onnx"
    cached, real = model.stat(), os.stat
    swap = where / "swap"
    swap.write_bytes(b"WEIGHTS")  # the size of b"weights"
    swap.replace(model)

    def stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        return cached if os.fspath(path) == str(model) else real(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat)
    with pytest.raises(ModelFileMismatch, match="model.onnx"):
        local_models.model_dir("toy")


_TOKENIZER_BODY = {
    "model.onnx": b"weights",
    "config.json": json.dumps({"max_position_embeddings": 512}).encode(),
    "special_tokens_map.json": b"{}",
    "tokenizer.json": b"{}",
    "tokenizer_config.json": json.dumps({"model_max_length": 512}).encode(),
}


def _pinned(body: dict[str, bytes], limit: int = 512) -> PinnedModel:
    files = {name: hashlib.sha256(data).hexdigest() for name, data in body.items()}
    return PinnedModel(revision="r2", files=files, max_input_tokens=limit)


@pytest.fixture
def toy_tokenizer(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    """A pinned toy model with tokenizer files; returns the file names fetched."""
    fetched: list[str] = []

    def urlopen(url: str, timeout: float) -> io.BytesIO:
        name = url.rsplit("/", 1)[1]
        fetched.append(name)
        return io.BytesIO(_TOKENIZER_BODY[name])

    monkeypatch.setitem(PINNED, "toy", _pinned(_TOKENIZER_BODY))
    monkeypatch.setattr(local_models, "_source", lambda alias, family=None: "org/toy")
    monkeypatch.setattr(settings, "local_embedding_model_dir", str(tmp_path))
    monkeypatch.setattr(local_models._OPENER, "open", urlopen)
    return fetched


def test_every_pin_carries_the_tokenizer_files() -> None:
    """fastembed reads them beside the ONNX file, a reranker's as an embedder's."""
    pins = [*PINNED.values(), *PINNED_RERANKERS.values()]
    assert all(set(local_models.TOKENIZER_FILES) <= set(m.files) for m in pins)


def test_the_tokenizer_directory_fetches_only_the_tokenizer_files(
    toy_tokenizer: list[str], tmp_path: Path
) -> None:
    where = local_models.tokenizer_dir("toy")
    assert where == tmp_path / "toy" / "r2"
    assert sorted(toy_tokenizer) == sorted(local_models.TOKENIZER_FILES)
    assert not (where / "model.onnx").exists()


def test_the_stated_limit_is_the_least_the_files_state(tmp_path: Path) -> None:
    (tmp_path / "config.json").write_text(json.dumps({"max_position_embeddings": 512}))
    (tmp_path / "tokenizer_config.json").write_text(json.dumps({"model_max_length": 256}))
    assert local_models.stated_input_limit(tmp_path) == 256
    (tmp_path / "tokenizer_config.json").write_text(
        json.dumps({"model_max_length": 10**30, "max_length": 384})
    )
    assert local_models.stated_input_limit(tmp_path) == 384


def test_fetch_refuses_a_pin_above_what_its_files_state_and_takes_one_below(
    toy_tokenizer: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Above it, the runtime would cut an input silently; below it, Loom cuts first."""
    stated_256 = {
        **_TOKENIZER_BODY,
        "tokenizer_config.json": json.dumps({"model_max_length": 256}).encode(),
    }
    monkeypatch.setitem(
        _TOKENIZER_BODY, "tokenizer_config.json", stated_256["tokenizer_config.json"]
    )
    monkeypatch.setattr(local_models, "check_listing", lambda: None)
    monkeypatch.setitem(
        local_models._CHECKS, "fetch", (local_models.EMBEDDERS, lambda alias, where: None)
    )
    monkeypatch.setitem(PINNED, "toy", _pinned(stated_256, limit=512))
    with pytest.raises(
        ModelFileMismatch, match="local:toy pins max_input_tokens 512 above the 256"
    ):
        local_models.main(["fetch", "toy"])
    for limit in (256, 128):
        monkeypatch.setitem(PINNED, "toy", _pinned(stated_256, limit=limit))
        assert local_models.main(["fetch", "toy"]) == 0


_RERANKER_BODY = {**_TOKENIZER_BODY, "onnx/model.onnx": b"cross-encoder weights"}
del _RERANKER_BODY["model.onnx"]


@pytest.fixture
def toy_reranker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    """A pinned toy reranker whose ONNX file sits in a directory; returns the paths fetched."""
    fetched: list[str] = []

    def urlopen(url: str, timeout: float) -> io.BytesIO:
        name = url.split("/resolve/r2/", 1)[1]
        fetched.append(name)
        return io.BytesIO(_RERANKER_BODY[name])

    monkeypatch.setitem(PINNED_RERANKERS, "toy", _pinned(_RERANKER_BODY))
    monkeypatch.setattr(local_models, "_source", lambda alias, family=None: "org/toy")
    monkeypatch.setattr(settings, "local_embedding_model_dir", str(tmp_path))
    monkeypatch.setattr(local_models._OPENER, "open", urlopen)
    return fetched


def test_a_rerankers_files_land_apart_from_the_embedders_with_their_directories(
    toy_reranker: list[str], tmp_path: Path
) -> None:
    where = local_models.model_dir("toy", RERANKERS)
    assert where == tmp_path / "rerank" / "toy" / "r2"
    assert "onnx/model.onnx" in toy_reranker
    assert (where / "onnx" / "model.onnx").read_bytes() == b"cross-encoder weights"
    assert not list((where / "onnx").glob(".*partial"))
    local_models.model_dir("toy", RERANKERS)
    assert len(toy_reranker) == len(_RERANKER_BODY)  # checked on disk, not fetched again


def test_fetch_reranker_checks_and_runs_each_reranker_named(
    toy_reranker: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ran: list[str] = []
    monkeypatch.setattr(local_models, "check_listing", lambda: None)
    monkeypatch.setitem(
        local_models._CHECKS,
        "fetch-reranker",
        (RERANKERS, lambda alias, where: ran.append(alias)),
    )
    assert local_models.main(["fetch-reranker", "toy"]) == 0
    assert ran == ["toy"]
    assert capsys.readouterr().out.strip().endswith("rerank/toy/r2")


def test_fetch_reranker_refuses_an_alias_that_is_not_pinned(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(local_models, "check_listing", lambda: None)
    assert local_models.main(["fetch-reranker", "bge-small"]) == 2
    assert "jina-v1-tiny" in capsys.readouterr().err


def test_the_embedder_check_names_the_models_directory_as_the_librarys_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Left to choose, fastembed makes a cache directory under the temporary directory,
    also for a model it only reads."""
    made: list[dict[str, str]] = []
    hf_id, dim = LOCAL_EMBEDDING_MODELS["bge-small"]

    class Embedding:
        def __init__(self, model_name: str, **paths: str) -> None:
            assert model_name == hf_id
            made.append(paths)

        def embed(self, texts: list[str]) -> list[list[float]]:
            return [[0.0] * dim for _ in texts]

    fastembed = types.ModuleType("fastembed")
    fastembed.TextEmbedding = Embedding  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fastembed", fastembed)
    local_models._embeds("bge-small", tmp_path)
    assert made == [{"specific_model_path": str(tmp_path), "cache_dir": str(tmp_path)}]


@pytest.mark.local_model
async def test_a_model_built_from_its_directory_leaves_no_cache_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """With the library itself, which settles its cache directory before it looks for the
    model's files: none is here, so each of the three loads fails after that."""
    if not fastembed_installed():
        why = "the local embedder's libraries are not installed (the local-embedder extra)"
        if os.environ.get("LOOM_TEST_REQUIRE_LOCAL_MODEL") == "1":
            pytest.fail(why)
        pytest.skip(why)
    from server.embedding import local_rerank
    from server.embedding.local import LocalEmbedder

    temporary, where = tmp_path / "tmp", tmp_path / "model"
    temporary.mkdir()
    where.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temporary))
    monkeypatch.delenv("FASTEMBED_CACHE_PATH", raising=False)
    monkeypatch.setattr(local_models, "model_dir", lambda alias, family=None: where)
    embedder = LocalEmbedder("local")
    monkeypatch.setattr(embedder, "_tokenizer", lambda: None)
    with pytest.raises(Exception, match="NO_SUCHFILE"):
        await embedder._ensure_loaded()
    with pytest.raises(Exception, match="NO_SUCHFILE"):
        local_rerank.load_model(sorted(PINNED_RERANKERS)[0], where, 1)
    with pytest.raises(Exception, match="NO_SUCHFILE"):
        local_models._embeds(sorted(PINNED)[0], where)
    assert list(temporary.iterdir()) == [] and list(where.iterdir()) == []


@pytest.mark.local_model
def test_the_library_runs_a_batch_as_its_first_score_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An inference stops between batches (`local_rerank.score`), which saves time only when
    the library reads a batch's passages and runs it as its first score is read. With the
    library's own cross-encoder, its ONNX run stood in for at 1 s a pair, an inference of
    six pairs in batches of two whose third batch would end past its deadline runs two
    batches and keeps their scores; a library that ran every batch first would run three."""
    if not fastembed_installed():
        why = "the local embedder's libraries are not installed (the local-embedder extra)"
        if os.environ.get("LOOM_TEST_REQUIRE_LOCAL_MODEL") == "1":
            pytest.fail(why)
        pytest.skip(why)
    import numpy as np
    from fastembed.common.onnx_model import OnnxOutputContext
    from fastembed.rerank.cross_encoder import TextCrossEncoder
    from fastembed.rerank.cross_encoder.onnx_text_cross_encoder import OnnxTextCrossEncoder

    from server.embedding import local_rerank

    clock = ManualClock(t=0.0)
    monkeypatch.setattr(local_rerank, "_clock", clock.monotonic)
    runs: list[list[str]] = []

    def _run(query: str, documents: list[str], **kwargs: object) -> OnnxOutputContext:
        runs.append(list(documents))
        clock.advance(len(documents))
        return OnnxOutputContext(model_output=np.ones(len(documents)))

    onnx = OnnxTextCrossEncoder.__new__(OnnxTextCrossEncoder)
    onnx.model = object()  # loaded
    monkeypatch.setattr(onnx, "onnx_embed", _run, raising=False)
    model = TextCrossEncoder.__new__(TextCrossEncoder)
    model.model = onnx
    passages = ["a", "b", "c", "d", "e", "f"]
    assert local_rerank.score(model, "q", passages, 2, until=4.5) == [1.0] * 4
    assert runs == [["a", "b"], ["c", "d"]]


def test_fetch_reranker_refuses_a_pin_other_than_what_its_files_state(
    toy_reranker: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """fastembed cuts a reranker's pair at the stated limit, with no cut of Loom's first,
    so a pin below it would name a limit the model never runs at."""
    monkeypatch.setattr(local_models, "check_listing", lambda: None)
    monkeypatch.setitem(local_models._CHECKS, "fetch-reranker", (RERANKERS, lambda a, w: None))
    monkeypatch.setitem(PINNED_RERANKERS, "toy", _pinned(_RERANKER_BODY, limit=1024))
    with pytest.raises(
        ModelFileMismatch, match="builtin:local:toy pins max_input_tokens 1024 above"
    ):
        local_models.main(["fetch-reranker", "toy"])
    monkeypatch.setitem(PINNED_RERANKERS, "toy", _pinned(_RERANKER_BODY, limit=256))
    with pytest.raises(ModelFileMismatch, match="pins max_input_tokens 256; its files state 512"):
        local_models.main(["fetch-reranker", "toy"])
    monkeypatch.setitem(PINNED_RERANKERS, "toy", _pinned(_RERANKER_BODY, limit=512))
    assert local_models.main(["fetch-reranker", "toy"]) == 0


class _CrossEncoder:
    """Stands in for fastembed's TextCrossEncoder: records how it is built and the batch
    size of each call, and scores a passage 1 when it names the model file."""

    made: list[dict[str, object]] = []
    batch_sizes: list[int] = []

    def __init__(
        self, model_name: str, specific_model_path: str, cache_dir: str, threads: int
    ) -> None:
        _CrossEncoder.made.append(
            {
                "model_name": model_name,
                "path": specific_model_path,
                "cache": cache_dir,
                "threads": threads,
            }
        )

    def rerank(self, query: str, documents: Iterable[str], batch_size: int = 64) -> list[float]:
        _CrossEncoder.batch_sizes.append(batch_size)
        return [float("model file" in d) for d in documents]


class _OneScore:
    """A cross-encoder that answers one score however many passages it reads."""

    def rerank(self, query: str, documents: Iterable[str], batch_size: int = 64) -> Iterator[float]:
        list(documents)
        yield 1.0


def test_fetch_reranker_refuses_a_model_that_answers_another_count_of_scores(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A model that answers one score for the check's two passages fails the image check
    as a model file that is not the pinned one, as one that ranks them wrongly does, not
    with the `ScoreCount` `local_rerank.score` raises for the count."""
    from server.embedding import local_rerank

    monkeypatch.setattr(local_rerank, "load_model", lambda alias, path, threads: _OneScore())
    monkeypatch.setattr("server.embedding.local.onnx_threads", lambda: 4)
    with pytest.raises(ModelFileMismatch, match="does not answer one score per pair") as caught:
        local_models._reranks(DEFAULT_LOCAL_RERANK_MODEL, tmp_path)
    assert isinstance(caught.value.__cause__, local_rerank.ScoreCount)
    assert str(caught.value.__cause__) == "1 scores for 2 passages"


class _RefusesInput:
    """A cross-encoder whose libraries refuse the input with their own ValueError."""

    def rerank(self, query: str, documents: Iterable[str], batch_size: int = 64) -> Iterator[float]:
        raise ValueError("the input ids are out of range")
        yield 0.0  # a generator, as the library's call is


def test_fetch_reranker_leaves_another_error_of_the_model_as_it_is(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Only the count of scores reads as a model file that is not the pinned one: another
    ValueError the model's libraries raise reaches the image build unchanged."""
    from server.embedding import local_rerank

    monkeypatch.setattr(local_rerank, "load_model", lambda alias, path, threads: _RefusesInput())
    monkeypatch.setattr("server.embedding.local.onnx_threads", lambda: 4)
    with pytest.raises(ValueError, match="the input ids are out of range") as raised:
        local_models._reranks(DEFAULT_LOCAL_RERANK_MODEL, tmp_path)
    assert raised.type is ValueError


@pytest.mark.parametrize(("threads", "batch"), [(4, 1), (8, 4)])
def test_fetch_reranker_scores_as_a_server_on_the_hosts_threads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, threads: int, batch: int
) -> None:
    """Built on the host's ONNX threads and scored in the batches a server on as many
    threads runs (`local_rerank.batch_for`): a pair at a time on four, four on eight."""
    cross = types.ModuleType("fastembed.rerank.cross_encoder")
    cross.TextCrossEncoder = _CrossEncoder  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fastembed", types.ModuleType("fastembed"))
    monkeypatch.setitem(sys.modules, "fastembed.rerank", types.ModuleType("fastembed.rerank"))
    monkeypatch.setitem(sys.modules, "fastembed.rerank.cross_encoder", cross)
    monkeypatch.setattr("server.embedding.local.onnx_threads", lambda: threads)
    monkeypatch.setattr(_CrossEncoder, "made", [])
    monkeypatch.setattr(_CrossEncoder, "batch_sizes", [])
    local_models._reranks("jina-v1-tiny", tmp_path)
    assert _CrossEncoder.made == [
        {
            "model_name": LOCAL_RERANK_MODELS["jina-v1-tiny"],
            "path": str(tmp_path),
            "cache": str(tmp_path),
            "threads": threads,
        }
    ]
    assert _CrossEncoder.batch_sizes == [batch]


class _Pooling(enum.StrEnum):
    CLS = "CLS"
    MEAN = "MEAN"
    LAST_TOKEN = "LAST_TOKEN"


@dataclass(frozen=True)
class _Source:
    hf: str


@pytest.fixture
def listing_stub(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """A stub fastembed whose registry is the returned list, as `add_custom_model` and
    `list_supported_models` keep it: a name it holds already is refused."""
    registry: list[dict[str, Any]] = []

    class TextEmbedding:
        @staticmethod
        def list_supported_models() -> list[dict[str, Any]]:
            return [dict(m) for m in registry]

        @staticmethod
        def add_custom_model(**kwargs: Any) -> None:
            if any(m["model"].lower() == kwargs["model"].lower() for m in registry):
                raise ValueError(f"Model {kwargs['model']} is already registered")
            registry.append(
                {
                    **kwargs,
                    "sources": {"hf": kwargs["sources"].hf},
                    "additional_files": [],
                }
            )

    fastembed = types.ModuleType("fastembed")
    fastembed.TextEmbedding = TextEmbedding  # type: ignore[attr-defined]
    described = types.ModuleType("fastembed.common.model_description")
    described.ModelSource = _Source  # type: ignore[attr-defined]
    described.PoolingType = _Pooling  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fastembed", fastembed)
    monkeypatch.setitem(sys.modules, "fastembed.common", types.ModuleType("fastembed.common"))
    monkeypatch.setitem(sys.modules, "fastembed.common.model_description", described)
    monkeypatch.setattr(local_models, "_REGISTERED", set())
    return registry


def test_a_model_fastembed_does_not_list_is_registered_once_from_its_pin(
    listing_stub: list[dict[str, Any]],
) -> None:
    threads = [
        threading.Thread(target=local_models.register, args=("arctic-m-v2",)) for _ in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    local_models.register("arctic-m-v2")
    (registered,) = listing_stub
    assert registered["model"] == LOCAL_EMBEDDING_MODELS["arctic-m-v2"][0] == "loom/arctic-m-v2"
    assert registered["dim"] == 768 and registered["normalization"] is True
    assert registered["pooling"] is _Pooling.CLS
    assert registered["model_file"] == "onnx/model.onnx" in PINNED["arctic-m-v2"].files
    assert local_models._source("arctic-m-v2") == "Snowflake/snowflake-arctic-embed-m-v2.0"


def test_a_listed_model_registers_nothing(listing_stub: list[dict[str, Any]]) -> None:
    for alias in ("bge-small", "qwen3-0.6b"):
        local_models.register(alias)
    assert listing_stub == []


def test_a_registered_model_is_loaded_by_loom_s_name_even_once_fastembed_lists_its_repository(
    listing_stub: list[dict[str, Any]],
) -> None:
    """fastembed's own description of the repository could load other files or pool
    another way than the pin was measured with; the name loaded is never that one."""
    source = PINNED["arctic-m-v2"].listing.source  # type: ignore[union-attr]
    listing_stub.append(
        {"model": source, "model_file": "onnx/model_int8.onnx", "pooling": _Pooling.MEAN}
    )
    local_models.register("arctic-m-v2")
    described = local_models._described("arctic-m-v2")
    assert described["model"] == "loom/arctic-m-v2"
    assert (described["model_file"], described["pooling"]) == ("onnx/model.onnx", _Pooling.CLS)


def test_a_model_loom_registers_has_a_name_no_repository_has() -> None:
    for alias, model in PINNED.items():
        if model.listing is not None:
            assert LOCAL_EMBEDDING_MODELS[alias][0] == f"loom/{alias}" != model.listing.source


def test_only_a_model_fastembed_does_not_list_carries_a_listing() -> None:
    assert {alias for alias, m in PINNED.items() if m.listing} == {"arctic-m-v2"}
    assert PINNED["arctic-m-v2"].listing == Listing(
        source="Snowflake/snowflake-arctic-embed-m-v2.0",
        model_file="onnx/model.onnx",
        pooling="CLS",
    )
