"""Bodies="source" serves a fact hit the evidence passage its own row
links to — once per evidence id, by rank, within the body budget, under the
request's run."""

from types import SimpleNamespace

import pytest

from server.memory.app.search import payload as h
from server.memory.domain.search_types import SHARED_AGENT


class _FakeCH:
    def __init__(self, links, passages):
        self.links, self.passages, self.sql = links, passages, []

    async def query_all(self, sql, params=None):
        self.sql.append((sql, params))
        if "memory_belief_sources" in sql:
            return self.links
        return self.passages


def _link(key, eid, user="u", ns="ns"):
    """A link as the read returns it: under the name a hit has for its memory."""
    return {"name": [ns, "a", user, "-", key], "evidence_id": eid}


def _hit(key, ns="ns", ents=None, user="u"):
    return SimpleNamespace(
        _row_identity=("a", user, "-"),
        memory_key=key,
        namespace=ns,
        source="fact",
        entities=ents or [],
        content_excerpt=f"fact {key}",
        score_components={},
        body_truncated=False,
    )


def _inp(**kw):
    base = dict(org="o", namespace="ns", bodies="source", body_budget_tokens=100, run_id="r1")
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.mark.asyncio
async def test_the_retry_pass_serves_no_passage_and_its_parent_serves_each_once(monkeypatch):
    """The iterative retry's pass is merged into its parent, which reads every row it
    serves: the retry reads and serves no passage, so a passage a parent row and a retry
    row both link to is served once across the merged list, on the row served first."""
    links = [
        _link("own", "e1"),
        _link("retry", "e1"),
    ]
    ch = _FakeCH(links, [{"eid": "e1", "body": "T" * 200}])
    monkeypatch.setattr(h, "get_client", lambda: ch)
    own, retry = _hit("own"), _hit("retry")
    assert await h._expand_source_bodies([retry], _inp(_merged_into_parent=True)) == (0, 0)
    assert (ch.sql, retry.content_excerpt) == ([], "fact retry")
    assert await h._expand_source_bodies([own, retry], _inp()) == (1, 0)
    assert [x.content_excerpt for x in (own, retry)] == ["T" * 200, "fact retry"]


@pytest.mark.asyncio
async def test_one_passage_per_evidence_by_rank_within_budget(monkeypatch):
    links = [
        _link("a", "e1"),
        _link("b", "e1"),
        _link("c", "e2"),
        _link("d", "e3"),
    ]
    passages = [
        {"eid": "e1", "body": "T" * 200},
        {"eid": "e2", "body": "U" * 200},
        {"eid": "e3", "body": "V" * 200},
    ]
    ch = _FakeCH(links, passages)
    monkeypatch.setattr(h, "get_client", lambda: ch)
    hits = [_hit("a"), _hit("b"), _hit("c"), _hit("d")]
    served, over = await h._expand_source_bodies(hits, _inp())  # budget 100 tokens = 400 chars
    assert served == 2 and over == 1
    assert hits[0].content_excerpt == "T" * 200 and hits[0].score_components["source_body"] == 1.0
    assert hits[1].content_excerpt == "fact b", "second hit on the same passage keeps its fact"
    assert hits[2].content_excerpt == "U" * 200
    assert hits[3].content_excerpt == "fact d", "over budget: fact text stays"
    ev_sql, ev_params = ch.sql[1]
    assert "run_id = {run_id:String}" in ev_sql and ev_params["run_id"] == "r1"
    # No FINAL on either read; the version column decides
    link_sql, _ = ch.sql[0]
    assert "FINAL" not in link_sql and "FINAL" not in ev_sql
    assert "argMax(content, created_at)" in ev_sql and "HAVING tomb_latest IS NULL" in ev_sql
    assert "Array(UUID)" in ev_sql


