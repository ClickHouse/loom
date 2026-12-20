"""A model call that sends text another namespace stores is judged by that namespace too
(`endpoint_posture.carrying`): a restricted namespace's text never reaches a keyless
plain-HTTP endpoint, and an ordinary namespace's call still goes. Each path degrades on a
hold as it does for any other failure of that call."""

from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from server.core.errors import ModelEndpointInsecure
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.llm import customer
from server.observability import degradations
from server.settings import settings
from tests.unit.posture_world import LLM_URL, ORG, WireLLM, memory_hit, wire_client
from tests.unit.posture_world import assistant as assistant  # the fixture
from tests.unit.posture_world import sent as sent  # the fixture
from tests.unit.test_model_client_posture import URL, _unit
from tests.unit.test_model_client_posture import reranker as reranker  # the fixture
from tests.unit.test_tracker_ask_route import wired as wired  # the fixture


class _WireEmbedder:
    """An embedder reached keyless over plain HTTP: each call posts its texts to URL
    through the model client, whose wire keeps what reached it."""

    model_name = "m"
    dim = 3

    def __init__(self, seen: list[httpx.Request]) -> None:
        self.seen = seen

    async def embed(self, text: str) -> list[float]:
        return (await self.embed_many([text]))[0]

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        async with wire_client(self.seen) as client:
            await client.post(URL, json={"input": list(texts)})
        return [[1.0, 0.0, 0.0] for _ in texts]


def _held_note(effect: str) -> bool:
    """Whether the request's only degradation is `effect`, for a call held unsent."""
    (note,) = degradations.current()
    return note.startswith(f"{effect} (MODEL_ENDPOINT_INSECURE: ")


def _texts(seen: list[httpx.Request]) -> list[str]:
    """Every text an embedding request took to the wire."""
    return [text for r in seen for text in json.loads(r.content).get("input", [])]


@pytest.fixture
def embedder(sent, monkeypatch: pytest.MonkeyPatch) -> _WireEmbedder:
    """The deployment's embedder, on the wire."""
    wire = _WireEmbedder(sent)
    monkeypatch.setattr("server.embedding.embedder.get_embedder", lambda: wire)
    return wire


def _section(namespace: str, label: str, value: str) -> dict[str, Any]:
    return {
        "namespace": namespace,
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": label,
        "value": f'"{value}"',
        "created_at": "2026-09-01 00:00:00",
        "text_hash": hash((namespace, label)),
    }


class _ProfileStore:
    """The profile leg's three statements over `rows`, none of which has a vector yet."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list:
        if "SELECT DISTINCT" in sql:
            keys = ("namespace", "agent", "user_id", "session_id", "memory_key")
            return [{k: r[k] for k in keys} for r in self.rows]
        return [] if "loom.memory_embeddings" in sql else self.rows


async def test_a_profile_section_is_embedded_judged_by_its_own_namespace(sent, monkeypatch) -> None:
    """search.query's profile section embeds the sections with no current vector, read
    from every namespace an `all_mine` search fans out to; held, it answers by words."""
    from server.memory.app import profile_search as ps
    from server.memory.app.loom_search.fanout import profile_hit_matches

    monkeypatch.setattr(settings, "mcp_loom_search_profile_min_similarity", 0.38)
    monkeypatch.setattr(ps, "_queue_detached", lambda org, rows, embedder: None)
    rows = [_section("open", "drinks", "tea"), _section("secret", "salary", "a number")]

    async def search(namespaces: list[str]) -> list[dict[str, Any]]:
        return await ps.search_profile(
            ORG,
            namespaces,
            "what are my drinks?",
            top_k=5,
            lexical=profile_hit_matches,
            scope=WHOLE_NAMESPACE,
            ch=_ProfileStore([r for r in rows if r["namespace"] in namespaces]),
            embedder=_WireEmbedder(sent),
        )

    with customer.for_org(ORG, namespace="open"), degradations.unit():
        hits = await search(["open", "secret"])
        assert [h["label"] for h in hits] == ["drinks"]  # the word rule answers
        assert _held_note("embedder: profile_vector_dropped")
    # the query is the caller's own text; no section's text went
    assert not [t for t in _texts(sent) if t.startswith(("drinks", "salary"))]
    with customer.for_org(ORG, namespace="open"):
        await search(["open"])
    assert 'drinks\n"tea"' in _texts(sent)


class _Changed:
    """A tracker with one issue changed since the embed pass's cursor."""

    async def embed_items(self, org: str, ns: str, *, kind: str, **_: object) -> list:
        if kind != "issue":
            return []
        return [
            {
                "kind": "issue",
                "number": 7,
                "source_id": "i7",
                "title": f"crash in {ns}",
                "body": "the trace",
                "component": "",
                "created_at": datetime(2026, 8, 1),
                "updated_at": datetime(2026, 9, 1),
                "closed_at": None,
            }
        ]


