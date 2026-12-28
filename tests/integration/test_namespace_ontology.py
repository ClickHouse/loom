"""namespace.register_ontology and namespace.list_ontology over HTTP against the real
table: a relation's fields are stored and listed beside the seed vocabulary, each
registration is audited before and after, `audit.list` reads one term's history, a
seed relation is hidden rather than retired, the role and spelling checks refuse, two saves of one
term both land, a save over a term changed since it was read is refused naming who, a
save checks the rows another replica stored, and an entity type's parent type is stored,
listed, checked and named in the line agents read."""

from __future__ import annotations

import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any

import httpx

from tests.integration._eventually import wait_until
from tests.integration._payloads import _post
from tests.integration._resources import unique_org

_SEED = {
    "references",
    "duplicate_of",
    "parent_of",
    "blocks",
    "fixes",
    "reverts",
    "backport_of",
    "caused_by",
    "mentions",
    "member_of",
    "moved_to",
    "decided_in",
    "supersedes",
    "restates",
    "revises",
    "continues",
}


class _Namespace:
    def __init__(self, url: str, mint: Any, prefix: str) -> None:
        tag = uuid.uuid4().hex[:8]
        self.url, self.org, self.ns = url, unique_org(prefix), f"rel-{tag}"
        self.admin = mint(org=self.org, namespaces=[self.ns], roles=["admin"], subject=f"ada-{tag}")
        self.writer = mint(
            org=self.org, namespaces=[self.ns], roles=["writer"], subject=f"wes-{tag}"
        )

    def ask(self, op: str, token: str | None = None, **body: Any) -> httpx.Response:
        scope = {"org": self.org, "namespace": self.ns}
        return _post(self.url, token or self.admin, op, {**scope, **body})

    def ok(self, op: str, **body: Any) -> dict[str, Any]:
        r = self.ask(op, **body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        return r.json()

    def relations(self, **body: Any) -> dict[str, dict[str, Any]]:
        entries = self.ok("namespace.list_ontology", kind="relation_verb", **body)["entries"]
        return {e["name"]: e for e in entries}


def test_a_registered_relation_is_listed_beside_the_seed_and_audited(
    control_plane_url: str, mint_test_token: Any
) -> None:
    space = _Namespace(control_plane_url, mint_test_token, "relations")
    seeded = space.relations()
    assert set(seeded) == _SEED and {e["origin"] for e in seeded.values()} == {"seed"}
    assert seeded["fixes"]["created_by"] == "" and seeded["fixes"]["inverse"] == "fixed_by"

    out = space.ok(
        "namespace.register_ontology",
        kind="relation_verb",
        name="fixes",
        description="A change resolves an issue.",
        inverse="fixed_by",
        direction="item:change->item:issue",
        aliases=["closes"],
    )
    # A seed relation's row stays the seed's: the namespace keeps a copy of its fields.
    assert out["previous"]["origin"] == "seed" and out["entry"]["origin"] == "seed"
    fixes = space.relations()["fixes"]
    shown = ("inverse", "direction", "aliases", "origin", "copy_of", "from_types")
    assert {k: fixes[k] for k in shown} == {
        "inverse": "fixed_by",
        "direction": "item:change->item:issue",
        "aliases": ["closes"],
        "origin": "seed",
        "copy_of": "seed",
        "from_types": ["item"],
    }
    assert fixes["created_by"].startswith("ada-")

    def audited() -> dict[str, Any]:
        rows = space.ok("audit.list", event_type="namespace.register_ontology", limit=10)["rows"]
        assert rows, "no audit row yet"
        return dict(json.loads(rows[0]["subject"]))

    subject = wait_until(audited, description="the registration's audit row")
    assert (subject["name"], subject["before"]["origin"], subject["after"]["origin"]) == (
        "fixes",
        "seed",
        "seed",
    )
    assert subject["after"]["copy_of"] == "seed"
    assert subject["after"]["aliases"] == ["closes"]
    assert subject["after"]["description_chars"] == len("A change resolves an issue.")
    assert "created_by" not in subject["after"] and "A change" not in json.dumps(subject)


def test_audit_list_reads_one_terms_history(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when the term filter keeps another term's rows, the same name of another
    kind or a dry run, or reads a name sent without its kind or beside a document field;
    or when a row's verdict reads a retire after an acceptance as a rejection."""
    space = _Namespace(control_plane_url, mint_test_token, "term-history")
    for kind, name, status in [
        ("entity_type", "customer", "accepted"),
        ("entity_type", "customer", "tombstoned"),
        ("entity_type", "vendor", "accepted"),
        ("attribute", "customer", "pending"),
        ("attribute", "customer", "tombstoned"),
    ]:
        space.ok("namespace.register_ontology", kind=kind, name=name, status=status)
    preview = {"kind": "entity_type", "name": "customer", "dry_run": True}
    ch_client.insert(
        "loom.audit_log",
        [["namespace.register_ontology", space.org, space.ns, "itest", json.dumps(preview), "dry"]],
        column_names=["event_type", "org", "namespace", "actor", "subject", "request_id"],
    )

    def history(**filters: str) -> list[tuple[str, str, str, bool | None]]:
        rows = space.ok("audit.list", limit=50, **filters)["rows"]
        subjects = [json.loads(r["subject"]) for r in rows]
        return [
            (
                s["kind"],
                s["name"],
                s.get("after", {}).get("status", ""),
                s.get("after", {}).get("rejected"),
            )
            for s in subjects
        ]

    # Each register's row lands with a later async insert flush: every row, the dry run's
    # too, is read before any filter is checked.
    wait_until(
        lambda: len(history(event_type="namespace.register_ontology")) == 6,
        description="the five registers' audit rows and the dry run's",
    )
    assert history(term_kind="entity_type", term_name="customer") == [
        ("entity_type", "customer", "tombstoned", False),
        ("entity_type", "customer", "accepted", False),
    ]
    assert sorted(n for _, n, _, _ in history(term_kind="entity_type")) == [
        "customer",
        "customer",
        "vendor",
    ]
    assert history(term_kind="attribute", term_name="customer") == [
        ("attribute", "customer", "tombstoned", True),
        ("attribute", "customer", "pending", False),
    ]
    r = space.ask("audit.list", term_name="customer")
    assert r.status_code == 422, r.text[:300]
    assert r.json()["detail"]["reason"] == "term_kind_missing", r.text[:300]
    r = space.ask("audit.list", term_kind="entity_type", document="drive://doc-1")
    assert r.status_code == 422, r.text[:300]
    assert r.json()["detail"]["reason"] == "term_beside_document", r.text[:300]


def test_a_seed_relation_is_hidden_not_retired(
    control_plane_url: str, mint_test_token: Any
) -> None:
    space = _Namespace(control_plane_url, mint_test_token, "relations-hide")
    r = space.ask(
        "namespace.register_ontology",
        kind="relation_verb",
        name="backport_of",
        status="tombstoned",
    )
    assert r.status_code == 422, r.text[:300]
    assert (r.json()["detail"]["reason"], r.json()["detail"]["action"]) == (
        "inherited_term",
        "hide",
    )
    out = space.ok(
        "namespace.set_inherited_ontology", kind="relation_verb", name="backport_of", action="hide"
    )
    assert out["written"] and out["entry"]["hidden"]
    assert "backport_of" not in space.relations()
    hidden = space.relations(status="tombstoned")
    assert list(hidden) == ["backport_of"]
    assert (hidden["backport_of"]["origin"], hidden["backport_of"]["hidden"]) == ("seed", True)
    # The seed's fields still apply to the row, which sets none.
    assert hidden["backport_of"]["aliases"] == ["backports"]
    assert "backport_of" in space.relations(origin="seed", status=None)


def test_a_pending_seed_copy_hidden_and_shown_is_pending_again(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when Show stores a pending copy a Hide turned off as accepted: its unreviewed
    fields would apply."""
    space = _Namespace(control_plane_url, mint_test_token, "relations-pending")
    space.ok(
        "namespace.register_ontology",
        kind="relation_verb",
        name="backport_of",
        status="pending",
        inverse="backported_as",
    )
    body = {"kind": "relation_verb", "name": "backport_of"}
    hidden = space.ok("namespace.set_inherited_ontology", **body, action="hide")["entry"]
    assert (hidden["status"], hidden["hidden"], hidden["copy_of"]) == ("tombstoned", True, "seed")
    r = space.ask("namespace.set_inherited_ontology", **body, action="use_for_memory_facts")
    assert r.status_code == 422, r.text[:300]
    assert r.json()["detail"]["reason"] == "pending_copy", r.text[:300]
    space.ok("namespace.set_inherited_ontology", **body, action="show")
    shown = space.relations(status="pending")["backport_of"]
    assert (shown["status"], shown["hidden"], shown["copy_of"], shown["inverse"]) == (
        "pending",
        False,
        "seed",
        "backported_as",
    )
    assert shown["memory_facts"] is False


def test_a_writer_cannot_register_and_a_taken_spelling_is_refused(
    control_plane_url: str, mint_test_token: Any
) -> None:
    space = _Namespace(control_plane_url, mint_test_token, "relations-refused")
    r = space.ask(
        "namespace.register_ontology",
        space.writer,
        kind="relation_verb",
        name="closes",
        inverse="closed_by",
    )
    assert r.status_code == 403, r.text[:300]
    r = space.ask(
        "namespace.register_ontology",
        kind="relation_verb",
        name="triggers",
        aliases=["causes"],
    )
    assert r.status_code == 422, r.text[:300]
    detail = r.json()["detail"]
    assert (detail["reason"], detail["field"]) == ("relation_alias_conflict", "aliases[0]")
    assert (
        detail["message"]
        == "Not registered: causes is already a spelling of the relation caused_by."
    )
    assert "closes" not in space.relations(status=None)
    assert "triggers" not in space.relations(status=None)


def test_an_entity_type_takes_a_parent_type_that_is_checked_and_named_in_its_line(
    control_plane_url: str, mint_test_token: Any
) -> None:
    space = _Namespace(control_plane_url, mint_test_token, "types")
    space.ok("namespace.register_ontology", kind="entity_type", name="service")
    out = space.ok(
        "namespace.register_ontology",
        kind="entity_type",
        name="microservice",
        parent_type="service",
        usage_notes="One deployable.",
    )
    assert out["entry"]["parent_type"] == "service"
    listed = space.ok("namespace.list_ontology", kind="entity_type")["entries"]
    assert {e["name"]: e["parent_type"] for e in listed} == {
        "microservice": "service",
        "service": "",
    }
    r = space.ask(
        "namespace.register_ontology",
        kind="entity_type",
        name="service",
        parent_type="microservice",
    )
    assert r.status_code == 422, r.text[:300]
    detail = r.json()["detail"]
    assert (detail["reason"], detail["chain"]) == (
        "parent_type_cycle",
        ["service", "microservice", "service"],
    )
    r = space.ask(
        "namespace.register_ontology", kind="entity_type", name="service", status="tombstoned"
    )
    assert r.status_code == 422, r.text[:300]
    assert (r.json()["detail"]["reason"], r.json()["detail"]["children"]) == (
        "type_has_children",
        ["microservice"],
    )
    tried = space.ok(
        "namespace.try_ontology", entry={"kind": "entity_type", "name": "microservice"}
    )
    assert tried["preview"]["line"] == "microservice (a kind of service). Notes: One deployable."
    # The refusals stored nothing: service is still a live top-level type.
    listed = space.ok("namespace.list_ontology", kind="entity_type")["entries"]
    assert {(e["name"], e["status"], e["parent_type"]) for e in listed} == {
        ("microservice", "accepted", "service"),
        ("service", "accepted", ""),
    }


def test_two_saves_of_one_term_at_once_both_land(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when two saves of one term read the same stored row and the later insert
    drops the field the other one set."""
    space = _Namespace(control_plane_url, mint_test_token, "ontology-turns")
    names = [f"term{i}" for i in range(6)]
    for name in names:
        space.ok("namespace.register_ontology", kind="entity_type", name=name)

    def save(name: str, fields: dict[str, Any]) -> Any:
        return space.ask("namespace.register_ontology", kind="entity_type", name=name, **fields)

    answers: list[Any] = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        # One term's two saves at once, each waiting for the other alone. A queue of saves
        # of the namespace can keep one waiting past the claim's 5 s, a 503 that the
        # dashboard and the SDK send again; this test sends each save once.
        for name in names:
            both = [
                pool.submit(save, name, {"usage_notes": "Counted in cents."}),
                pool.submit(save, name, {"aliases": [f"{name} account"]}),
            ]
            answers += [f.result() for f in both]
    refused = [r.text[:300] for r in answers if r.status_code != 200]
    assert refused == []
    listed = {
        e["name"]: e
        for e in space.ok("namespace.list_ontology", kind="entity_type", names=names)["entries"]
    }
    assert {n: (listed[n]["usage_notes"], listed[n]["aliases"]) for n in names} == {
        n: ("Counted in cents.", [f"{n} account"]) for n in names
    }


def test_a_save_over_a_term_changed_since_it_was_read_names_who_and_writes_nothing(
    control_plane_url: str, mint_test_token: Any
) -> None:
    space = _Namespace(control_plane_url, mint_test_token, "ontology-moved")
    other = mint_test_token(
        org=space.org, namespaces=[space.ns], roles=["admin"], subject="ann-moved"
    )
    space.ok("namespace.register_ontology", kind="entity_type", name="customer")

    def read() -> dict[str, Any]:
        [entry] = space.ok("namespace.list_ontology", kind="entity_type", names=["customer"])[
            "entries"
        ]
        return entry

    seen = read()["sha256"]
    r = space.ask(
        "namespace.register_ontology",
        other,
        kind="entity_type",
        name="customer",
        description="Pays monthly.",
        if_match_sha256=seen,
    )
    assert r.status_code == 200, r.text[:300]
    now = read()
    assert r.json()["sha256"] == now["sha256"] != seen
    r = space.ask(
        "namespace.register_ontology",
        kind="entity_type",
        name="customer",
        description="Pays yearly.",
        if_match_sha256=seen,
    )
    assert r.status_code == 409, r.text[:300]
    detail = r.json()["detail"]
    assert {k: detail[k] for k in ("reason", "current_sha256", "changed_by")} == {
        "reason": "ontology_entry_moved",
        "current_sha256": now["sha256"],
        "changed_by": "ann-moved",
    }
    assert detail["message"].startswith("customer changed since it was read: ann-moved changed")
    assert read()["description"] == "Pays monthly."
    # A term added since a read that found none is refused the same way.
    r = space.ask(
        "namespace.register_ontology", kind="entity_type", name="customer", if_match_sha256="absent"
    )
    assert (r.status_code, r.json()["detail"]["reason"]) == (409, "ontology_entry_moved")
    # Sent with the digest it holds now, the save lands; sent again, it writes nothing.
    again = {"kind": "entity_type", "name": "customer", "description": "Pays yearly."}
    out = space.ok("namespace.register_ontology", **again, if_match_sha256=now["sha256"])
    assert (out["written"], read()["description"]) == (True, "Pays yearly.")
    assert space.ok("namespace.register_ontology", **again)["written"] is False


def test_a_save_checks_an_alias_another_replica_stored_after_this_one_read(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when the register checks names against this server's cached snapshot, which
    does not hold a row another replica stored after the cache was read."""
    space = _Namespace(control_plane_url, mint_test_token, "ontology-replica")
    space.ok("namespace.register_ontology", kind="entity_type", name="customer")
    # A closure read caches the namespace's snapshot on this server; its answer is not
    # what the test reads.
    space.ask("facts.traverse", seed_entity="checkout", relations=["blocks"], closure="out")
    at = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    row = {
        "org": space.org,
        "namespace": space.ns,
        "kind": "entity_type",
        "name": "account",
        "status": "accepted",
        "description": "",
        "cardinality": "",
        "created_by": "another-replica",
        "created_at": at,
        "updated_at": at,
        "aliases": ["patron"],
        "ever_accepted": 1,
    }
    ch_client.insert("loom.namespace_ontology", [list(row.values())], column_names=list(row))
    r = space.ask(
        "namespace.register_ontology", kind="entity_type", name="customer", aliases=["patron"]
    )
    assert r.status_code == 422, r.text[:300]
    detail = r.json()["detail"]
    assert (detail["reason"], detail["other"]) == ("alias_taken", "account")
