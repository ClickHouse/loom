"""Bodies="source" serves a fact hit the evidence passage its own row
links to — once per evidence id, by rank, within the body budget, under the
request's run."""

from types import SimpleNamespace

import pytest

from server.memory.api.models_search import _MemorySearchHit
from server.memory.app.search import payload as h
from server.memory.domain.probation import is_probationary
from server.memory.domain.prompt_fence import fence_untrusted
from server.memory.domain.search_types import SHARED_AGENT

NONCE = "0a1b2c3d"


def _stored(passages, params):
    """`passages` as the evidence read answers its `(namespace, evidence_id)` pairs: each
    stored under the name that asks for it."""
    return [
        {**p, "namespace": ns} for ns, eid in params["pairs"] for p in passages if p["eid"] == eid
    ]


class _FakeCH:
    def __init__(self, links, passages):
        self.links, self.passages, self.sql = links, passages, []

    async def query_all(self, sql, params=None):
        self.sql.append((sql, params))
        if "memory_belief_sources" in sql:
            return self.links
        return _stored(self.passages, params)


def _link(key, eid, user="u", ns="ns"):
    """A link as the read returns it: under the name a hit has for its memory, stored
    beside it."""
    return {"name": [ns, "a", user, "-", key], "namespace": ns, "evidence_id": eid}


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
    # One read for every turn of the page, each keyed by the name its link is stored in.
    assert len(ch.sql) == 2
    assert "(namespace, evidence_id) IN {pairs:Array(Tuple(String, UUID))}" in ev_sql
    assert ev_params["pairs"] == [("ns", "e1"), ("ns", "e2"), ("ns", "e3")]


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
            return _stored([{"eid": "e-mine", "body": "mine"}], params)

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
    # The latest row of each key and turn of those rows' keys is picked, the links of their
    # memories kept, and each named.
    assert "WHERE tombstoned_at IS NULL AND has(read_memories, (memory_key, link_memory))" in sql
    assert "ARRAY JOIN arrayFilter(" in sql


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
    # Its links are read under the shadow and the target, each joined to a memory of the
    # shadow.
    assert params["linked"] == ["ns", "ns~derived"]
    assert params["homes"] == [("ns", "ns~derived"), ("ns~derived", "ns~derived")]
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
        {"name": ["ns", cited], "namespace": "ns", "evidence_id": "e-cited"},
        _link("writer", "e-writer", "bob"),
        {"name": ["ns", "bob", "s1", "agentless"], "namespace": "ns", "evidence_id": "e-agentless"},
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