class _Index:
    """The tracker's vector table: nothing stored."""

    async def stored_digests(self, org: str, ns: str, kind: str, numbers: list[int]) -> dict:
        return {}

    async def insert_rows(self, rows: list[dict[str, Any]]) -> None:
        pass

    async def stored_vector(self, org: str, ns: str, kind: str, number: int) -> None:
        return None


async def test_the_tracker_catch_up_is_judged_by_the_tracker_it_embeds(
    embedder, sent, monkeypatch
) -> None:
    """tracker.similar's and the duplicate check's vector leg embeds the items changed
    since the pass, which a code namespace's binding makes another tracker than the
    request's namespace; held, the table's answer stands."""
    from server.tracker.app import embed_index, similar

    class _Cursor:
        async def get(self, org: str, ns: str, kind: str) -> datetime:
            return datetime(2026, 8, 15)

    monkeypatch.setattr(embed_index, "cursor_state", lambda: _Cursor())
    with customer.for_org(ORG, namespace="code-open"), degradations.unit():
        held = await similar._vector_catch_up(_Changed(), _Index(), ORG, "secret", kinds=["issue"])
        assert (held.status, held.embedded, sent) == ("tracker_unavailable", 0, [])
        assert _held_note("tracker: vector_fresh_dropped")
        went = await similar._vector_catch_up(_Changed(), _Index(), ORG, "qa-open", kinds=["issue"])
    assert (went.status, went.embedded) == ("served", 1)
    assert _texts(sent) == ["crash in qa-open\nthe trace"]


async def test_a_tracker_items_text_is_judged_by_its_tracker(embedder, sent) -> None:
    """The vector leg's query is the item's own text when the table holds no vector for
    it; a pasted text is the caller's. A hold is the request's answer, as for a
    restricted tracker addressed directly (`customer.HOLDS`)."""
    from server.tracker.app import similar

    item = {"kind": "issue", "body": "the trace"}
    known = SimpleNamespace(number=7, title="crash")
    pasted = SimpleNamespace(number=0, title="")

    def target(namespace: str, text: str = "") -> SimpleNamespace:
        return SimpleNamespace(org=ORG, namespace=namespace, text=text)

    with customer.for_org(ORG, namespace="code-open"):
        with pytest.raises(ModelEndpointInsecure):
            await similar._vector_query(_Index(), target("secret"), known, item)
        assert sent == []
        await similar._vector_query(_Index(), target("secret", "my report"), pasted, None)
        await similar._vector_query(_Index(), target("qa-open"), known, item)
    assert _texts(sent) == ["\nmy report", "crash\nthe trace"]


async def test_linked_trackers_are_searched_judged_by_the_first_trackers_item(
    embedder, sent, monkeypatch
) -> None:
    """A search of a repository's linked trackers by issue number searches the others by
    the first tracker's item text."""
    from server.tracker.api.models import TrackerSimilarInput, TrackerSimilarOutput
    from server.tracker.app import common, similar
    from server.tracker.app import source as tsource

    trackers: list[str] = []

    async def linked(org: str, namespace: str) -> list[str]:
        return trackers

    class _First:
        async def similar_item(self, org: str, ns: str, number: int) -> dict[str, Any]:
            return {"title": f"crash in {ns}", "body": "the trace"}

    async def one(input: Any) -> TrackerSimilarOutput:  # each tracker's vector leg
        if input.namespace != trackers[0]:
            await similar._vector_query(_Index(), input, SimpleNamespace(number=0, title=""), None)
        return TrackerSimilarOutput()

    monkeypatch.setattr(common, "linked_trackers", linked)
    monkeypatch.setattr(tsource, "tracker_source", lambda org, ns: _First())
    monkeypatch.setattr(similar, "_similar_one", one)
    asked = TrackerSimilarInput(org=ORG, namespace="code-open", issue_number=7)
    with customer.for_org(ORG, namespace="code-open"):
        trackers[:] = ["secret", "qa-open"]
        with pytest.raises(ModelEndpointInsecure):
            await similar.handle_tracker_similar(asked)
        assert sent == []
        trackers[:] = ["qa-first", "qa-open"]
        await similar.handle_tracker_similar(asked)
    assert _texts(sent) == ["\ncrash in qa-first\nthe trace"]


