"""The hosted embedders' token count: cl100k exactly, from the file in TIKTOKEN_CACHE_DIR,
with no other count standing in. Where the encoding cannot load, a process serving one of
them refuses to start and `loom doctor` fails, naming the variable."""

from __future__ import annotations

import hashlib
import inspect
import os
import re
import shutil
import tempfile
from collections.abc import Iterator
from itertools import pairwise
from pathlib import Path

import pytest
import tiktoken
import tiktoken.load
import tiktoken.registry
import tiktoken_ext.openai_public

from server import boot
from server.cli import doctor
from server.embedding import _provider, embedder
from server.embedding._provider import EmbedderInputTooLarge, TokenEncoderUnavailable
from server.embedding.fake import FakeNGramEmbedder
from server.embedding.openai import OpenAIEmbedder
from server.settings import settings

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


def _cached_file() -> Path:
    """The cl100k file in tiktoken's cache directory as this process finds it."""
    where = os.environ.get("TIKTOKEN_CACHE_DIR", os.environ.get("DATA_GYM_CACHE_DIR"))
    return Path(where or Path(tempfile.gettempdir(), "data-gym-cache"), _provider.CL100K_FILE)


# Read before a test points TIKTOKEN_CACHE_DIR elsewhere.
CACHED = _cached_file()


@pytest.fixture
def fresh_load(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[list[str]]:
    """A first load of the encoding from `tmp_path` as TIKTOKEN_CACHE_DIR, empty, with no
    fetch: the fetches tried are listed, each failing as with no network."""
    fetched: list[str] = []

    def unreachable(blobpath: str) -> bytes:
        fetched.append(blobpath)
        raise OSError("Network is unreachable")

    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(tiktoken.load, "read_file", unreachable)
    monkeypatch.setattr(tiktoken.registry, "ENCODINGS", {})
    _provider._encoder.cache_clear()
    _provider._token_chars.cache_clear()
    yield fetched
    _provider._encoder.cache_clear()
    _provider._token_chars.cache_clear()


@pytest.mark.parametrize(("text", "tokens"), TEXTS.values(), ids=TEXTS.keys())
def test_the_count_is_cl100ks(monkeypatch: pytest.MonkeyPatch, text: str, tokens: int) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-real")
    assert _provider.count_tokens(text) == tokens
    assert OpenAIEmbedder(model="text-embedding-3-small", dim=3).count_tokens(text) == tokens


@pytest.mark.parametrize("text", [t for t, _ in TEXTS.values()], ids=TEXTS.keys())
def test_token_ends_are_the_character_offsets_of_the_counted_tokens(text: str) -> None:
    """One offset a token, ending at the text's end. A character split over two tokens ends
    in the second, so the first ends where the second starts."""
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
    shutil.copyfile(CACHED, tmp_path / _provider.CL100K_FILE)
    monkeypatch.setattr(settings, "outbound_hosts_mode", mode)
    assert _provider.encoder_refusal() is None
    assert _provider.count_tokens(TEXTS["english"][0]) == TEXTS["english"][1]
    assert fresh_load == []


def test_no_file_and_no_network_refuses_naming_the_variable(fresh_load: list[str]) -> None:
    refusal = _provider.encoder_refusal()
    assert refusal is not None and "TIKTOKEN_CACHE_DIR" in refusal
    assert "(OSError)" in refusal and _provider.CL100K_FILE in refusal
    assert fresh_load == [_provider.CL100K_URL]
    with pytest.raises(TokenEncoderUnavailable, match="TIKTOKEN_CACHE_DIR"):
        _provider.count_tokens("hello")


def test_a_fetch_the_allowlist_refuses_is_never_tried(
    fresh_load: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """tiktoken's own request is not one the outbound host check sees, so the check runs
    before it."""
    monkeypatch.setattr(settings, "outbound_hosts_mode", "enforce")
    refusal = _provider.encoder_refusal()
    assert refusal is not None and "outbound host allowlist" in refusal
    assert "TIKTOKEN_CACHE_DIR" in refusal and fresh_load == []


def test_a_file_that_does_not_match_the_pin_is_not_loaded(
    fresh_load: list[str], tmp_path: Path
) -> None:
    (tmp_path / _provider.CL100K_FILE).write_bytes(b"not the encoding")
    assert "TIKTOKEN_CACHE_DIR" in (_provider.encoder_refusal() or "")
    assert fresh_load == [_provider.CL100K_URL]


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
    with pytest.raises(RuntimeError, match="refusing to start: .*TIKTOKEN_CACHE_DIR"):
        boot.require_embedder()


@pytest.mark.usefixtures("openai_served")
def test_the_doctor_fails_naming_the_variable(fresh_load: list[str]) -> None:
    name, grade, detail = doctor._doctor_token_encoder_check(ch_ok=False)
    assert (name, grade) == ("token_encoder", doctor.FAIL)
    assert "TIKTOKEN_CACHE_DIR" in detail


@pytest.mark.usefixtures("openai_served")
def test_the_doctor_passes_a_loaded_encoding() -> None:
    assert doctor._doctor_token_encoder_check(ch_ok=False) == (
        "token_encoder",
        doctor.PASS,
        "cl100k loaded for text-embedding-3-large",
    )


def test_the_doctor_grades_the_saved_configurations_embedder(
    fresh_load: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A saved configuration serving an OpenAI model counts with cl100k, whatever the
    environment names."""
    from server.cli.doctor import _Served
    from server.embedding.embedder import SavedEmbedder

    monkeypatch.setattr(settings, "embedding_model", "fake-ngram-3072")
    served = _Served(False, SavedEmbedder("text-embedding-3-large", None))
    monkeypatch.setattr(doctor, "_doctor_models_served", lambda: served)
    assert doctor._doctor_token_encoder_check(ch_ok=True)[1] == doctor.FAIL
    assert doctor._doctor_token_encoder_check(ch_ok=False)[1] == doctor.PASS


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
    assert hashlib.sha256(CACHED.read_bytes()).hexdigest() == pin
