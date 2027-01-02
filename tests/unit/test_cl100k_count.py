"""The hosted embedders' token count: cl100k exactly, from the file in TIKTOKEN_CACHE_DIR,
with no other count standing in. Where the encoding cannot load, a process serving one of
them refuses to start, `loom doctor` fails, naming the variable, `loom code backfill --embed`
refuses before it indexes, a unit session stops at its start, naming the fetch, and
`make cl100k` fails after its fetch, naming a writable directory."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import os
import re
import shutil
import sys
from collections.abc import Iterator
from itertools import pairwise
from pathlib import Path

import pytest
import tiktoken
import tiktoken_ext.openai_public

from server import boot
from server.cli import doctor
from server.core.token_counter import TokenEnds
from server.embedding import _provider, embedder
from server.embedding._provider import EmbedderInputTooLarge, TokenEncoderUnavailable
from server.embedding.bedrock import BedrockEmbedder
from server.embedding.compatible import CompatibleEmbedder
from server.embedding.fake import FakeNGramEmbedder
from server.embedding.gemini import GeminiEmbedder
from server.embedding.local import LocalEmbedder
from server.embedding.openai import OpenAIEmbedder
from server.settings import settings
from tests._inner_run import run_inner
from tests.unit import conftest as unit_conftest
from tests.unit.clock_fake import ManualClock
from tests.unit.test_cli_backfill_second_pass import _backfill
from tests.unit.test_cli_code_backfill_fake_embedder import _world

ROOT = Path(__file__).resolve().parents[2]

# Each text's cl100k count, as the OpenAI embeddings API counts its input. A special
# token's spelling is plain text there.
TEXTS = {
    "english": ("Loom keeps each agent's memory in ClickHouse, scoped by org and namespace.", 17),
    "chinese": ("记忆系统保存每个用户的偏好和决定。", 17),
    "japanese": ("記憶はユーザーごとの好みと決定を保存します。", 23),
    "emoji": ("Shipped 🚀🎉 on time 👍🏽", 15),
    "mixed": ("Release v1.4 ships 检索 faster: 速度は2倍 🚀 (see §3).", 26),
    "special": ("a <|endoftext|> b", 8),
}


# Where tiktoken keeps the pinned file, read before a test points TIKTOKEN_CACHE_DIR
# elsewhere. A unit session does not start without it there (conftest).
CACHED = _provider.cl100k_path()
# The reasons `cl100k_missing` gives: an empty cache variable's carries its own fix, a
# missing file's the caller's.
EMPTY = "{} is set empty, so tiktoken keeps no cl100k file: unset it or name a directory"
NO_FILE = "no file matching the cl100k pin at {}: {}"


@pytest.mark.parametrize(("text", "tokens"), TEXTS.values(), ids=TEXTS.keys())
def test_the_count_is_cl100ks(monkeypatch: pytest.MonkeyPatch, text: str, tokens: int) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-real")
    assert _provider.count_tokens(text) == tokens
    assert OpenAIEmbedder(model="text-embedding-3-small", dim=3).count_tokens(text) == tokens


@pytest.mark.parametrize("text", [t for t, _ in TEXTS.values()], ids=TEXTS.keys())
def test_token_ends_are_the_character_offsets_of_the_counted_tokens(text: str) -> None:
    """One offset a token, ending at the text's end. A character split over two tokens
    counts in the first, which holds its first byte, so the second ends where the first
    does."""
    ends = _provider.token_ends(text)
    assert len(ends) == _provider.count_tokens(text) and ends[-1] == len(text)
    assert all(a <= b for a, b in pairwise([0, *ends]))
    if text.isascii():
        enc = tiktoken.get_encoding("cl100k_base")
        tokens = [enc.decode([t]) for t in enc.encode_ordinary(text)]
        assert [text[a:b] for a, b in pairwise([0, *ends])] == tokens


def test_a_surrogate_pair_in_two_code_points_gives_no_token_ends() -> None:
    """The encoding reads the pair as one character, so no offset in the text matches the
    tokens: a chunker counts its windows instead."""
    assert _provider.token_ends("a\ud83d\ude00b") == []


@pytest.mark.parametrize("mode", ["off", "enforce"])
def test_the_pinned_file_in_the_cache_directory_loads_with_no_network(
    fresh_load: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str
) -> None:
    """The image's case: the file is in TIKTOKEN_CACHE_DIR, and nothing is fetched, in any
    outbound host mode."""
    assert CACHED is not None
    shutil.copyfile(CACHED, tmp_path / _provider.CL100K_FILE)
    monkeypatch.setattr(settings, "outbound_hosts_mode", mode)
    assert _provider.encoder_refusal() is None
    assert _provider.count_tokens(TEXTS["english"][0]) == TEXTS["english"][1]
    assert fresh_load == []


def test_no_file_and_no_network_refuses_naming_the_variable(fresh_load: list[str]) -> None:
    refusal = str(_provider.encoder_refusal())
    assert "TIKTOKEN_CACHE_DIR" in refusal
    assert "(OSError)" in refusal and _provider.CL100K_FILE in refusal
    assert fresh_load == [_provider.CL100K_URL]
    with pytest.raises(TokenEncoderUnavailable, match="TIKTOKEN_CACHE_DIR"):
        _provider.count_tokens("hello")


def test_a_failed_load_is_answered_from_memory_until_it_may_try_again(
    fresh_load: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each count under an encoding that does not load would read and fetch the file again,
    on the calling thread, which is the event loop for a size check."""
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(_provider.time, "monotonic", clock.monotonic)
    for _ in range(3):
        with pytest.raises(TokenEncoderUnavailable, match="TIKTOKEN_CACHE_DIR"):
            _provider.count_tokens("hello")
    assert fresh_load == [_provider.CL100K_URL]
    clock.advance(_provider.RELOAD_AFTER_S - 1)
    assert _provider.encoder_refusal() is not None and len(fresh_load) == 1
    clock.advance(1)
    assert _provider.encoder_refusal() is not None and len(fresh_load) == 2


