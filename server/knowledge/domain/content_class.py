"""The content class a document's windows are sized by: what its text is, judged from
its head, its file name, its media type and its discussion kind.

- `chat` and `transcript` come from the discussion kind its metadata carries, so a
  discussion is classed without reading its turn map;
- `tables` is a table format (CSV, XLSX, Parquet), JSON, or text that is mostly table
  rows;
- `code` is a code format (SQL, TOML), a code file extension or a code media type;
- `prose` is everything else;
- `cjk` is text whose letters are at least `CJK_SHARE` Chinese, Japanese or Korean. Such
  text in a structural class (a table of CJK cells) takes whichever of the two classes has
  the smaller window, the structural one on a tie: a window that fits the denser script
  fits the other.

Pure and I/O-free.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Final, Literal

from server.core.document_formats import format_of, media_type_of

ContentClass = Literal["prose", "code", "tables", "chat", "transcript", "cjk"]
CONTENT_CLASSES: Final[tuple[ContentClass, ...]] = (
    "prose",
    "code",
    "tables",
    "chat",
    "transcript",
    "cjk",
)

SAMPLE_CHARS: Final = 20_000  # not a setting: a class is judged on the text's head
CJK_SHARE: Final = 0.30  # not a setting: the share of CJK letters that makes text cjk
TABLE_ROW_SHARE: Final = 0.60  # not a setting: "mostly table rows"

# The Han, kana and Hangul blocks.
_CJK = re.compile(
    "[\u3040-\u30ff\u31f0-\u31ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
    "\U00020000-\U000323af\u1100-\u11ff\u3130-\u318f\uac00-\ud7af]"
)
_CODE_EXTENSIONS: Final = frozenset(
    "py ts tsx js jsx go rs java kt c h cc cpp hpp cs rb php swift scala sh yaml yml proto "
    "graphql".split()
)
_CODE_FORMATS: Final = frozenset({"sql", "toml"})
_TABLE_FORMATS: Final = frozenset({"csv", "xlsx", "parquet"})
_CODE_MEDIA = re.compile(r"text/x-(?!markdown)[\w.+-]+|application/(x-)?(javascript|typescript)")
_KIND_CLASS: Final[Mapping[str, ContentClass]] = {"chat": "chat", "meeting": "transcript"}


def _format(name: str, mime_type: str) -> str:
    try:
        return format_of(name, mime_type)
    except ValueError:  # a legacy Office name: no format to judge by
        return ""


def _extension(name: str) -> str:
    base = name.rsplit("/", 1)[-1]
    return base.rsplit(".", 1)[-1].lower() if "." in base else ""


def _json_shaped(sample: str, text: str) -> bool:
    return sample.lstrip()[:1] in ("{", "[") and text.rstrip()[-1:] in ("}", "]")


def _mostly_rows(sample: str) -> bool:
    """Of two or more non-blank lines, at least TABLE_ROW_SHARE are table rows: a line that
    starts with `|`, holds two or more tabs, or holds two or more commas, as many as the
    first line. One line is no table, however many commas its sentence holds."""
    lines = [line for line in sample.splitlines() if line.strip()]
    if len(lines) < 2:
        return False
    commas = lines[0].count(",")
    rows = sum(
        1
        for line in lines
        if line.lstrip().startswith("|")
        or line.count("\t") >= 2
        or (commas >= 2 and line.count(",") == commas)
    )
    return rows >= TABLE_ROW_SHARE * len(lines)


def structural_class(
    text: str, *, mime_type: str = "", kind: str = "", name: str = ""
) -> ContentClass:
    """The class `text` takes by its structure alone, never `cjk`: `chat` or `transcript`
    by its discussion kind (`chat`, `meeting`), `tables` by format, JSON or table rows,
    `code` by format, file extension or media type, else `prose`."""
    if kind in _KIND_CLASS:
        return _KIND_CLASS[kind]
    fmt = _format(name, mime_type)
    sample = text[:SAMPLE_CHARS]
    if fmt in _TABLE_FORMATS or _json_shaped(sample, text) or _mostly_rows(sample):
        return "tables"
    if (
        fmt in _CODE_FORMATS
        or _extension(name) in _CODE_EXTENSIONS
        or _CODE_MEDIA.fullmatch(media_type_of(mime_type))
    ):
        return "code"
    return "prose"


def cjk_share(sample: str) -> float:
    """The share of the letters of `sample` that are CJK; 0.0 with no letter."""
    letters = sum(map(str.isalpha, sample))
    cjk = sum(map(str.isalpha, _CJK.findall(sample)))
    return cjk / letters if letters else 0.0


def content_class(
    text: str,
    *,
    budgets: Mapping[ContentClass, int],
    mime_type: str = "",
    kind: str = "",
    name: str = "",
) -> ContentClass:
    """The class `text`'s windows are sized by, judged on its first SAMPLE_CHARS. CJK text
    of a structural class takes the class with the smaller window in `budgets` (the
    window tokens per class), the structural one on a tie."""
    base = structural_class(text, mime_type=mime_type, kind=kind, name=name)
    if cjk_share(text[:SAMPLE_CHARS]) < CJK_SHARE:
        return base
    if base == "prose":
        return "cjk"
    return "cjk" if budgets["cjk"] < budgets[base] else base


__all__ = [
    "CJK_SHARE",
    "CONTENT_CLASSES",
    "SAMPLE_CHARS",
    "TABLE_ROW_SHARE",
    "ContentClass",
    "cjk_share",
    "content_class",
    "structural_class",
]