@pytest.mark.asyncio
async def test_cited_entities_hits_spend_first_and_other_modes_are_no_ops(monkeypatch):
    links = [
        _link("a", "e1"),
        _link("z", "e9"),
    ]
    passages = [
        {"eid": "e1", "body": "T" * 200},
        {"eid": "e9", "body": "Z" * 200},
    ]
    ch = _FakeCH(links, passages)
    monkeypatch.setattr(h, "get_client", lambda: ch)
    hits = [_hit("a"), _hit("z", ents=["zoey"])]
    served, over = await h._expand_source_bodies(
        hits, _inp(body_budget_tokens=50), prefer_entities=["zoey"]
    )
    assert served == 1 and over == 1 and hits[1].content_excerpt == "Z" * 200
    assert await h._expand_source_bodies([_hit("a")], _inp(bodies="unit")) == (0, 0)
    assert await h._expand_source_bodies([], _inp()) == (0, 0)


@pytest.mark.asyncio
async def test_no_links_or_read_failure_leaves_hits_untouched(monkeypatch):
    monkeypatch.setattr(h, "get_client", lambda: _FakeCH([], []))
    hits = [_hit("a")]
    assert await h._expand_source_bodies(hits, _inp()) == (0, 0)
    assert hits[0].content_excerpt == "fact a"

    class _Boom:
        async def query_all(self, *a, **k):
            raise RuntimeError("down")

    monkeypatch.setattr(h, "get_client", lambda: _Boom())
    assert await h._expand_source_bodies(hits, _inp()) == (0, 0)


@pytest.mark.asyncio
async def test_a_scoped_read_serves_its_own_users_passage_not_the_oldest_link(monkeypatch):
    """A row's oldest link may be a turn of another user or session. Under a user / session
    read scope the passage read is bound to that scope and the row's next link stands in."""
    links = [
        _link("k", "e-other"),
        _link("k", "e-mine"),
    ]

    class _Scoped(_FakeCH):
        async def query_all(self, sql, params=None):
            self.sql.append((sql, params))
            if "memory_belief_sources" in sql:
                return self.links
            # the passage read answers only rows of the bound user
            assert params.get("uid") == "alice" and params.get("sid") == "s1"
            return [{"eid": "e-mine", "body": "mine"}]

    ch = _Scoped(links, [])
    monkeypatch.setattr(h, "get_client", lambda: ch)
    hits = [_hit("k")]
    served, _ = await h._expand_source_bodies(hits, _inp(user_id="alice", session_id="s1"))
    assert served == 1 and hits[0].content_excerpt == "mine"
    ev_sql, _ = ch.sql[1]
    assert "user_id = {uid:String}" in ev_sql and "session_id = {sid:String}" in ev_sql


@pytest.mark.asyncio
async def test_two_rows_of_one_key_each_serve_the_passage_of_their_own_row(monkeypatch):
    """The request names no user, so the rows of both are served; the older link is alice's."""
    links = [_link("k", "e-alice", "alice"), _link("k", "e-bob", "bob")]
    passages = [{"eid": "e-alice", "body": "alice's turn"}, {"eid": "e-bob", "body": "bob's turn"}]
    ch = _FakeCH(links, passages)
    monkeypatch.setattr(h, "get_client", lambda: ch)
    hits = [_hit("k", user="bob"), _hit("k", user="alice"), _hit("k", user="carol")]
    assert await h._expand_source_bodies(hits, _inp()) == (2, 0)
    assert [x.content_excerpt for x in hits] == ["bob's turn", "alice's turn", "fact k"]
    sql, params = ch.sql[0]
    assert params["rows"] == [("a", user, "-", "k") for user in ("alice", "bob", "carol")]
    # The primary key selects the links of those rows' memories; the join names each.
    assert "AND (memory_key, memory_id) IN (" in sql and ") AS named\n" in sql


