"""The plugin's and `loom lookup`'s lists of source extensions against the server's parsers.

After a list of callers the plugin's `loom-code-note` hook names the changed source
files the list does not hold (`SOURCE_EXTENSIONS`, lib/code-note.mjs), and with the
person's consent sends them. A file the server only searches as text holds no call the
index could have listed, so each extension names a language the server parses. A changed
file whose calls the index lists and the plugin does not know is passed over in silence,
so each extension of such a language is in the list. `loom lookup callers` names the
changed files of the same list. The secret check of a file to send
takes a bare word as a value in the shells and the Go templates (`BARE_WORDS_RE`,
lib/loom-client.mjs), so it knows the extensions of both.
"""

from __future__ import annotations

import re
from pathlib import Path

from loom import cli_lookup

from server.code.app.index.ingest_parse import detect_lang, fast_tier_langs, parse_for_ingest
from server.code.domain.extract.lang_detect import LANG_BY_EXTENSION, SHELL_EXTENSIONS
from server.code.domain.extract.overlay_sites import lists_calls
from server.code.domain.extract.treesitter import _CPP_EXTS

_LIB = Path(__file__).resolve().parents[2] / "integrations/claude-code-plugin/lib"


def _declared(file: str, pattern: str) -> str:
    found = re.search(pattern, (_LIB / file).read_text(encoding="utf-8"), re.DOTALL)
    assert found
    return found[1]


def _source_extensions() -> set[str]:
    declared = _declared("code-note.mjs", r"SOURCE_EXTENSIONS = new Set\((.*?)\);")
    extensions = set(re.findall(r"\.[\w.]+(?=[ \"])", declared))
    assert {".py", ".ts", ".go", ".sh.in", ".proto"} <= extensions
    return extensions


def test_the_server_parses_each_source_extension() -> None:
    parsed = fast_tier_langs()
    assert [e for e in _source_extensions() if detect_lang(f"src/file{e}", b"") not in parsed] == []


def test_each_extension_whose_calls_the_index_lists_is_a_source_extension() -> None:
    def calls_listed(extension: str) -> bool:
        # by the parse: a component file (.vue) parses as the language of its script
        parsed, _ = parse_for_ingest(f"src/file{extension}", b"")
        return parsed is not None and lists_calls(parsed.lang)

    # `.component.html` is a rule of `detect_by_extension`, in none of the tables
    known = LANG_BY_EXTENSION.keys() | SHELL_EXTENSIONS | _CPP_EXTS | {".component.html"}
    assert sorted(filter(calls_listed, known - _source_extensions())) == []


def test_loom_lookup_names_changed_files_of_the_same_extensions() -> None:
    assert set(cli_lookup.SOURCE_EXTENSIONS) == _source_extensions()


def test_the_secret_check_takes_a_bare_word_in_every_shell_and_go_template() -> None:
    bare_words = re.compile(_declared("loom-client.mjs", r"BARE_WORDS_RE = /(.*?)/i;"), re.I)
    templates = {e for e, lang in LANG_BY_EXTENSION.items() if lang == "gotemplate"}
    assert sorted(e for e in SHELL_EXTENSIONS | templates if not bare_words.search(f"a{e}")) == []