def test_a_fetch_the_allowlist_refuses_is_never_tried(
    fresh_load: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """tiktoken's own request is not one the outbound host check sees, so the check runs
    before it."""
    monkeypatch.setattr(settings, "outbound_hosts_mode", "enforce")
    refusal = str(_provider.encoder_refusal())
    assert "outbound host allowlist" in refusal
    assert "TIKTOKEN_CACHE_DIR" in refusal and fresh_load == []


def test_a_file_that_does_not_match_the_pin_is_not_loaded(
    fresh_load: list[str], tmp_path: Path
) -> None:
    (tmp_path / _provider.CL100K_FILE).write_bytes(b"not the encoding")
    assert "TIKTOKEN_CACHE_DIR" in str(_provider.encoder_refusal())
    assert fresh_load == [_provider.CL100K_URL]


def test_a_unit_session_without_the_file_stops_at_its_start_naming_the_fetch(
    tmp_path: Path,
) -> None:
    """One line before any test runs, under xdist too, whose controller checks before it
    starts a worker."""
    env = {**os.environ, "TIKTOKEN_CACHE_DIR": str(tmp_path)}
    env.pop("PYTEST_ADDOPTS", None)
    case = "tests/unit/test_embedder_key_refusal.py::test_an_environment_key_lets_it_start"
    flags = ["-n", "2", "-p", "no:randomly", "-p", "no:cacheprovider", "-q"]
    result = run_inner([sys.executable, "-m", "pytest", case, *flags], cwd=ROOT, env=env)
    assert result.returncode == pytest.ExitCode.USAGE_ERROR, result.stdout + result.stderr
    (line,) = [line for line in result.stderr.splitlines() if line.startswith("ERROR: ")]
    assert str(tmp_path / _provider.CL100K_FILE) in line
    assert "`make cl100k`" in line
    assert not re.search(r"\b(passed|failed|errors?)\b", result.stdout), result.stdout


def test_a_file_that_does_not_match_the_pin_stops_the_session_naming_the_fetch(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    """A truncated download or another file at the path is not the file tiktoken loads."""
    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(tmp_path))
    (tmp_path / _provider.CL100K_FILE).write_bytes(b"not the encoding")
    with pytest.raises(pytest.UsageError, match="no file matching the cl100k pin") as stopped:
        unit_conftest.pytest_sessionstart(request.session)
    assert str(tmp_path / _provider.CL100K_FILE) in str(stopped.value)
    assert "`make cl100k`" in str(stopped.value)


@pytest.mark.parametrize("variable", ["TIKTOKEN_CACHE_DIR", "DATA_GYM_CACHE_DIR"])
def test_a_cache_directory_set_empty_stops_the_session_naming_the_variable(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, variable: str
) -> None:
    """tiktoken then keeps no file and fetches it at each load, so no fetch first helps. It
    reads DATA_GYM_CACHE_DIR only where TIKTOKEN_CACHE_DIR is not set."""
    monkeypatch.delenv("TIKTOKEN_CACHE_DIR", raising=False)
    monkeypatch.setenv(variable, "")
    with pytest.raises(pytest.UsageError) as stopped:
        unit_conftest.pytest_sessionstart(request.session)
    assert str(stopped.value) == EMPTY.format(variable)


@pytest.mark.parametrize(
    ("environment", "reason"),
    [
        ({"TIKTOKEN_CACHE_DIR": ""}, EMPTY.format("TIKTOKEN_CACHE_DIR")),
        ({"DATA_GYM_CACHE_DIR": ""}, EMPTY.format("DATA_GYM_CACHE_DIR")),
        ({"TIKTOKEN_CACHE_DIR": "{tmp}"}, NO_FILE.format("{tmp}/{file}", "the caller's fix")),
    ],
    ids=["tiktoken-empty", "data-gym-empty", "no-file"],
)
def test_a_missing_file_names_the_callers_fix_and_an_empty_variable_its_own(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, environment: dict[str, str], reason: str
) -> None:
    """A fetch helps only where tiktoken keeps the file, which it does not where a cache
    variable it reads is set empty."""
    monkeypatch.delenv("TIKTOKEN_CACHE_DIR", raising=False)
    monkeypatch.delenv("DATA_GYM_CACHE_DIR", raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value.format(tmp=tmp_path))
    want = reason.format(tmp=tmp_path, file=_provider.CL100K_FILE)
    assert _provider.cl100k_missing("the caller's fix") == want


@pytest.mark.parametrize(
    ("cache", "reason"),
    [
        ("present", None),
        (
            "missing",
            NO_FILE.format("{cache}/{file}", "name a writable directory in TIKTOKEN_CACHE_DIR"),
        ),
        ("empty", EMPTY.format("TIKTOKEN_CACHE_DIR")),
    ],
    ids=["present", "missing", "empty"],
)
def test_make_cl100k_exits_0_with_the_file_and_names_the_fix_without_it(
    tmp_path: Path, cache: str, reason: str | None
) -> None:
    """The target with a stand-in interpreter that runs this one for the check and exits 0
    for the fetch, as unit tests reach no network, and as tiktoken's fetch does where it
    cannot write the file. Each parameter is a make run of its own: the target is what is
    checked."""
    make = shutil.which("make") or pytest.skip("needs make")
    python = tmp_path / "python"
    python.write_text(
        f'#!/bin/sh\ncase "$2" in *get_encoding*) exit 0 ;; esac\nexec "{sys.executable}" "$@"\n'
    )
    python.chmod(0o755)
    where = tmp_path / "cache"
    where.mkdir()
    if cache == "present":
        assert CACHED is not None
        shutil.copyfile(CACHED, where / _provider.CL100K_FILE)
    env = {k: v for k, v in os.environ.items() if k not in {"MAKEFLAGS", "MFLAGS", "MAKELEVEL"}}
    env["TIKTOKEN_CACHE_DIR"] = "" if cache == "empty" else str(where)
    result = run_inner([make, "cl100k", f"PYTHON={python}"], cwd=ROOT, env=env)
    output = result.stdout + result.stderr
    if reason is None:
        assert (result.returncode, result.stderr) == (0, ""), output
        return
    # Make exits 2 when a recipe line fails, naming the line's own code.
    assert result.returncode == 2 and "Error 1" in result.stderr, output
    want = reason.format(cache=where, file=_provider.CL100K_FILE)
    assert result.stderr.splitlines()[0] == want, output


@pytest.fixture
def openai_served(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The environment serves an OpenAI model and holds its key."""
    monkeypatch.setattr(settings, "embedding_model", "text-embedding-3-large")
    monkeypatch.setattr(settings, "embedding_provider", "")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-real")
    yield
    embedder.reset()


@pytest.mark.usefixtures("openai_served")
def test_a_process_serving_a_cl100k_embedder_refuses_to_start_without_it(
    fresh_load: list[str],
) -> None:
    with pytest.raises(TokenEncoderUnavailable, match="TIKTOKEN_CACHE_DIR"):
        boot.require_embedder()


@pytest.mark.usefixtures("openai_served")
def test_the_doctor_fails_naming_the_variable(fresh_load: list[str]) -> None:
    name, grade, detail = doctor._doctor_token_encoder_check(ch_ok=False)
    assert (name, grade) == ("token_encoder", doctor.FAIL)
    assert "TIKTOKEN_CACHE_DIR" in detail


@pytest.mark.usefixtures("openai_served")
def test_a_backfill_that_embeds_refuses_before_it_indexes(
    fresh_load: list[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Each chunk's count would fail and the chunk be stored as a stub, and the credential
    check lets the embedder through, as its failed call refuses no credential. Fails with
    the backfill checking only the fake embedder and the credentials: every batch is indexed
    and the run exits 0."""
    plan, phases = _world(monkeypatch, tmp_path, OpenAIEmbedder(model="text-embedding-3-large"))
    assert _backfill(embed=True) == 2
    (line,) = capsys.readouterr().err.strip().splitlines()
    assert line == str(_provider.encoder_refusal())
    assert "TIKTOKEN_CACHE_DIR" in line and fresh_load == [_provider.CL100K_URL]
    assert plan["batches"] == [] and phases == []


@pytest.mark.usefixtures("openai_served")
def test_background_work_holds_on_an_encoding_that_does_not_load(
    fresh_load: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An embedder that cannot count sends nothing, and answers its probe as a provider that
    does not answer: a knowledge pass finds the embedder down and holds, and the memory
    embedding drain holds its rows rather than split the batch and spend each row's
    attempt. Fails with the refusal read as the provider's answer."""
    from server.embedding.outage import Outage
    from server.knowledge.app import dependency_checks
    from server.memory.workers import embedding as drain

    emb = OpenAIEmbedder(model="text-embedding-3-small", dim=3)
    monkeypatch.setattr("server.embedding.get_embedder", lambda: emb)
    assert asyncio.run(dependency_checks.down("embedder"))
    out: list[tuple[list[float] | None, str]] = []
    with pytest.raises(TokenEncoderUnavailable, match="TIKTOKEN_CACHE_DIR"):
        asyncio.run(drain._embed_batch(emb, ["a", "b"], out, outage := Outage()))
    assert out == [] and outage.down


@pytest.mark.usefixtures("openai_served")
def test_the_doctor_passes_a_loaded_encoding() -> None:
    assert doctor._doctor_token_encoder_check(ch_ok=False) == (
        "token_encoder",
        doctor.PASS,
        "cl100k loaded for text-embedding-3-large",
    )


@pytest.mark.parametrize(
    ("environment", "saved", "grade"),
    [
        (("fake-ngram-3072", ""), ("text-embedding-3-large", "openai"), doctor.FAIL),
        (("fake-ngram-3072", ""), ("nomic-embed-text", "compatible"), doctor.FAIL),
        (("nomic-embed-text", "compatible"), ("local:bge-base", "local"), doctor.PASS),
    ],
    ids=["saved-openai", "saved-compatible", "saved-local-over-compatible"],
)
def test_the_doctor_grades_the_saved_configurations_embedder_by_its_own_provider(
    fresh_load: list[str],
    monkeypatch: pytest.MonkeyPatch,
    environment: tuple[str, str],
    saved: tuple[str, str],
    grade: str,
) -> None:
    """The server applies the saved configuration's model and provider before its check,
    so a compatible model, whose name implies no provider, counts with cl100k there and a
    saved local model does not, whatever the environment names. With ClickHouse unread
    the environment's embedder is graded."""
    from server.cli.doctor import _Served
    from server.embedding.embedder import SavedEmbedder

    monkeypatch.setattr(settings, "embedding_model", environment[0])
    monkeypatch.setattr(settings, "embedding_provider", environment[1])
    served = _Served(False, SavedEmbedder(*saved, None))
    monkeypatch.setattr(doctor, "_doctor_models_served", lambda: served)
    assert doctor._doctor_token_encoder_check(ch_ok=True)[1] == grade
    unread = doctor.FAIL if environment[1] == "compatible" else doctor.PASS
    assert doctor._doctor_token_encoder_check(ch_ok=False)[1] == unread


def test_the_fake_embedder_counts_four_characters_a_token_and_reads_no_file(
    fresh_load: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default model starts, and counts, with no tokenizer file and no network."""
    monkeypatch.setattr(settings, "embedding_model", "fake-ngram-3072")
    boot.require_embedder()
    assert doctor._doctor_token_encoder_check(ch_ok=False)[1] == doctor.PASS
    assert FakeNGramEmbedder(dim=16).count_tokens("x" * 400) == 101
    assert fresh_load == []


def test_the_size_check_refuses_one_token_past_the_limit() -> None:
    """Each " word" is one cl100k token."""
    text = " word" * 100
    assert _provider.check_size(text, 100, "m") == 100
    with pytest.raises(EmbedderInputTooLarge, match="input is 101 tokens; m max is 100"):
        _provider.check_size(text + " word", 100, "m")


def test_the_image_carries_the_pinned_file_where_the_server_reads_it() -> None:
    """The Dockerfile's pin is tiktoken's and the server's, the file it checks is the one
    tiktoken looks up, and the runtime reads the directory the file is copied to."""
    dockerfile = (ROOT / "Dockerfile").read_text()
    (pin,) = re.findall(r"^ARG CL100K_SHA256=(\w+)$", dockerfile, re.M)
    (checked,) = re.findall(r"  /tiktoken/(\w+)\\n", dockerfile)
    (copied,) = re.findall(r"^COPY --from=cl100k /tiktoken (\S+)$", dockerfile, re.M)
    assert pin == _provider.CL100K_SHA256 and checked == _provider.CL100K_FILE
    assert re.search(rf"^\s+TIKTOKEN_CACHE_DIR={re.escape(copied)}\s*$", dockerfile, re.M)
    tiktokens = inspect.getsource(tiktoken_ext.openai_public.cl100k_base)
    assert f'"{_provider.CL100K_URL}"' in tiktokens and f'"{pin}"' in tiktokens
    assert CACHED is not None and hashlib.sha256(CACHED.read_bytes()).hexdigest() == pin


def test_the_cl100k_providers_are_those_whose_embedder_counts_with_it() -> None:
    """The boot and the doctor read CL100K_PROVIDERS, the chunker an embedder's token ends
    (`Cl100kCount`): both name the same embedders, of every provider `provider_for`
    accepts."""
    classes = {
        "openai": OpenAIEmbedder,
        "compatible": CompatibleEmbedder,
        "gemini": GeminiEmbedder,
        "bedrock": BedrockEmbedder,
        "local": LocalEmbedder,
        "fake": FakeNGramEmbedder,
    }
    for provider in classes:
        assert embedder.provider_for("any-model", provider) == provider
    # A new provider changes this list, and then needs its class above.
    listed = r"one of: fake, local, openai, gemini, compatible, bedrock \("
    with pytest.raises(ValueError, match=listed):
        embedder.provider_for("any-model", "another")
    counting = {p for p, cls in classes.items() if issubclass(cls, _provider.Cl100kCount)}
    assert counting == {p for p, cls in classes.items() if issubclass(cls, TokenEnds)}
    assert counting == embedder.CL100K_PROVIDERS