@pytest.mark.asyncio
async def test_a_labelled_row_serves_its_passage_only_under_its_targets_label_scope(monkeypatch):
    """A labelled row is stored in its target's derived shadow, which names it; its memory
    is read under the target's scope, whose condition admits only the label sets the
    request holds there. The shadow is never a target of its own, whose plain filter reads
    every row of it."""
    from server.core import label_scope
    from server.core.label_scope import LabelScope

    reads = []

    async def loader(org, targets):
        reads.append(targets)
        return LabelScope(targets=targets, shadows={"ns~derived": (7,)}, org=org)

    label_scope.install(loader)
    ch = _FakeCH([_link("k", "e1", ns="ns~derived")], [{"eid": "e1", "body": "labelled turn"}])
    monkeypatch.setattr(h, "get_client", lambda: ch)
    labelled = _hit("k")
    labelled._row_namespace = "ns~derived"
    assert await h._expand_source_bodies([labelled], _inp()) == (1, 0)
    assert labelled.content_excerpt == "labelled turn"
    assert reads == [("ns",)]
    sql, params = ch.sql[0]
    assert params["nss"] == ["ns~derived"]
    # The shadow's rows are admitted on the sets the request holds there, and no other.
    [ids] = [k for k, v in params.items() if v == [7]]
    assert "label_set_id" in sql and "{" + ids + ":Array(" in sql


@pytest.mark.asyncio
async def test_a_record_serves_the_passage_of_the_memory_it_cites_or_its_writers_row(monkeypatch):
    cited = "00000000-0000-0000-0000-00000000000c"

    def record(key, *parent):
        hit = _hit(key)
        hit.source, hit._row_identity, hit._record_parent = "record", None, parent
        return hit

    links = [
        {"name": ["ns", cited], "evidence_id": "e-cited"},
        _link("writer", "e-writer", "bob"),
        {"name": ["ns", "bob", "s1", "agentless"], "evidence_id": "e-agentless"},
    ]
    passages = [{"eid": link["evidence_id"], "body": link["evidence_id"]} for link in links]
    ch = _FakeCH(links, passages)
    monkeypatch.setattr(h, "get_client", lambda: ch)
    hits = [
        record("cites", cited, "a", "bob", "-"),
        record("writer", "", "a", "bob", "-"),
        record("agentless", "", "", "bob", "s1"),
    ]
    assert await h._expand_source_bodies(hits, _inp(agent="*")) == (3, 0)
    assert [x.content_excerpt for x in hits] == ["e-cited", "e-writer", "e-agentless"]


@pytest.mark.asyncio
async def test_a_shared_copy_and_a_hit_that_names_no_row_keep_their_text(monkeypatch):
    """A promoted copy has no links: those under its key are other rows'."""
    ch = _FakeCH([_link("k", "e1")], [{"eid": "e1", "body": "a private turn"}])
    monkeypatch.setattr(h, "get_client", lambda: ch)
    shared, unnamed = _hit("k"), _hit("k")
    shared._row_identity, unnamed._row_identity = (SHARED_AGENT, "-", "-"), None
    assert await h._expand_source_bodies([shared, unnamed], _inp()) == (0, 0)
    assert ch.sql == [] and [shared.content_excerpt, unnamed.content_excerpt] == ["fact k"] * 2


@pytest.mark.asyncio
async def test_a_passage_holding_a_credential_is_not_served(monkeypatch):
    # One turn can be the source of a plain fact and of a high one; the passage has no
    # sensitivity of its own, so the detector memory.set runs decides.
    links = [_link("a", "e1")]
    passages = [{"eid": "e1", "body": "deploy with sk-proj-" + "a" * 40 + " and oat milk"}]
    monkeypatch.setattr(h, "get_client", lambda: _FakeCH(links, passages))
    hits = [_hit("a")]
    served, _ = await h._expand_source_bodies(hits, _inp())
    assert served == 0 and hits[0].content_excerpt == "fact a"


@pytest.mark.asyncio
async def test_a_fact_the_unit_step_left_short_and_served_its_passage_names_no_call(monkeypatch):
    """`unit` runs first: a fact over its budget keeps the clip, with `body_truncated` and
    the memory.get in `next`. When its passage fits, the passage is served in its place, a
    whole body, so `next` names nothing to read."""
    links = [_link("a", "e1")]
    monkeypatch.setattr(h, "get_client", lambda: _FakeCH(links, [{"eid": "e1", "body": "T" * 200}]))
    hit = _hit("a")
    hit.body_truncated, hit.next = True, 'memory.get(namespace="ns", memory_key="a", agent="w")'
    served, over = await h._expand_source_bodies([hit], _inp())
    assert (served, over) == (1, 0)
    assert (hit.content_excerpt, hit.body_truncated, hit.next) == ("T" * 200, False, "")
