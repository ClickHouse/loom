"""Every client a Java unit test builds names its token, the empty one where the case
sends none: a client built with no token option reads `LOOM_API_KEY` from the machine
that runs the suite and sends it with every request. The live suites, which carry an
`@EnabledIfEnvironmentVariable` gate, run against a server their caller names and read
the variable on purpose."""

from __future__ import annotations

import re

from server.core.paths import REPO_ROOT

# The literals come first and are put back: the `//` of an address in a string is no
# comment, and a chain cut there would lose the token it names after the address and the
# `;` that ends it.
_LITERAL_OR_COMMENT = re.compile(
    r'"(?:\\.|[^"\\\n])*"'  # a string literal
    r"|'(?:\\.|[^'\\\n])*'"  # a character literal
    r"|/\*.*?\*/"  # a block comment
    r"|//[^\n]*",  # a line comment
    re.DOTALL,
)
# `Builder`'s constructor is private, so these are the two ways a test builds a client:
# a builder chain, read up to the `;` that ends its statement or to the next client that
# statement builds, and `fromEnv`.
_CLIENT = re.compile(
    r"\bLoomClient\s*\.\s*(?:builder\s*\(\s*\)(?:(?!\bLoomClient\b)[^;])*|fromEnv\s*\()"
)
# A null token is no token: the client reads the variable.
_TOKEN = re.compile(r"\.\s*token\s*\((?!\s*null\s*\))")
# A live suite carries this gate: it runs only when its caller's environment names a
# server, and reads the variable on purpose.
_LIVE_GATE = "@EnabledIfEnvironmentVariable"


def _without_comment(match: re.Match[str]) -> str:
    """A literal as it is; a comment as its line breaks, so later lines keep their number."""
    text = match.group(0)
    return text if text[0] in "\"'" else "\n" * text.count("\n")


def _reads_the_environment(source: str) -> list[int]:
    """The line of each `LoomClient.builder()` chain of `source` that names no token and
    of each `LoomClient.fromEnv(`, comments left out."""
    code = _LITERAL_OR_COMMENT.sub(_without_comment, source)
    return [
        code.count("\n", 0, built.start()) + 1
        for built in _CLIENT.finditer(code)
        if not _TOKEN.search(built.group(0))
    ]


def test_every_client_a_java_unit_test_builds_names_its_token() -> None:
    """Fails when a Java unit test builds a client with no `.token(...)` in its builder
    chain, with a null one, or with `LoomClient.fromEnv`: on a machine that sets
    `LOOM_API_KEY` that case sends the key to its local server."""
    sources = sorted(
        path
        for path in (REPO_ROOT / "sdk" / "java").glob("**/src/test/java/**/*.java")
        if _LIVE_GATE not in path.read_text(encoding="utf-8")
    )
    assert sources, "no Java unit test source was read"
    found = [
        f"{path.relative_to(REPO_ROOT).as_posix()}:{line}"
        for path in sources
        for line in _reads_the_environment(path.read_text(encoding="utf-8"))
    ]
    assert not found, f"clients built from the environment's LOOM_API_KEY: {found}"


_MADE_UP = """\
class MadeUpTest {
  // LoomClient.builder().baseUrl(url).org("o").build();
  /* LoomClient.builder().baseUrl(url)
      .org("o").build(); */
  LoomClient named = LoomClient.builder().baseUrl(url).token("").org("o").build();
  LoomClient bare = LoomClient.builder().baseUrl(url).org("o").build();
  LoomClient split =
      LoomClient.builder().baseUrl(url)
          .org("o").build();
  LoomClient literal = LoomClient.builder().baseUrl("http://127.0.0.1:1").token("").build();
  LoomClient env = LoomClient.fromEnv("o", "n", "a");
  List<LoomClient> two =
      List.of(
          LoomClient.builder().baseUrl(url).org("o").build(),
          LoomClient.builder().baseUrl(url).token("").org("o").build());
  LoomClient nulled = LoomClient.builder().baseUrl(url).token(null).org("o").build();
  char quote = '"'; // LoomClient.builder().baseUrl(url).build(); "
}
"""


def test_the_scan_reports_a_chain_with_no_token_and_a_client_from_the_environment() -> None:
    """Fails when the scan misses a chain that names no token (on one line, split over
    two, ahead of a chain of the same statement that names one, or with a null token) or
    a `fromEnv`, or reports a chain that names its token (also after a literal address)
    or one inside a comment (also after a character literal that holds a quote)."""
    assert _reads_the_environment(_MADE_UP) == [6, 8, 11, 14, 16]