async def test_a_bisect_embeds_the_trackers_issue_text_judged_by_the_tracker(
    embedder, sent, monkeypatch
) -> None:
    """code.bisect_candidates given only an issue number ranks the window by the issue's
    text, read from the bound tracker; text the caller sends is the caller's."""
    from server.code.app import bisect

    class _Window:
        async def window_prs(self, *args: object, **kwargs: object) -> list[dict[str, Any]]:
            return [{"pr_number": 1, "title": "a change"}]

    async def nearest(*args: object, **kwargs: object) -> list:
        return []

    monkeypatch.setattr("server.tracker.app.source.nearest_items", nearest)

    async def prefetch(tracker: str, text: str = "") -> object:
        facts = SimpleNamespace(
            opened_at=datetime(2026, 9, 1), qa_ok=True, caused=[], text=f"the issue of {tracker}"
        )
        report, scope = bisect._report(SimpleNamespace(text=text), facts, ORG, tracker)
        _, task = await bisect._named_or_prefetch(
            SimpleNamespace(rescan=False),
            _Window(),
            ORG,
            tracker,
            facts,
            early=SimpleNamespace(versions=["26.8"], before=None),
            introduced="",
            before=None,
            report_text=report,
            report_scope=scope,
        )
        return await task

    with customer.for_org(ORG, namespace="code-open"):
        with pytest.raises(ModelEndpointInsecure):
            await prefetch("secret")
        assert sent == []
        await prefetch("secret", "my report")
        await prefetch("qa-open")
    assert _texts(sent) == ["my report", "the issue of qa-open"]


async def test_a_bisect_rerank_is_judged_by_the_tracker_and_keeps_the_fused_order(
    sent, monkeypatch
) -> None:
    """The rerank's prompt holds the tracker's PRs; held, the fused order stands."""
    import server.llm.client as llm_client
    from server.code.app import bisect
    from server.tracker.domain import bisect as bi

    monkeypatch.setattr(
        llm_client, "get_llm_client_for_model", lambda m: WireLLM(sent, '{"ranking": []}')
    )
    pool = [bi.Candidate(pr_number=1, title="t", author="a", merged_at="", minor_version="")]

    async def second(tracker: str) -> tuple[list[object], dict[str, Any]]:
        return await bisect._second_reading(
            SimpleNamespace(rerank=True, paths=[]),
            None,
            ORG,
            tracker,
            list(pool),
            {},
            {},
            facts=SimpleNamespace(),
            plan=SimpleNamespace(versions=[]),
            report_text="my report",
            report_scope=[],  # the caller's text: the tracker's PRs alone carry it
            report_at=None,
        )

    with customer.for_org(ORG, namespace="code-open"), degradations.unit():
        assert await second("secret") == (pool, {"status": "failed", "trigger": "asked"})
        assert sent == []
        assert _held_note("llm: bisect_rerank_skipped")
        await second("qa-open")
    assert len(sent) == 1


async def test_a_bisects_wider_window_embeds_the_issue_text_judged_by_the_tracker(
    embedder, sent, monkeypatch
) -> None:
    """A weak fused top reads a wider window and embeds the report again: the tracker's
    issue text there too when the caller sent none."""
    import server.llm.client as llm_client
    from server.code.app import bisect
    from server.tracker.domain import bisect as bi
    from tests.unit.test_bisect_weak_path import _row, _Source

    async def nearest(*args: object, **kwargs: object) -> list:
        return []

    monkeypatch.setattr("server.tracker.app.source.nearest_items", nearest)
    monkeypatch.setattr(
        llm_client, "get_llm_client_for_model", lambda m: WireLLM(sent, '{"ranking": []}')
    )
    pool = [bi.Candidate(pr_number=1, title="t", author="a", merged_at="", minor_version="")]

    async def second(tracker: str, text: str = "") -> object:
        facts = SimpleNamespace(good="", bad="", master=False, text=f"the issue of {tracker}")
        report, scope = bisect._report(SimpleNamespace(text=text), facts, ORG, tracker)
        return await bisect._second_reading(
            SimpleNamespace(rerank=False, paths=[]),
            _Source([_row(2, "an older change", ["src/a.cpp"])]),
            ORG,
            tracker,
            list(pool),
            {"weak": True},
            {},
            facts=facts,
            plan=SimpleNamespace(versions=[]),
            report_text=report,
            report_scope=scope,
            report_at=datetime(2026, 9, 1),
        )

    with customer.for_org(ORG, namespace="code-open"):
        with pytest.raises(ModelEndpointInsecure):
            await second("secret")
        assert sent == []
        await second("secret", "my report")  # its rerank is held and keeps the fused order
        await second("qa-open")
    assert _texts(sent) == ["my report", "the issue of qa-open"]


async def test_a_code_search_for_another_namespace_is_judged_by_it(reranker, monkeypatch) -> None:
    """A search over several namespaces or of a bound index searches each namespace in
    turn for a request addressed elsewhere; its units name no namespace. Held, the rerank
    keeps the fused order."""
    from server.code.app import search as cs
    from tests.unit.test_code_search_rerank_default import _Embedder, _Repo

    for name, value in {
        "code_fusion_signals": False,
        "code_search_card_leg": False,
        "code_search_concept_expand_model": "",
    }.items():
        monkeypatch.setattr(settings, name, value)

    async def search(ns: str) -> object:
        return await cs.search(
            _Repo(),
            ORG,
            ns,
            query="how does the server sort data that does not fit in memory",
            top_k=5,
            embedder=_Embedder(),
            rerank_endpoint="lab",
        )

    with customer.for_org(ORG, namespace="code-open"):
        held = await search("secret")
        assert held.units and reranker == []
        await search("code-other")
    assert len(reranker) == 1


