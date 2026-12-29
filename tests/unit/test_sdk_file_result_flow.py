"""A two-step result needs the same proof in the checkout and in a search preview."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from loom.code import CodeClient
from loom.file_catalog import FileCatalog

from tests.unit.test_sdk_file_handoffs import _REV, _catalog, _check
from tests.unit.test_sdk_file_result_uses import _FILES, _LINK, _PAIR, _QUERY, _RENDER

_ASK = _QUERY.partition(". ")[-1]
_INLINE = _FILES[_RENDER].replace(
    "scale = calculate_scale(image)\n        return image.resize(scale)",
    "return image.resize(calculate_scale(image))",
)


@pytest.mark.parametrize("text", [_INLINE, _FILES[_RENDER]])
@pytest.mark.parametrize("query", [_ASK, _QUERY])
def test_the_call_can_be_the_argument_or_a_local(text: str, query: str) -> None:
    _check({**_FILES, _RENDER: text}, query, _PAIR, links=_LINK)


def test_other_actors_and_receivers() -> None:
    replacements = {
        "thumbnail": "cart",
        "Thumbnail": "Cart",
        "calculate": "compute",
        "image": "order",
        "scale": "fee",
        "resize": "update",
    }

    def change(value: str) -> str:
        for old, new in replacements.items():
            value = value.replace(old, new)
        return value

    source = {p: change(text) for p, text in {**_FILES, _RENDER: _INLINE}.items()}
    source[_RENDER] = source[_RENDER].replace("from .fee", "from .scale")
    _check(source, change(_ASK), _PAIR, links=_LINK)
    _check(source, change(_ASK).replace("the cart", "the fee"), (), links=_LINK)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("image.resize", "photo.resize"),
        ("image.resize", "image.rotate"),
        ("image.resize", "image.resize2"),
        ("calculate_scale(image)", "calculate_scale(data)"),
        ("calculate_scale(image)", "calculate_scale(image, 0)"),
        ("calculate_scale(image)", "2 * calculate_scale(image)"),
        ("calculate_scale(image)", "image"),
        ("from .scale", "from .missing"),
        ("def show(self, image)", "def show(self, image, calculate_scale)"),
        ("class Thumbnail:", "class Thumbnail2:"),
        ("from .scale import calculate_scale", "# from .scale import calculate_scale"),
        ("return image.resize", "offset = 0\n        return image.resize"),
    ],
)
def test_similar_strings_cannot_substitute_for_the_result(old: str, new: str) -> None:
    text = _INLINE.replace(old, new)
    text += "        # " + _ASK + "\n"
    assert text != _INLINE
    _check({**_FILES, _RENDER: text}, _ASK, (), links=_LINK)


@pytest.mark.parametrize(
    "old,new",
    [
        ("thumbnail", "video"),
        ("the scale,", "the scale and the format,"),
        ("that scale", "that width"),
        ("the image", "the profile"),
        ("to resize", "to rotate"),
        ("the thumbnail", "the image"),
    ],
)
def test_an_unreported_role_cannot_come_from_the_helper_or_argument(old: str, new: str) -> None:
    _check(_FILES, _ASK.replace(old, new), (), links=_LINK)


def _preview(catalog: FileCatalog, sources: dict[str, str]) -> dict[str, Any]:
    link = catalog._links[0]
    rows = []
    for dec in (link.caller, link.target):
        opening = "".join(
            f"{i}\t{sources[dec.path].splitlines()[i - 1]}\n"
            for i in range(dec.start, min(dec.start + 3, dec.end + 1))
        )
        rows.append(
            dict(
                path=dec.path,
                symbol=dec.qualified,
                kind=dec.kind,
                start_line=dec.start,
                end_line=dec.end,
                via="both",
                body=opening,
                namespace="code-parcel",
                granularity="preview",
                elided=False,
                next="code.read expected_commit=" + _REV,
            )
        )
    return {"retrieval_risk": "low", "as_of": {"status": "fresh", "commit": _REV}, "results": rows}


@pytest.mark.parametrize("deferred", [True, False])
@pytest.mark.parametrize("query", [_ASK, _QUERY])
@pytest.mark.parametrize(
    "variant",
    [
        "inline",
        "assigned",
        "reversed",
        "stale",
        "same name",
        "wrong line",
        "overload",
        "lexical",
        "partial",
        "other namespace",
        "lost use",
        "replaced helper",
        "ambiguous",
        "wrong body",
    ],
)
@pytest.mark.asyncio
async def test_the_live_rows_must_name_both_verified_endpoints(
    deferred: bool, query: str, variant: str
) -> None:
    sources = {**_FILES, _RENDER: _INLINE} if variant == "inline" else dict(_FILES)
    links: tuple[tuple[int, int, int, int], ...] = _LINK
    if variant == "replaced helper":
        sources["lib/__init__.py"] = (
            "from . import scale\nscale.calculate_scale = lambda image: 7\n"
        )
    if variant == "lost use":
        sources[_RENDER] = sources[_RENDER].replace("resize(scale)", "resize(alternate)")
    if variant == "ambiguous":
        sources["lib/icon.py"] = _INLINE.replace("class Thumbnail", "class ThumbnailGrid")
        links = (*_LINK, (3, 1, 1, 0))
    catalog = _catalog(sources, links=links)
    preview = _preview(catalog, sources)
    rows = preview["results"]
    if variant == "reversed":
        rows.reverse()
    if variant == "stale":
        preview["as_of"]["commit"] = "b" * 40
        for item in rows:
            item["next"] = "code.read expected_commit=" + "b" * 40
    if variant == "same name":
        rows[0]["symbol"] = "lib.render::Image::show"
    if variant == "wrong line":
        rows[0]["end_line"] += 1
    if variant == "overload":
        rows[1]["kind"] = "class"
    if variant == "lexical":
        rows[1]["via"] = "bm25"
    if variant == "partial":
        preview["degraded"] = True
    if variant == "other namespace":
        rows[0]["namespace"] = "other"
    if variant == "wrong body":
        rows[1]["body"] = ""
    reader = Mock(return_value=sources)
    local = (
        catalog.defer_sources(reader, expected_commit=_REV)
        if deferred
        else catalog.with_sources(sources, expected_commit=_REV)
    )
    assert local
    agent = Mock(org="main")
    post = agent.transport.post = AsyncMock(return_value=preview)
    choice = await CodeClient(agent).file_selection(query, namespace="code-parcel", sources=local)
    assert choice.preview is preview
    expected = (
        tuple(row["path"] for row in rows) if variant in {"inline", "assigned", "reversed"} else ()
    )
    assert choice.shortlist == expected
    post.assert_awaited_once()
    assert post.await_args and post.await_args.args[0] == "/v1/code.search"


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("thumbnail", "Thumbnail"),
        ("the scale,", "the scale and the format,"),
        ("that scale", "the resulting scale"),
        ("use that", "use  that"),
        ("it use", "the video use"),
        ("it use", "the thumbnail use"),
        ("it use", "it actually use"),
    ],
)
async def test_an_unsupported_request_cannot_bypass_the_argument_check(
    deferred: bool, old: str, new: str
) -> None:
    query = _ASK.replace(old, new)
    files = {**_FILES, _RENDER: _FILES[_RENDER].replace("resize(scale)", "resize(other)")}
    catalog = _catalog(files, links=_LINK)
    local = (
        catalog.defer_sources(Mock(return_value=files), expected_commit=_REV)
        if deferred
        else catalog.with_sources(files, expected_commit=_REV)
    )
    assert local
    agent = Mock(org="main")
    preview = _preview(catalog, files)
    agent.transport.post = AsyncMock(return_value=preview)
    choice = await CodeClient(agent).file_selection(query, namespace="code-parcel", sources=local)
    assert choice.preview is preview
    assert not choice.shortlist
    assert not local.shortlist(query, expected_commit=_REV)


@pytest.mark.parametrize(
    "store",
    [
        "    def __init__(self): self.show = lambda image: image.copy()\n",
        "    def __init__(obj): setattr(obj,'show',other)\n",
        "    def __init__(self): self.__dict__['show'] = other\n",
    ],
)
def test_only_the_selected_class_can_hide_its_method(store: str) -> None:
    shadow = _INLINE.replace("class Thumbnail:\n", "class Thumbnail:\n" + store)
    unrelated = _INLINE + "\nclass Other:\n" + store
    for query in (_ASK, _QUERY, _ASK.replace("thumbnail", "Thumbnail")):
        _check({**_FILES, _RENDER: shadow}, query, (), links=((0, 2, 1, 0),))
        _check({**_FILES, _RENDER: unrelated}, query, _PAIR, links=_LINK)


def test_a_global_function_is_not_a_method() -> None:
    text = _INLINE.replace("class Thumbnail:\n", "class Thumbnail:\n    global show\n")
    _check({**_FILES, _RENDER: text}, _ASK, (), links=_LINK)


@pytest.mark.parametrize(
    ("method", "expected"),
    [
        ("def __init__(self): self.show = lambda image: image.copy()", ()),
        ("def __getattribute__(self, name): return other", ()),
        ("def __init__(self): self.label = 'small'", _PAIR),
    ],
)
def test_inherited_attribute_with_an_indexed_call(method: str, expected: tuple[str, ...]) -> None:
    base = "class Base:\n    " + method + "\n"
    for alias in ("Base", "Parent"):
        before = base + ("Parent=Base\n" if alias == "Parent" else "")
        text = _INLINE.replace("class Thumbnail:", before + "class Thumbnail(" + alias + "):")
        _check({**_FILES, _RENDER: text}, _ASK, expected, links=((0, 3, 1, 0),))
    imported = "from .base import Base as Parent\n" + _INLINE.replace(
        "class Thumbnail:", "class Thumbnail(Parent):"
    )
    _check({**_FILES, _RENDER: imported, "lib/base.py": base}, _ASK, expected, links=_LINK)


@pytest.mark.parametrize("init", ["lib/__init__.py", "media/__init__.py"])
@pytest.mark.parametrize("caller", ["class", "function"])
def test_check_both_packages_for_writes(init: str, caller: str) -> None:
    renderer = _INLINE.replace("from .scale", "from media.scale")
    offset = 1
    if caller == "function":
        renderer = renderer.replace(
            "class Thumbnail:\n    def show(self, image):", "def thumbnail(image):"
        )
        offset = 0
    files = {
        _RENDER: renderer,
        "media/scale.py": _FILES[_PAIR[0]],
        "media/__init__.py": "",
        "lib/__init__.py": "",
    }
    paths = ("media/scale.py", _RENDER)
    links = ((0, offset, 1, 0),)
    for name, expected in (("calculate_scale", ()), ("calculate_other", paths)):
        files[init] = "import media.scale as alias\nalias." + name + "=lambda image:7\n"
        _check(files, _ASK, expected, links=links)