def _served_as_mcp(hit) -> dict:
    """`hit` as the MCP transport serves it: its wire model dumped, then fenced."""
    wire = _MemorySearchHit(
        memory_key=hit.memory_key,
        memory_type="semantic",
        content_excerpt=hit.content_excerpt,
        distance=0.2,
        similarity=0.8,
        source_class=hit.source_class,
    )
    (served,) = fence_untrusted({"results": [wire.model_dump(mode="json")]}, NONCE)[0]["results"]
    return served


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("own", "evidence", "named"),
    [
        ("asserted", "imported", "imported"),
        # An evidence row that stores no class, or one Loom does not know, is copied text.
        ("asserted", "", "imported"),
        ("asserted", "mirrored", "imported"),
        ("asserted", "external", "external"),
        ("asserted", "asserted", "asserted"),
        ("imported", "asserted", "imported"),
        ("derived", "asserted", "derived"),
    ],
)
async def test_a_hit_served_its_passage_names_the_stricter_of_its_class_and_the_evidence_s(
    monkeypatch, own, evidence, named
):
    """The passage is the evidence row's text, not the fact's: a hit served it names the
    stricter of its own class and the class the evidence row stores, so the transport
    fences a copied passage under a fact written in Loom. A hit that keeps its fact text
    keeps its class. Fails when the passage is served under the hit's class alone."""
    links = [_link("a", "e1"), _link("b", "e2")]
    ch = _FakeCH(links, [{"eid": "e1", "body": "Call the desk.", "source_class": evidence}])
    monkeypatch.setattr(h, "get_client", lambda: ch)
    served, kept = _hit("a"), _hit("b")
    served.source_class = kept.source_class = own
    assert await h._expand_source_bodies([served, kept], _inp()) == (1, 0)
    assert (served.content_excerpt, served.source_class) == ("Call the desk.", named)
    assert (kept.content_excerpt, kept.source_class) == ("fact b", own)
    ev_sql, _ = ch.sql[1]
    assert "argMax(source_class, created_at) AS source_class" in ev_sql
    fenced = f"<<data content_excerpt {NONCE}>>\nCall the desk.\n<</data {NONCE}>>"
    copied = named in ("imported", "external")
    assert _served_as_mcp(served)["content_excerpt"] == (fenced if copied else "Call the desk.")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("own", "verified", "repeats", "evidence", "held"),
    [
        # A hit probation held by its own row stays held under the passage's class.
        ("external", False, None, "", True),
        ("external", False, None, "imported", True),
        ("external", False, None, "asserted", True),
        ("imported", False, True, "asserted", True),
        # An evidence row carries no attestation, and the fact's binds the fact's text.
        ("external", True, None, "external", True),
        ("asserted", True, None, "external", True),
        ("asserted", False, None, "external", True),
        ("imported", False, False, "external", True),
        # Under an `external` fact a passage that stores no class Loom knows is held: the
        # fact's attestation binds the fact's text alone.
        ("external", True, None, "", True),
        ("external", True, None, "mirrored", True),
        # Neither the hit's own row nor the passage is an `external` row nobody attested.
        ("external", True, None, "asserted", False),
        ("external", True, None, "imported", False),
        ("asserted", True, None, "", False),
        ("asserted", False, None, "imported", False),
        ("asserted", False, None, "", False),
        ("imported", False, False, "asserted", False),
    ],
)
async def test_probation_holds_a_hit_served_the_passage_of_an_external_row_nobody_attested(
    monkeypatch, own, verified, repeats, evidence, held
):
    """`memory.ask` holds a hit out of its answer by the text the hit shows
    (`is_probationary`). A hit served its passage shows the evidence row's text, which no
    attestation binds, so the hit names none: probation holds it when that row stores
    `external`, or stores no class Loom knows under an `external` fact, and goes on
    holding a hit it held before the passage gave it another class. Fails when the class
    a hit takes from its passage, or the attestation of its own row, admits such a hit,
    or when a hit served its passage still names its row's attestation."""
    links = [_link("a", "e1"), _link("b", "e2")]
    ch = _FakeCH(links, [{"eid": "e1", "body": "Call the desk.", "source_class": evidence}])
    monkeypatch.setattr(h, "get_client", lambda: ch)
    served, kept = _hit("a"), _hit("b")
    for hit in (served, kept):
        hit.source_class, hit.verified = own, verified
        hit._repeats_unattested_external = repeats
    before = is_probationary(kept)
    assert await h._expand_source_bodies([served, kept], _inp()) == (1, 0)
    assert served.content_excerpt == "Call the desk."
    assert (is_probationary(served), served.verified) == (held, False)
    # A hit that keeps its fact text is read as it was.
    assert (kept._repeats_unattested_external, is_probationary(kept)) == (repeats, before)
    assert kept.verified is verified


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("memory_held", "evidence", "held"),
    [
        (True, "", True),
        (True, "mirrored", True),
        (True, "external", True),
        # A passage whose row stores a class Loom knows is read by that class.
        (True, "extracted", False),
        (False, "", False),
    ],
)
async def test_probation_holds_a_records_unclassed_passage_of_an_external_memory_nobody_attested(
    monkeypatch, memory_held, evidence, held
):
    """A typed record is served the passage of the memory it cites and names its own
    class, not that memory's. `memory.ask` holds the record when the passage's row stores
    no class Loom knows and the cited memory is an `external` row no attestation covers
    (`memory_held`, which the link read answers), as the deep pass holds that turn. Fails
    when the record's own class alone decides, and such a passage stays in the pool."""
    cited = "00000000-0000-0000-0000-00000000000c"
    link = {"name": ["ns", cited], "namespace": "ns", "evidence_id": "e1"}
    link["memory_held"] = int(memory_held)
    ch = _FakeCH([link], [{"eid": "e1", "body": "Call the desk.", "source_class": evidence}])
    monkeypatch.setattr(h, "get_client", lambda: ch)
    record = _hit("cites")
    record.source, record._row_identity = "record", None
    record._record_parent = (cited, "a", "bob", "-")
    record.source_class, record.verified = "asserted", False
    assert await h._expand_source_bodies([record], _inp(agent="*")) == (1, 0)
    assert record.content_excerpt == "Call the desk."
    assert is_probationary(record) is held
    links_sql, _ = ch.sql[0]
    assert "named.4 AS memory_held" in links_sql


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