async def test_a_code_searchs_pick_and_cause_are_judged_by_the_namespace_searched(
    sent, monkeypatch
) -> None:
    """The listwise pick and the cause sentence after its `high` send the units' text,
    judged by the namespace searched as the cross-encoder is. Held, the pick keeps the
    ranking and the cause goes unsaid, as for a call refused for the caller."""
    from server.code.app import search as cs
    from server.code.app.search import rerank
    from tests.unit.test_code_search_pick import _ISSUE, _Embedder, _Model, _Repo

    class _WirePicker(_Model):
        """The pick model, reached keyless over plain HTTP by the call `wired` names: the
        other call is answered off the wire."""

        def __init__(self, wired: str) -> None:
            super().__init__(json.dumps({"picks": [2, 1], "confidence": "high"}))
            self.wired = wired

        async def complete(self, system: str, user: str, **kw: Any) -> Any:
            if (system == rerank._PICK_SYSTEM) == (self.wired == "pick"):
                async with wire_client(sent) as client:
                    await client.post(LLM_URL, json={"system": system, "user": user})
            return await super().complete(system, user, **kw)

    for name, value in {
        "code_fusion_signals": False,
        "code_search_pr_leg": "off",
        "code_search_pick_model": "pick-model",
    }.items():
        monkeypatch.setattr(settings, name, value)

    async def search(ns: str, wired: str) -> tuple[tuple[int, int], list[str]]:
        """(the pick and cause calls the model answered, the search's notes)."""
        picker = _WirePicker(wired)
        monkeypatch.setattr(
            "server.llm.client.get_llm_client_without_fallback", lambda name, **_: picker
        )
        with degradations.unit():
            await cs.search(
                _Repo(),
                ORG,
                ns,
                query=_ISSUE,
                top_k=4,
                embedder=_Embedder(),
                bodies="none",
                rerank_endpoint="builtin:pick",
            )
            notes = [n.split(" (MODEL_ENDPOINT_INSECURE: ")[0] for n in degradations.current()]
        return (len(picker.calls), len(picker.cause_calls)), notes

    with customer.for_org(ORG, namespace="code-open"):
        assert await search("secret", "pick") == ((0, 0), ["llm: pick_skipped"])
        assert await search("secret", "cause") == ((1, 0), ["llm: cause_skipped"])
        assert sent == []
        assert await search("code-other", "pick") == ((1, 1), [])
        assert await search("code-other", "cause") == ((1, 1), [])
    assert len(sent) == 2


async def test_a_code_answer_is_judged_by_the_tracker_its_history_quotes(sent, monkeypatch) -> None:
    """code.ask's history lines carry the bound tracker's record of each numbered item,
    judged by the tracker namespace the search read them from."""
    from server.code.app import answers

    async def no_memory(question: str, asking_org: str) -> answers.MemoryContext:
        return answers.MemoryContext()

    monkeypatch.setattr(answers, "_inject_memory_context", no_memory)

    async def answer(fact: dict[str, Any], read_from: str) -> object:
        ctx = SimpleNamespace(repo=None, org=ORG, ns="code-open", question="q", model="m")
        items = [{"number": 7, "kind": "issue", "tracker": fact}]
        retrieval = SimpleNamespace(
            units=[_unit("a")], history={"items": items}, history_tracker=read_from
        )
        return await answers._grounded_answer(ctx, WireLLM(sent), retrieval, ["#7 is an issue"])

    with customer.for_org(ORG, namespace="code-open"):
        with pytest.raises(ModelEndpointInsecure):
            await answer({"verdict": "a bisected cause"}, "secret")
        with pytest.raises(ModelEndpointInsecure):  # records with no namespace named
            await answer({"verdict": "a bisected cause"}, "")
        assert sent == []
        await answer({}, "secret")  # the history holds no tracker record
        await answer({"verdict": "a bisected cause"}, "qa-open")
    assert len(sent) == 2


class _NumberedItems:
    """A code index's items and PRs by number: issue 117585 is an open crash no PR fixed."""

    async def items_by_number(self, org: str, ns: str, nums: list[int]) -> dict:
        return {
            117585: {
                "is_pr": False,
                "title": "a crash",
                "state": "open",
                "opened_at": datetime(2026, 9, 1),
            }
        }

    async def prs_by_number(self, org: str, ns: str, nums: list[int], **_: object) -> dict:
        return {}

    async def prs_linking_issue(self, org: str, ns: str, nums: list[int], **_: object) -> list:
        return []


