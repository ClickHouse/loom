"""`insights.query` over named document sets against a running server: a set holds the
documents a `knowledge.search` ordered by date lists with the same filters, paged to its
end, and no text, and no document for a match in a chunk hidden from agents; a statement
reads eight sets at once; a categorisation counts each member of a set under the first of
six other sets that holds it; a set past its cap is cut and flagged while the statement runs;
a statement and its sets must name each other, and a raised limit on the sets serves at
once; and two calls that send a set of the same name each read only their own members.

The cases that change a live setting clear it when they end. Skipped under Loom Lite,
where no analyst user runs a statement."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
import pytest

from tests.fixtures.read_surface import WHOLE_ID_DECOY, WHOLE_ID_MATCH, WHOLE_ID_NEEDLE
from tests.integration._eventually import overrides_adopted_sync
from tests.integration._resources import past_rate_limit_sync, unique_org

pytestmark = pytest.mark.lite_differs(
    "insights.query answers 503 ANALYSIS_UNAVAILABLE: SQL access runs as the analyst user, "
    "which chDB does not have"
)

NS = "docs"
COLUMNS = ["source_uri", "title", "tags", "source_link", "dated_at", "created_at"]
MATCH = {f"match-{n}" for n in range(len(WHOLE_ID_MATCH))}
DECOY = {f"decoy-{n}" for n in range(len(WHOLE_ID_DECOY))}
OOM = "the worker ran out of memory at noon"


def _post(base: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    """One call, sent again after a rate limit: these tests are about what a call reads."""
    return past_rate_limit_sync(
        lambda: httpx.post(
            f"{base}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=60
        )
    )


def _write(base: str, token: str, org: str, docs: dict[str, tuple[str, list[str]]]) -> None:
    """One document per entry of `docs`, its address the key, its text and tags the value."""
    entries = [
        {"source_uri": uri, "title": uri, "content": text, "tags": tags, "labels": []}
        for uri, (text, tags) in docs.items()
    ]
    body = {"org": org, "namespace": NS, "entries": entries, "replace": True}
    r = _post(base, token, "knowledge.bulk_add", body)
    assert r.status_code == 200, r.text
    assert len(r.json()["written"]) == len(entries), r.text[:600]


def _query(
    base: str, token: str, org: str, sql: str, sets: dict[str, Any] | None
) -> httpx.Response:
    """A call of `sql` with `sets`, waiting out the replica's first probe of the form a
    set takes (OVERLOADED with a retry)."""
    body = {"org": org, "namespace": NS, "sql": sql, "doc_sets": sets}
    for _ in range(30):
        r = _post(base, token, "insights.query", body)
        if r.status_code != 503 or r.json()["detail"]["code"] != "OVERLOADED":
            return r
        time.sleep(float(r.json()["detail"].get("retry_after_s") or 1))
    return r


def _answer(base: str, token: str, org: str, sql: str, sets: dict[str, Any]) -> dict[str, Any]:
    r = _query(base, token, org, sql, sets)
    assert r.status_code == 200, r.text
    answer = r.json()
    assert "ignored_args" not in answer, answer["ignored_args"]
    return dict(answer)


@contextlib.contextmanager
def _setting(
    base: str, mint_test_token: Callable[..., str], name: str, value: int
) -> Iterator[None]:
    """Live setting `name` at `value` on every process of the server while the block runs."""
    operator = mint_test_token(org="*", roles=["platform_admin"], subject="doc-sets-operator")

    def sent(**body: Any) -> None:
        r = httpx.post(
            f"{base}/v1/admin/settings.set",
            json={"name": name, **body},
            headers={"Authorization": f"Bearer {operator}"},
            timeout=30,
        )
        assert r.status_code == 200, r.text

    sent(value=value)
    overrides_adopted_sync()
    try:
        yield
    finally:
        sent(clear=True)
        overrides_adopted_sync()


def _counts(names: list[str]) -> str:
    """One statement that counts each set of `names`."""
    return "SELECT " + ", ".join(f"(SELECT count() FROM docs_{n})" for n in names)


def _listed(base: str, token: str, org: str, filters: dict[str, Any]) -> list[str]:
    """The addresses a `knowledge.search` ordered by date lists with `filters`, two a page,
    followed by its cursor to the end."""
    body = {
        "org": org,
        "namespace": NS,
        "namespace_scope": "this",
        "query": "",
        "search_mode": "lexical",
        "order": "recent",
        "top_k": 2,
        **filters,
    }
    seen: list[str] = []
    cursor = None
    while True:
        r = _post(base, token, "knowledge.search", body | ({"cursor": cursor} if cursor else {}))
        assert r.status_code == 200, r.text
        page = r.json()
        seen += [hit["source_uri"] for hit in page["results"]]
        if not (cursor := page.get("next_cursor")):
            return list(dict.fromkeys(seen))


_MEMBERS = "SELECT arraySort(groupArray(source_uri)) FROM docs_ids"


def test_a_set_holds_what_the_search_by_date_lists_paged_to_its_end(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    # Fails when a set keeps a document the same search leaves out or leaves out one it
    # lists past its first page, when a whole-identifier set keeps a longer identifier, or
    # when the statement and its digest leave the set out.
    org = unique_org("insights-sets")
    token = mint_test_token(org=org, namespaces=[NS])
    _write(
        control_plane_url,
        token,
        org,
        {
            **{f"match-{n}": (text, ["ids"]) for n, text in enumerate(WHOLE_ID_MATCH)},
            **{f"decoy-{n}": (text, ["ids"]) for n, text in enumerate(WHOLE_ID_DECOY)},
            "other": ("ref no identifier here", ["ids"]),
        },
    )
    for filters, expected in (
        ({"contains": WHOLE_ID_NEEDLE, "contains_whole": True}, MATCH),
        ({"contains": WHOLE_ID_NEEDLE}, MATCH | DECOY),
        ({"tags": ["ids"]}, MATCH | DECOY | {"other"}),
    ):
        listed = _listed(control_plane_url, token, org, filters)
        assert sorted(listed) == sorted(expected), filters
        answer = _answer(control_plane_url, token, org, _MEMBERS, {"ids": filters})
        assert answer["rows"] == [[sorted(expected)]], filters
        (report,) = answer["doc_sets"]
        assert (report["name"], report["documents"], report["from_mirrors"]) == (
            "ids",
            len(expected),
            0,
        )
        assert report["form"] in ("external", "parameter") and not report["truncated"]
        assert answer["coverage"]["complete"] is True
        statement = answer["statement"]
        assert statement.startswith("-- doc_set ids: {") and statement.endswith("\n" + _MEMBERS)
        digest = hashlib.sha256(statement.encode()).hexdigest()[:16]
        assert answer["sql_digest"] == f"sha256:{digest}/{len(statement)}"


def test_a_set_has_six_columns_and_no_text(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    org = unique_org("insights-sets-columns")
    token = mint_test_token(org=org, namespaces=[NS])
    _write(control_plane_url, token, org, {"oom": (OOM, ["incident"])})
    answer = _answer(control_plane_url, token, org, "SELECT * FROM docs_oom", {"oom": {}})
    assert [c["name"] for c in answer["columns"]] == COLUMNS
    ((uri, title, tags, *_),) = answer["rows"]
    assert (uri, title) == ("oom", "oom") and "incident" in tags
    assert "ran out of memory" not in str(answer)


def test_a_statement_and_its_sets_must_name_each_other(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    org = unique_org("insights-sets-names")
    token = mint_test_token(org=org, namespaces=[NS], roles=["viewer"])
    for sql, sets, reason, name in (
        ("SELECT count() FROM docs_b", {"a": {}}, "doc_set_unsupplied", "b"),
        ("SELECT 1", {"a": {}}, "doc_set_unreferenced", "a"),
    ):
        r = _query(control_plane_url, token, org, sql, sets)
        assert r.status_code == 422, r.text
        detail = r.json()["detail"]
        assert (detail["code"], detail["reason"], detail["name"]) == (
            "VALIDATION_FAILED",
            reason,
            name,
        )
    # Without sets, a name that merely looks like one is judged as before.
    ran = _query(
        control_plane_url, token, org, "SELECT count() AS docs_n FROM loom.documents", None
    )
    assert ran.status_code == 200, ran.text
    assert ran.json()["doc_sets"] == [] and ran.json()["statement"] == ""


def test_two_calls_with_a_set_of_one_name_read_their_own_members(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    # Fails when one call's set reaches another call's statement, or a set takes in a
    # document of another org.
    callers = []
    for label, count in (("insights-sets-one", 2), ("insights-sets-two", 3)):
        org = unique_org(label)
        token = mint_test_token(org=org, namespaces=[NS])
        _write(control_plane_url, token, org, {f"oom-{n}": (OOM, []) for n in range(count)})
        callers.append((org, token, count))
    sql = "SELECT count() FROM docs_a"
    sets = {"a": {"contains": "out of memory"}}
    with ThreadPoolExecutor(max_workers=2) as pool:
        answers = list(
            pool.map(lambda c: _answer(control_plane_url, c[1], c[0], sql, sets), callers)
        )
    for (_, _, count), answer in zip(callers, answers, strict=True):
        assert answer["rows"] == [[count]]
        assert answer["doc_sets"][0]["documents"] == count


def test_eight_sets_run_in_one_statement(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    # Fails when one statement cannot read eight sets at once, or a set takes in another
    # set's members.
    org = unique_org("insights-sets-eight")
    token = mint_test_token(org=org, namespaces=[NS])
    _write(
        control_plane_url,
        token,
        org,
        {f"t{n}-{i}": (OOM, [f"team-{n}"]) for n in range(8) for i in range(n + 1)},
    )
    names = [f"t{n}" for n in range(8)]
    sets = {name: {"tags": [f"team-{name[1:]}"]} for name in names}
    answer = _answer(control_plane_url, token, org, _counts(names), sets)
    assert answer["rows"] == [list(range(1, 9))]
    assert [(r["name"], r["documents"]) for r in answer["doc_sets"]] == list(
        zip(names, range(1, 9), strict=True)
    )
    assert len(answer["statement"].split("\n")) == 9


def test_a_categorisation_counts_each_member_under_the_first_set_that_holds_it(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    # Fails when a member is counted under a set other than the first that holds it, under
    # two labels or none, or when a document outside the base set is counted.
    org = unique_org("insights-sets-first")
    token = mint_test_token(org=org, namespaces=[NS])
    # Member n of the base set carries tag `c<k>` for each bit k set in n, so the six
    # sets overlap in every combination; two documents outside the base carry all six.
    tags = {f"in-{n:02d}": ["base", *(f"c{k}" for k in range(6) if n >> k & 1)] for n in range(64)}
    tags |= {f"out-{n}": [f"c{k}" for k in range(6)] for n in range(2)}
    _write(control_plane_url, token, org, {uri: (OOM, held) for uri, held in tags.items()})
    order = [3, 0, 5, 1, 4, 2]
    cases = ", ".join(f"source_uri IN docs_c{k}, 'label_{k}'" for k in order)
    sql = (
        f"SELECT multiIf({cases}, 'other') AS category, count() AS n FROM docs_base "
        "GROUP BY category ORDER BY n DESC"
    )
    sets = {"base": {"tags": ["base"]}, **{f"c{k}": {"tags": [f"c{k}"]} for k in range(6)}}
    answer = _answer(control_plane_url, token, org, sql, sets)
    expected = Counter(
        next((f"label_{k}" for k in order if f"c{k}" in held), "other")
        for held in tags.values()
        if "base" in held
    )
    assert [c["name"] for c in answer["columns"]] == ["category", "n"]
    assert dict(answer["rows"]) == expected and len(answer["rows"]) == len(expected)
    documents = {r["name"]: r["documents"] for r in answer["doc_sets"]}
    assert sum(n for _, n in answer["rows"]) == documents["base"] == 64


def test_a_set_over_its_cap_is_flagged_and_the_statement_still_runs(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    # Fails when a set holds more documents than its live cap, or one cut there is not
    # flagged, or the statement does not run with what the set holds.
    org = unique_org("insights-sets-cap")
    token = mint_test_token(org=org, namespaces=[NS])
    _write(control_plane_url, token, org, {f"oom-{n:03d}": (OOM, ["incident"]) for n in range(101)})
    sets = {"oom": {"tags": ["incident"]}}
    with _setting(control_plane_url, mint_test_token, "insights_doc_set_max_documents", 100):
        answer = _answer(control_plane_url, token, org, "SELECT count() FROM docs_oom", sets)
    assert answer["rows"] == [[100]]
    (report,) = answer["doc_sets"]
    assert (report["documents"], report["truncated"], report["cut"]["reason"]) == (100, True, "cap")
    assert answer["coverage"]["complete"] is False


def test_raising_the_limit_runs_twelve_sets_and_refuses_thirteen(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    # Fails when a raised `insights_doc_sets_max` needs a restart, or a call past it runs.
    org = unique_org("insights-sets-limit")
    token = mint_test_token(org=org, namespaces=[NS])
    _write(control_plane_url, token, org, {"oom": (OOM, ["incident"])})

    def call(count: int) -> httpx.Response:
        names = [f"s{n}" for n in range(count)]
        sets = {name: {"tags": ["incident"]} for name in names}
        return _query(control_plane_url, token, org, _counts(names), sets)

    with _setting(control_plane_url, mint_test_token, "insights_doc_sets_max", 12):
        ran, refused = call(12), call(13)
    assert ran.status_code == 200, ran.text
    assert ran.json()["rows"] == [[1] * 12]
    assert refused.status_code == 422, refused.text
    detail = refused.json()["detail"]
    assert (detail["reason"], detail["setting"], detail["limit"], detail["sent"]) == (
        "limit_exceeded",
        "insights_doc_sets_max",
        12,
        13,
    )


def test_a_match_in_a_hidden_chunk_is_in_no_set(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    # Fails when a set keeps a document for text in a chunk hidden from agents, which the
    # search by date leaves out. The control: the same chunk not hidden is in the set.
    org = unique_org("insights-sets-hidden")
    token = mint_test_token(org=org, namespaces=[NS])
    needle = f"zqhidden{uuid.uuid4().hex[:10]}"
    asyncio.run(_with_second_chunks(control_plane_url, org, f"the {needle} rota"))
    filters = {"contains": needle}
    assert _listed(control_plane_url, token, org, filters) == ["shown"]
    sql = "SELECT groupArray(source_uri) FROM docs_h"
    answer = _answer(control_plane_url, token, org, sql, {"h": filters})
    assert answer["rows"] == [[["shown"]]]


async def _with_second_chunks(base: str, org: str, text: str) -> None:
    """The documents `shown` and `hidden`, each a visible intro and a second chunk of
    `text` embedded at full width, hidden from agents only in `hidden`."""
    from server.embedding import get_embedder
    from tests.integration import _mirrored_copy
    from tests.integration._consolidation import process_stores

    embedder = get_embedder()
    async with process_stores(base) as ch:
        vector = await embedder.embed(text)
        for uri, hidden in (("shown", 0), ("hidden", 1)):
            row = await _mirrored_copy.document(org, NS, uri, "A visible intro.", title=uri)
            chunk = {
                "org": org,
                "namespace": NS,
                "source_uri": uri,
                "chunk_idx": 1,
                "content": text,
                "doc_version": row["version"],
                "chunk_metadata": json.dumps({"revision": 0}),
                "embedding_model": embedder.model_name,
                "embedding_dim": len(vector),
                "embedding": vector,
                "tags": [],
                "hidden": hidden,
                "hidden_reason": "markup_comment" if hidden else "",
            }
            await ch.insert("loom.chunks", [chunk])