async def test_a_code_answer_quotes_records_judged_by_the_tracker_read_not_the_binding_now(
    sent, monkeypatch
) -> None:
    """The binding may change between the search's history read and the synthesis (an
    override refresh, a rebind): the records stay those of the tracker they were read
    from."""
    from server.code.app import answers
    from server.code.app import search as cs
    from server.tracker.app import binding, facts
    from tests.unit.test_code_search_rerank_default import _Embedder, _Repo

    class _Numbered(_NumberedItems, _Repo):
        pass

    bound = {"code-x": "secret"}

    async def authorized(org: str, code_ns: str, *, hides_answer: bool = True) -> str:
        return bound.get(code_ns, "")

    async def records(org: str, tracker_ns: str, nums: list[int]) -> dict:
        return {117585: {"kind": "issue", "verdict": f"bisected in {tracker_ns}"}}

    async def no_memory(question: str, asking_org: str) -> answers.MemoryContext:
        return answers.MemoryContext()

    monkeypatch.setattr(binding, "authorized_tracker_namespace", authorized)
    monkeypatch.setattr(binding, "tracker_namespace_for", lambda org, ns: bound.get(ns, ""))
    monkeypatch.setattr(facts, "tracker_facts_for_numbers", records)
    monkeypatch.setattr(answers, "_inject_memory_context", no_memory)
    for name, value in {
        "code_search_card_leg": False,
        "code_search_concept_expand_model": "",
    }.items():
        monkeypatch.setattr(settings, name, value)

    async def ask(read_from: str, rebound_to: str) -> object:
        bound["code-x"] = read_from
        retrieval = await cs.search(
            _Numbered(),
            ORG,
            "code-x",
            query="what fixed issue 117585",
            top_k=5,
            embedder=_Embedder(),
        )
        assert retrieval.history["items"][0]["tracker"]
        bound["code-x"] = rebound_to  # between the read and the synthesis
        ctx = SimpleNamespace(repo=None, org=ORG, ns="code-x", question="q", model="m")
        history = answers.history_lines(retrieval.history)
        return await answers._grounded_answer(ctx, WireLLM(sent), retrieval, history)

    with customer.for_org(ORG, namespace="code-x"):
        with pytest.raises(ModelEndpointInsecure):
            await ask("secret", rebound_to="qa-open")
        assert sent == []
        await ask("qa-open", rebound_to="secret")
    assert len(sent) == 1


async def test_a_draft_docs_purpose_is_judged_by_the_trunk_whose_facts_it_sends(sent) -> None:
    """code.draft_doc writes to the caller's namespace and sends the trunk's index facts;
    held, the purpose is left unstated."""
    from server.code.app import draft_doc
    from server.code.domain import draft_doc as dd

    cut = dd.cut((dd.Fact("public", "`handle`: takes one upload", "svc/a.py", 10, 20),))
    degraded: list[str] = []

    def call(trunk: str) -> Any:
        return SimpleNamespace(
            org=ORG,
            trunk=trunk,
            model=WireLLM(sent, "Unanswered."),
            repo_label="acme/shop",
            elapsed=lambda: 0.0,
            degrade=degraded.append,
        )

    scope = dd.Scope("svc", is_dir=True)
    with customer.for_org(ORG, namespace="docs-open"), degradations.unit():
        held = await draft_doc._model_purpose(call("secret"), scope, cut)
        assert held.failed and sent == [] and degraded == ["purpose_model_skipped"]
        assert _held_note("llm: purpose_model_failed")
        assert not (await draft_doc._model_purpose(call("code-open"), scope, cut)).failed
    assert len(sent) == 1


async def test_a_memory_search_rerank_is_judged_in_the_searched_org(reranker) -> None:
    """A search of a bound memory index (code.ask's enrichment) may be another org's than
    the call's: its hits are judged in the searched org."""
    from server.memory.app.search import ranking

    def ctx(namespace: str) -> SimpleNamespace:
        return SimpleNamespace(
            input=SimpleNamespace(org=ORG, query="q", namespace=namespace, search_mode="semantic"),
            endpoint="lab",
            prompt_template="",
            all_hits=[memory_hit("k0"), memory_hit("k1")],
            chronological_intent=None,
            actual_work={},
        )

    held = ctx("secret")
    order = list(held.all_hits)
    with customer.for_org("beta", namespace="open"):  # `secret` is restricted in acme only
        await ranking._run_external_rerank(held)
        assert reranker == [] and held.all_hits == order
        await ranking._run_external_rerank(ctx("open"))
    assert len(reranker) == 1


async def test_a_memory_search_judge_is_judged_in_the_searched_org(sent, monkeypatch) -> None:
    """The judge's excerpts of a single-namespace search name no namespace of their own:
    they are the searched namespace's, in the searched org."""
    import server.llm.client as llm_client
    from server.memory.app.search import fallbacks

    class _Budget:
        def fallback_affordable(self, **kwargs: object) -> bool:
            return True

        def try_spend_llm(self, n: int) -> bool:
            return True

        def note_llm_call(self, n: int) -> None:
            pass

        def try_spend_fallback(self, **kwargs: object) -> bool:
            return False

    def ctx(namespace: str) -> SimpleNamespace:
        return SimpleNamespace(
            input=SimpleNamespace(
                org=ORG, recipe="quality", query="q", namespace=namespace, _pass_depth=0
            ),
            final_hits=[memory_hit("k0", distance=0.5)],
            chronological_intent=None,
            llm_free=False,
            search_budget=_Budget(),
            namespaces=[namespace],
            actual_work={},
        )

    monkeypatch.setattr(llm_client, "get_llm_client_for_model", lambda m: WireLLM(sent, "{}"))
    with customer.for_org("beta", namespace="open"):
        await fallbacks._maybe_iterative_retry(ctx("secret"))
        assert sent == []  # a held judge counts as answered: the hits stand
        await fallbacks._maybe_iterative_retry(ctx("open"))
    assert len(sent) == 1


async def test_a_code_link_judge_is_judged_by_the_code_namespace_it_reads(
    sent, monkeypatch
) -> None:
    """The `revise` policy sends a memory's claim with its code's old and new text; a hold
    leaves the link due (`code_link_policy`)."""
    import server.llm.client as llm_client
    from server.memory.app import code_link_judge

    monkeypatch.setattr(
        llm_client,
        "get_llm_client_for_model",
        lambda m: WireLLM(sent, '{"verdict": "unsure"}'),
    )

    async def judge(code_namespace: str) -> object:
        link = {"org": ORG, "namespace": "open", "code_namespace": code_namespace}
        return await code_link_judge.judge(
            "it retries", link, "def f(): ...", "def f(): pass", SimpleNamespace(), "head"
        )

    with pytest.raises(ModelEndpointInsecure):
        await judge("secret")
    assert sent == []
    assert await judge("code-open") is None
    assert len(sent) == 1


async def test_carried_text_is_noted_for_the_caller_watching_the_request() -> None:
    """What a request's model calls carry and what it returns as read are noted for a
    caller that hands its answer to a model later (`endpoint_posture.watch_quotes`), a
    blank org as the call's own; nothing outside a watch."""
    from server.llm import endpoint_posture

    with customer.for_org(ORG, namespace="open"):
        with endpoint_posture.carrying(["secret"]):
            pass
        endpoint_posture.quotes(ORG, "qa-x")
        with endpoint_posture.watch_quotes() as quoted:
            with endpoint_posture.carrying(["secret", ("other", "code-y"), ""]):
                pass
            endpoint_posture.quotes(ORG, "qa-x")
            endpoint_posture.quotes(ORG, "")
    assert quoted == {
        (ORG, "secret"),
        ("other", "code-y"),
        (ORG, "qa-x"),
        (ORG, endpoint_posture.UNNAMED),
    }


async def test_a_record_answer_notes_the_namespaces_whose_records_it_quotes(
    wired, monkeypatch
) -> None:
    """memory.ask's record answers quote the tracker's records of a test, a release or a
    component, and the code namespace's items by number with the tracker's beside them;
    an answer with none of them notes nothing."""
    from server.code.app import reads
    from server.llm import endpoint_posture
    from server.memory.app.ask import records
    from server.tracker.app import ask_route, binding, facts
    from tests.unit.test_tracker_ask_route import CODE_NS, QA, _inp, _Source
    from tests.unit.test_tracker_ask_route import ORG as CODE_ORG

    async def linked(org: str, code_ns: str, *, hides_answer: bool = True) -> list[str]:
        return [QA, "qa-linked"]

    async def records_of(org: str, tracker_ns: str, nums: list[int]) -> dict:
        return {117585: {"kind": "issue", "component": "Keeper"}}

    monkeypatch.setattr(binding, "authorized_tracker_namespaces", linked)
    monkeypatch.setattr(facts, "tracker_facts_for_numbers", records_of)
    monkeypatch.setattr(reads, "code_index", _NumberedItems)
    issue = {"number": 9, "title": "t", "state": "open", "opened_at": datetime(2026, 9, 3)}
    blocker = {"item_kind": "blocker", "item_ref": "r#5", "status": "Blockers"}
    risk = {"snapshot_date": datetime(2026, 9, 15).date(), "total_bugs": 4, "open_bugs": 1}
    wired(_Source(flaky=[issue], release=[blocker], risk={"Keeper": risk}))

    async def quoted(question: str) -> set[tuple[str, str]]:
        with endpoint_posture.watch_quotes() as seen:
            answer = await records._gh_items_fallback_answer(
                question, _inp(), settings, [], "m", None
            )
        assert answer is not None and answer.source == "record"
        return seen

    assert await quoted("is 02345_keeper_session flaky?") == {(CODE_ORG, QA)}
    assert await quoted("is 26.3 ready to ship? blockers?") == {(CODE_ORG, QA)}
    # a component is searched in every tracker linked to the repository
    assert await quoted("how risky is Keeper") == {(CODE_ORG, QA), (CODE_ORG, "qa-linked")}
    assert await quoted("what is #117585?") == {(CODE_ORG, CODE_NS), (CODE_ORG, QA)}
    wired(_Source())
    with endpoint_posture.watch_quotes() as seen:
        assert (
            await ask_route.qa_route_answer(
                "is 02345_keeper_session flaky?", _inp(), settings, [], "m"
            )
            is None
        )
    assert seen == set()


async def test_a_code_reads_lessons_note_the_namespaces_they_are_read_from(monkeypatch) -> None:
    """A code read's lessons are the memories of the namespaces it names (with no caller,
    the deployment's default) and of the repository's trunk, each the caller may read."""
    from server.code.app import memory_links
    from server.llm import endpoint_posture
    from server.memory.app import code_link_reads, code_plane_reads

    async def readable(org: str, names: set[str]) -> set[str]:
        return names - {"hidden"}

    monkeypatch.setattr(memory_links, "trunk_namespace", lambda org, ns: "code-trunk")
    monkeypatch.setattr(code_link_reads, "readable_namespaces", readable)
    monkeypatch.setattr(settings, "default_namespace", "open")
    with customer.for_org(ORG, namespace="open"), endpoint_posture.watch_quotes() as quoted:
        shown = await code_plane_reads.lesson_namespaces(ORG, "code-branch", ["hidden"])
    assert shown == ["open", "code-trunk"]
    assert quoted == {(ORG, "open"), (ORG, "code-trunk")}


async def test_an_assistant_answer_is_judged_by_the_tracker_its_code_search_read(
    assistant, sent, monkeypatch
) -> None:
    """A code search's history items carry the bound tracker's records: the answer's
    turns are judged by the tracker the call read them from, noted inside the call,
    whatever the binding is by the next turn. Records no call noted a namespace for are
    of no single namespace."""
    from server.assistant.app import tools
    from server.code.app import history
    from server.code.domain.index import repos
    from server.tracker.app import binding, facts

    bound: dict[str, str] = {}

    async def authorized(org: str, code_ns: str, *, hides_answer: bool = True) -> str:
        return bound.get(code_ns, "")

    async def records(org: str, tracker_ns: str, nums: list[int]) -> dict:
        return {117585: {"kind": "issue", "verdict": f"bisected in {tracker_ns}"}}

    monkeypatch.setattr(binding, "authorized_tracker_namespace", authorized)
    monkeypatch.setattr(facts, "tracker_facts_for_numbers", records)
    monkeypatch.setattr(settings, "code_namespace", "code-x")
    monkeypatch.setattr(repos, "_registry_loaded", True)

    def code_search(read_from: str, rebound_to: str) -> None:
        async def request(self: object, name: str, args: object) -> dict[str, object]:
            bound["code-x"] = read_from
            numbered = await history.history_for_numbers(_NumberedItems(), ORG, "code-x", [117585])
            bound["code-x"] = rebound_to  # between the read and the answer's next turn
            return {"results": [], "history": numbered.section}

        monkeypatch.setattr(tools.Tools, "_request", request)

    async def unnoted(self: object, name: str, args: object) -> dict[str, object]:
        items = [{"number": 117585, "kind": "issue", "tracker": {"verdict": "bisected"}}]
        return {"results": [], "history": {"items": items}}

    asked = "Which code fixed issue 117585?"  # the host reads it with code.search
    code_search("secret", rebound_to="qa-open")
    with pytest.raises(ModelEndpointInsecure):
        await assistant(asked)
    monkeypatch.setattr(tools.Tools, "_request", unnoted)
    with pytest.raises(ModelEndpointInsecure):
        await assistant(asked)
    assert sent == []
    code_search("qa-open", rebound_to="secret")
    await assistant(asked)
    assert len(sent) == 1


async def test_an_assistant_tools_record_answer_is_judged_by_what_it_quotes(monkeypatch) -> None:
    """A memory.ask answered from a record quotes the code namespace's items and the
    tracker's records: the turns after it carry what the call noted, else text of no
    single namespace."""
    from server.assistant.app import agent, runtime, tools
    from server.llm import endpoint_posture

    async def affordable(*args: object) -> None:
        return None

    monkeypatch.setattr(runtime, "_afford", affordable)

    async def carried(result: dict[str, Any], *noted: tuple[str, str]) -> set[tuple[str, str]]:
        async def request(self: object, name: str, args: object) -> dict[str, Any]:
            for org, namespace in noted:
                endpoint_posture.quotes(org, namespace)
            return result

        monkeypatch.setattr(tools.Tools, "_request", request)
        state = agent.State()
        native = tools.Tools(ORG, "open", "t", "r")
        await agent._call(
            native, "loom_memory_ask", {"question": "q"}, origin="model_tool", state=state
        )
        return state.carried

    record = {"answer": "#117585 is an issue", "source": "record", "results": []}
    noted = [(ORG, "code-x"), (ORG, "qa-x")]
    assert await carried(record, *noted) == set(noted)
    assert await carried(record) == {(ORG, endpoint_posture.UNNAMED)}
    assert await carried({"answer": "An answer.", "source": "synthesized"}) == set()


async def test_what_a_tool_request_notes_reaches_its_receipt_through_the_mcp_transport(
    monkeypatch,
) -> None:
    """The tool call runs as its own request through the MCP transport, inside the
    answer's: what its handler notes reaches the receipt, and only that call's."""
    from dataclasses import replace
    from unittest.mock import AsyncMock

    from fastapi import FastAPI

    from server.assistant.app import tools
    from server.llm import endpoint_posture
    from server.operations.base import Role
    from server.transport import mcp, mcp_call
    from tests.unit.mcp_probe import _Out, serve_probe

    probe = serve_probe(monkeypatch)
    principal = replace(
        probe["tokens"]["alice"], consumer="loom-assistant", token_id="assistant-answer-notes"
    )
    noting = [True]

    async def handler(inp: Any) -> _Out:
        if noting[0]:
            endpoint_posture.quotes(inp.org, "qa-x")
            with endpoint_posture.carrying(["code-x"]):
                pass
        return _Out()

    op = replace(
        mcp_call.TOOLS_BY_NAME["loom_test_refusal_probe"],
        name="memory.get",
        handler=handler,
        idempotent=True,
        required_role=Role.VIEWER,
    )
    monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, "loom_memory_get", op)
    monkeypatch.setattr(settings, "mcp_auth_mode", "required")
    app = FastAPI()
    mcp.attach(app)
    monkeypatch.setattr(tools, "_app", app)
    monkeypatch.setattr(
        "server.auth.jwt.authenticate_token", AsyncMock(side_effect=lambda token: principal)
    )

    async def readable(auth: object, org: str, ns: str) -> tuple[bool, bool]:
        return (org, ns) == ("acme", "n"), False

    monkeypatch.setattr("server.transport.mcp_auth._may_read", readable)
    native = tools.Tools("acme", "n", "alice", "answer-notes")
    first = await native.call("loom_memory_get", {"memory_key": "one"}, origin="model_tool")
    assert first.quoted == {("acme", "qa-x"), ("acme", "code-x")}
    noting[0] = False
    second = await native.call("loom_memory_get", {"memory_key": "two"}, origin="model_tool")
    assert second.quoted == frozenset()


def test_a_held_call_answers_503_over_http(embedder, sent, monkeypatch) -> None:
    """Over the HTTP transport, a request whose model call is held answers 503
    MODEL_ENDPOINT_INSECURE and sends nothing: tracker.similar of a repository's linked
    trackers by issue number, the first tracker restricted."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from server.tracker.api.models import TrackerSimilarOutput
    from server.tracker.api.ops import tracker_similar
    from server.tracker.app import common, similar
    from server.tracker.app import source as tsource
    from server.transport import http as http_mod
    from tests.unit.mcp_probe import serve_probe

    trackers: list[str] = []

    async def linked(org: str, namespace: str) -> list[str]:
        return trackers

    class _First:
        async def similar_item(self, org: str, ns: str, number: int) -> dict[str, Any]:
            return {"title": f"crash in {ns}", "body": "the trace"}

    async def one(input: Any) -> TrackerSimilarOutput:  # each tracker's vector leg
        if input.namespace != trackers[0]:
            await similar._vector_query(_Index(), input, SimpleNamespace(number=0, title=""), None)
        return TrackerSimilarOutput()

    monkeypatch.setattr(common, "linked_trackers", linked)
    monkeypatch.setattr(tsource, "tracker_source", lambda org, ns: _First())
    monkeypatch.setattr(similar, "_similar_one", one)
    serve_probe(monkeypatch)
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", [tracker_similar])
    app = FastAPI()
    app.include_router(http_mod.build_router())

    def similar_to_7() -> httpx.Response:
        return TestClient(app).post(
            "/v1/tracker.similar",
            json={"namespace": "n", "issue_number": 7},
            headers={"Authorization": "Bearer alice"},
        )

    trackers[:] = ["secret", "qa-open"]
    held = similar_to_7()
    assert held.status_code == 503, held.text
    assert held.json()["detail"]["code"] == "MODEL_ENDPOINT_INSECURE"
    assert sent == []
    trackers[:] = ["qa-first", "qa-open"]
    assert similar_to_7().status_code == 200
    assert _texts(sent) == ["\ncrash in qa-first\nthe trace"]
