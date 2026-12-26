"""An admin reviews entity suggestions and erases a person, through the `loom` command
against the answers each step's op serves (`tests/unit/journey_answers.py`).

The person's chat and code-host records stay two suggestions apart until a `same`
decision joins them, and part again when it is revoked. The org admin previews the person
with a supplied code-host login and the rows the identifier search found
(`tests/fixtures/added_rows_search.json`) and exports them; a platform admin and the
admin of the restricted namespace `r1` preview and export their own reach. Each erases
from its own preview and reads a receipt naming the namespaces reached, its view's fixed
sentence, the native kinds matched and no residue. The org admin's preview of every
namespace then lists and erases what the scoped erasure left outside its reach, and the
user erasure and the evidence pack follow.
"""

from __future__ import annotations

import asyncio
import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from loom.erasure import speaker_request_from_preview

from server.erasure.api.erasure import ErasureStatusOutput
from server.erasure.domain.added_rows import (
    FOLLOW_UP_LINE,
    LABEL_WORDS,
    UNRECORDED_WORDS,
    AddedKind,
    Label,
    words_of,
)
from server.erasure.domain.scope_sentences import (
    DERIVED_LINE,
    EXPORT_OUTSIDE_SENTENCE,
    OUTSIDE_LINE,
    SCOPE_SENTENCES,
    UNATTRIBUTED_CLAUSE,
    USER_ERASURE_SENTENCE,
    View,
)
from server.insights.api.models_reads import ReceiptRow
from server.insights.app import compliance_sections as sections
from server.insights.domain.compliance import MANIFEST_SENTENCES
from tests.unit._audit_key_fake import fake_audit_key
from tests.unit._evidence_pack import capture, pack_bytes, plan_of
from tests.unit.journey_answers import Answer, Journey, as_caller, journey_answers, served

ORG = "acme"
ORG_ADMIN, PLATFORM, R1_ADMIN = "kim@example.com", "pat@example.com", "rae@example.com"
EMAIL, NAME, LOGIN = "ana.ruiz@example.com", "Ana Ruiz", "github:octo-ana"
FIXTURE = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures" / "added_rows_search.json").read_text()
)
# The person's two records the suggestion pass pairs: a code-host account and a chat
# member, which share no verified key.
CODE_HOST, CHAT = "entity:person/github:octo-ana", "entity:person/slack:u01ana"
# Each account the previews match: kind -> (id, the step that found it).
ACCOUNTS = {
    "slack": ("U01ANA", "slack_id"),
    "github": ("octo-ana", "supplied"),
    "linear": ("usr-7a", "email"),
    "notion": ("usr-3c", "email"),
}
STEP_WORDS = {
    "slack_id": "found from the email by the workspace",
    "supplied": "given",
    "email": "found from the email",
}
AT = "2026-06-03T10:00:00Z"


def _desk(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, who: str) -> Path:
    """The commands after this one run as `who`, in their own working directory."""
    as_caller(monkeypatch, who)
    desk = tmp_path / who.partition("@")[0]
    desk.mkdir(exist_ok=True)
    monkeypatch.chdir(desk)
    return desk


def _loom(journey: Journey, capsys: pytest.CaptureFixture[str], *argv: str) -> str:
    code = journey.loom(*argv)
    printed = capsys.readouterr()
    assert code == 0, printed.err
    return printed.out


def _whoami(who: str) -> Answer:
    return Answer("whoami", 200, {"authenticated": True, "subject": who})


# ============================================================
# Answers
# ============================================================


def _suggestions(decision: dict[str, Any] | None = None) -> Answer:
    """The namespace's person suggestions: the code-host and chat records, paired by
    their names alone; decided while `decision` holds them."""
    pair = {
        "kind": "person",
        "left": CODE_HOST,
        "right": CHAT,
        "left_view": {"end": "record", "names": ["Ana R.", "octo-ana"], "origin": "github"},
        "right_view": {"end": "record", "names": [NAME], "origin": "slack"},
        "pair_kind": "record_record",
        "evidence": {"shared_keys": [], "name_score": 0.86, "co_mentions": 4},
        "state": "decided" if decision else "open",
        "opened_at": "2026-06-01T08:00:00Z",
        "decision": decision,
    }
    return served("entity.suggestions", {"pairs": [pair], "open_total": 0 if decision else 1})


def _address_decision(revoked: bool) -> dict[str, Any]:
    decision = {
        "decision_id": "ed-5d1",
        "decision": "same",
        "left": CODE_HOST,
        "right": CHAT,
        "pair_kind": "record_record",
        "keep": CHAT,
        "reason": "The same person: the account settings link both.",
        "actor": ORG_ADMIN,
        "decided_at": "2026-06-02T09:00:00Z",
    }
    if revoked:
        decision |= {
            "revoked_by": ORG_ADMIN,
            "revoked_at": "2026-06-02T09:30:00Z",
            "revoke_reason": "Linked by mistake.",
        }
    return decision


def _decided(revoked: bool) -> Answer:
    return served(
        "entity.decide",
        {
            "dry_run": False,
            "decision_id": "ed-5d1",
            "applied": True,
            "address_decision": _address_decision(revoked),
        },
    )


def _document(uri: str, title: str, item_type: str, basis: str, turns: int) -> dict[str, Any]:
    return {
        "source_uri": uri,
        "title": title,
        "item_type": item_type,
        "revision": 2,
        "matched_names": [NAME],
        "selected_names": [NAME],
        "match_basis": basis,
        "turns": turns,
        "turn_sha256s": [f"{i:x}" * 64 for i in range(turns)],
    }


def _matched(*kinds: str) -> list[dict[str, Any]]:
    return [
        {"kind": k, "id": ACCOUNTS[k][0], "id_sha256": k[0] * 64, "step": ACCOUNTS[k][1]}
        for k in kinds
    ]


def _block(namespace: str, *documents: dict[str, Any], **more: Any) -> dict[str, Any]:
    empty = (
        "unchecked", "resolved", "name_suggestions", "titles_naming", "held",
        "decisions_quoting", "decisions_naming", "changes",
    )  # fmt: skip
    return {
        "namespace": namespace,
        "documents": list(documents),
        **{field: [] for field in empty},
        "mentions": 0,
        **more,
    }


def _preview(preview_id: str, *blocks: dict[str, Any], **more: Any) -> Answer:
    return served(
        "erasure.speaker_preview",
        {
            "namespaces": list(blocks),
            "preview_id": preview_id,
            "preview_sha256": preview_id[-1] * 64,
            "leads_with_unchecked": False,
            "as_of": AT,
            "derived_line": DERIVED_LINE,
            **more,
        },
    )


def _added_rows() -> list[dict[str, Any]]:
    """The org admin's preview's labels for the search file's rows: each with the lines
    that name the person now."""

    def row(
        ns: str, key: str, kind: AddedKind, label: Label, *lines: tuple[int, str, str], **flags: Any
    ) -> dict[str, Any]:
        synced = bool(flags.get("synced"))
        return {
            "namespace": ns,
            "key": key,
            "kind": kind,
            "label": label,
            "words": words_of(label, kind, synced=synced)
            if label == "erased_whole"
            else LABEL_WORDS[label],
            "erases": label != "matched_name_only",
            "lines": [{"line": n, "text": t, "kind": form} for n, t, form in lines],
            **flags,
        }

    memory = FIXTURE["pages"][2]["memories"][0]
    return [
        row(
            "eng", "drive://acme/budget", "document", "erased_whole",
            (4, f"owner: {EMAIL}", "identifier"), (9, f"cc {EMAIL}", "identifier"), synced=True,
        ),
        row(
            "eng", "repo-doc:r1:README.md", "document", "head_kept",
            (12, "maintainer: @octo-ana", "identifier"), repo_file=True,
        ),
        row(
            "ops", "upload://acme/handbook.md", "document", "matched_name_only",
            (2, f"{NAME} runs onboarding", "name"),
        ),
        row("eng", memory, "memory", "erased_whole", (1, f"{EMAIL} owns the budget", "identifier")),
    ]  # fmt: skip


def _org_admins_preview() -> Answer:
    eng = _block(
        "eng",
        _document("slack://T1/C7/1717.01", "#release-planning", "slack_thread", "slack_id", 3),
        _document("github://acme/app/issues/42", "Export fails", "issue_thread", "uid", 2),
        _document("linear://acme/issue/ENG-7", "Quarterly roadmap", "issue_thread", "uid", 1),
        _document("notion://acme/page/checklist", "Checklist", "other_document", "uid", 2),
        matched_ids=_matched("slack", "github", "linear", "notion"),
    )
    unread = FIXTURE["pages"][2]["memories"][1]
    return _preview(
        "pv-org-1",
        eng,
        _block("ops"),
        decisions_reach="org",
        added_rows=_added_rows(),
        added_rows_total=4,
        added_unrecorded=[
            {"key": unread, "reason": "missing", "words": UNRECORDED_WORDS["missing"]}
        ],
        follow_up_line=FOLLOW_UP_LINE,
    )


def _platform_admins_preview() -> Answer:
    page = _document("notion://acme/page/welcome", "Welcome", "other_document", "uid", 1)
    return _preview(
        "pv-plat-2",
        _block("onboarding", page, matched_ids=_matched("notion")),
        decisions_reach="org",
    )


def _r1_admins_preview() -> Answer:
    issue = _document("github://acme/contracts/issues/3", "Renewal", "issue_thread", "uid", 2)
    r1 = _block("r1", issue, matched_ids=_matched("github"), derived_outside_scope=1)
    return _preview("pv-r1-3", r1, decisions_reach="scope", outside_line=OUTSIDE_LINE)


def _receipt_row(namespace: str, n: int) -> dict[str, Any]:
    return ReceiptRow(
        ts=datetime(2026, 6, 3, 9, n, tzinfo=UTC),
        receipt_id=f"rr-{n}",
        store="ordinary",
        request_id=f"req-{n}",
        operation="knowledge.get",
        namespace=namespace,
        kind="document",
        item_key=f"slack://T1/C7/{n}",
        actor="bot:helper",
        person=EMAIL,
    ).model_dump(mode="json")


def _speaker_export(
    saved: Path, requester: str, view: View, reach: list[str], **sections_: list[dict[str, Any]]
) -> Answer:
    """`erasure.export` of the person scope the saved preview builds: one page, each
    section in `sections_` and the read receipts of the namespaces in `reach`."""
    scope = speaker_request_from_preview(json.loads(saved.read_text()), requester=requester)
    rows = {"read_receipts": [_receipt_row(ns, i) for i, ns in enumerate(reach)], **sections_}
    return served(
        "erasure.export",
        {
            "exported_at": AT,
            "as_of": AT,
            "org": ORG,
            "scope_type": "speaker",
            "scope_value": scope["scope_value"],
            "requester": requester,
            "counts": {name: len(r) for name, r in rows.items()},
            **{name: {"rows": r, "count": len(r)} for name, r in rows.items()},
            "matched_ids": [
                {"kind": m["kind"], "id_sha256": m["id_sha256"], "step": m["step"]}
                for b in json.loads(saved.read_text())["answer"]["namespaces"]
                for m in b.get("matched_ids") or []
            ],
            "scope": {"namespaces": reach, "user_ids": [EMAIL] if view == "org_admin" else []},
            "scope_sentence": f"{SCOPE_SENTENCES[view]} {EXPORT_OUTSIDE_SENTENCE}",
            "user_erasure_sentence": USER_ERASURE_SENTENCE,
        },
    )


def _item(namespace: str, uri: str) -> dict[str, Any]:
    return {"namespace": namespace, "source_uri": uri, "turns": [{"speaker": NAME, "text": "…"}]}


def _started(erasure_id: str) -> Answer:
    return served(
        "erasure.request",
        {"erasure_id": erasure_id, "status": "in_progress", "steps": [], "requested_at": AT},
    )


def _stores() -> list[dict[str, Any]]:
    return [
        {"store": store, "label": label, "residue": 0, "rows": rows, "step": step}
        for store, label, rows, step in (
            ("loom.knowledge_chunks", "document chunks", 9, "speaker.rewrite"),
            ("loom.knowledge_versions", "document versions", 4, "speaker.purge_versions"),
            ("loom.entity_records", "entity records", 2, "speaker.entities"),
        )
    ]


def _receipt(
    erasure_id: str, requester: str, view: View, reach: list[str], kinds: list[str], **more: Any
) -> dict[str, Any]:
    """A completed person erasure's receipt, with nothing left in any store it reached."""
    receipt = {
        "found": True,
        "erasure_id": erasure_id,
        "org": ORG,
        "scope_type": "speaker",
        "scope_value": json.dumps({"identifiers": {"emails": 1, "upstream_ids": 1}}),
        "requester": requester,
        "status": "completed",
        "requested_at": AT,
        "completed_at": "2026-06-03T10:04:00Z",
        "residue_count": 0,
        "residue": {},
        "verified_at": "2026-06-03T10:04:00Z",
        "copies_reached": _stores(),
        "waiting_on_holds": [],
        "documents_rewritten": 1,
        "turns_removed": 2,
        "matched_ids": [{"kind": k, "id_sha256": k[0] * 64, "step": ACCOUNTS[k][1]} for k in kinds],
        "unattributed": UNATTRIBUTED_CLAUSE,
        "scope_sentence": SCOPE_SENTENCES[view],
        "reached_namespaces": reach,
        "derived_erased": {},
        "derived_scrubbed": {},
        "derived_line": DERIVED_LINE,
        "user_erasure_sentence": USER_ERASURE_SENTENCE,
        **more,
    }
    served("erasure.status", receipt)
    return receipt


# ============================================================
# Steps
# ============================================================


def _suggestions_read(journey: Journey, capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    out = _loom(journey, capsys, "call", "entity.suggestions", "namespace=eng", "kind=person")
    assert EMAIL not in out  # evidence names the keys both ends hold, never their values
    [pair] = json.loads(out)["pairs"]
    return dict(pair)


def _suggestions_pair_records_by_their_evidence(
    journey: Journey, capsys: pytest.CaptureFixture[str]
) -> None:
    """The code-host and chat records share no verified key, so the suggestion pass
    pairs them by their names for an admin to decide: they are not one entity."""
    journey.queue(_suggestions())
    pair = _suggestions_read(journey, capsys)
    assert (pair["state"], pair["decision"]) == ("open", None)
    assert {pair["left_view"]["origin"], pair["right_view"]["origin"]} == {"github", "slack"}
    assert pair["evidence"] == {"shared_keys": [], "name_score": 0.86, "co_mentions": 4}


def _a_same_decision_joins_the_pair_until_revoked(
    journey: Journey, capsys: pytest.CaptureFixture[str]
) -> None:
    """`same` joins the two records, and the next listing shows the decision; the revoke
    parts them, and the next listing shows the pair open again."""
    journey.queue(
        _decided(False),
        _suggestions(_address_decision(False)),
        _decided(True),
        _suggestions(),
    )
    decide = ["call", "entity.decide", "namespace=eng", "dry_run:=false"]
    _loom(
        journey, capsys, *decide, "decision=same", f"entity={CODE_HOST}", f"other={CHAT}",
        f"keep={CHAT}", "reason=The same person: the account settings link both.",
    )  # fmt: skip
    pair = _suggestions_read(journey, capsys)
    assert pair["state"] == "decided"
    assert (pair["decision"]["decision_id"], pair["decision"]["actor"]) == ("ed-5d1", ORG_ADMIN)
    _loom(
        journey, capsys, *decide, "decision=revoke", "decision_id=ed-5d1",
        "reason=Linked by mistake.",
    )  # fmt: skip
    pair = _suggestions_read(journey, capsys)
    assert (pair["state"], pair["decision"]) == ("open", None)
    same, revoke = journey.bodies("entity.decide")
    assert (same["decision"], same["entity"], same["other"], same["dry_run"]) == (
        "same",
        CODE_HOST,
        CHAT,
        False,
    )
    assert (revoke["decision"], revoke["decision_id"]) == ("revoke", "ed-5d1")


def _accounts_shown_with_their_steps(out: str, kinds: list[str]) -> None:
    for kind in kinds:
        ident, step = ACCOUNTS[kind]
        assert f"Matched: {kind} {ident}  {STEP_WORDS[step]}" in out, out


def _org_admin_previews_with_added_rows_and_exports(
    journey: Journey, capsys: pytest.CaptureFixture[str], desk: Path
) -> None:
    """The org admin previews the person with the code-host login the person confirmed
    and the identifier search's rows, then exports: each added row marked as added, and
    the read receipts naming the person in the preview's namespaces."""
    (desk / "rows.json").write_text(FIXTURE["file"], encoding="utf-8")
    journey.queue(_org_admins_preview())
    out = _loom(
        journey, capsys, "erasure", "speaker", "preview", "--namespace", "eng", "--namespace",
        "ops", "--email", EMAIL, "--upstream-id", LOGIN, "--add-rows", "rows.json",
        "--save", "p.json",
    )  # fmt: skip
    [sent] = journey.bodies("erasure.speaker_preview")
    assert sent["added_rows"] == FIXTURE["pages"]
    assert (sent["identifiers"]["emails"], sent["identifiers"]["upstream_ids"]) == (
        [EMAIL],
        [LOGIN],
    )
    _accounts_shown_with_their_steps(out, ["slack", "github", "linear", "notion"])
    assert "Rows added from the identifier search (4; " in out, out
    for row in _added_rows():
        assert f"{row['words']}  {row['namespace']}/{row['key']}" in out, out
    unread = FIXTURE["pages"][2]["memories"][1]
    assert f"  {unread}: {UNRECORDED_WORDS['missing']}" in out, out

    added = _added_rows()
    journey.queue(
        _whoami(ORG_ADMIN),
        _speaker_export(
            desk / "p.json", ORG_ADMIN, "org_admin", ["eng", "ops"],
            items=[_item("eng", "github://acme/app/issues/42")],
            added_rows=[
                {**{k: r[k] for k in ("namespace", "key", "kind", "label")}, "added": True,
                 "lines": [{"line": x["line"], "text": x["text"]} for x in r["lines"]],
                 "text": "…"}
                for r in added
            ],
        ),
    )  # fmt: skip
    out = _loom(
        journey, capsys, "erasure", "speaker", "export", "--preview-file", "p.json",
        "--out", "person.json",
    )  # fmt: skip
    assert "Exported to person.json in 1 page: " in out, out
    exported = json.loads((desk / "person.json").read_text())
    assert [(r["namespace"], r["key"], r["added"]) for r in exported["added_rows"]] == [
        (r["namespace"], r["key"], True) for r in added
    ]
    assert {r["namespace"] for r in exported["read_receipts"]} == {"eng", "ops"}
    assert all(r["person"] == EMAIL for r in exported["read_receipts"])
    [export] = journey.bodies("erasure.export")
    assert (export["scope_type"], export["requester"]) == ("speaker", ORG_ADMIN)


def _reach_of(path: Path) -> set[str]:
    """The namespaces an export file's rows are of."""
    held = json.loads(path.read_text())
    return {
        str(r["namespace"])
        for name in ("items", "added_rows", "read_receipts")
        for r in held.get(name) or []
    }


def _scoped_admins_preview_and_export_their_reach(
    journey: Journey,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The platform admin previews the collection the org admin holds no grant on, and
    the admin of `r1` the restricted namespace; each export holds that requester's reach
    alone, receipts included."""
    scoped: list[tuple[str, View, Answer, str]] = [
        (PLATFORM, "platform_admin", _platform_admins_preview(), "notion://acme/page/welcome"),
        (R1_ADMIN, "namespace_admin", _r1_admins_preview(), "github://acme/contracts/issues/3"),
    ]
    for who, view, preview, uri in scoped:
        namespace = preview.body["namespaces"][0]["namespace"]
        desk = _desk(monkeypatch, tmp_path, who)
        journey.queue(preview)
        out = _loom(
            journey, capsys, "erasure", "speaker", "preview", "--namespace", namespace,
            "--email", EMAIL, "--upstream-id", LOGIN, "--save", "p.json",
        )  # fmt: skip
        assert f"{namespace}: 1 document" in out, out
        journey.queue(
            _whoami(who),
            _speaker_export(desk / "p.json", who, view, [namespace], items=[_item(namespace, uri)]),
        )
        _loom(
            journey, capsys, "erasure", "speaker", "export", "--preview-file", "p.json",
            "--out", "person.json",
        )  # fmt: skip
        exported = json.loads((desk / "person.json").read_text())
        assert exported["scope"] == {"namespaces": [namespace], "user_ids": []}
        assert exported["scope_sentence"].startswith(SCOPE_SENTENCES[view])
        assert _reach_of(desk / "person.json") == {namespace}
    assert _reach_of(tmp_path / "kim" / "person.json") == {"eng", "ops"}


def _receipt_lines(receipt: dict[str, Any], out: str) -> None:
    """The receipt as `loom erasure status` prints it: the namespaces reached, the view's
    fixed sentence, the accounts matched by kind and nothing left."""
    kinds = sorted(m["kind"] for m in receipt["matched_ids"])
    assert f"Namespaces reached: {', '.join(receipt['reached_namespaces'])}" in out, out
    assert receipt["scope_sentence"] in out.splitlines()
    assert f"Accounts matched: {len(kinds)} ({', '.join(kinds)})" in out, out
    assert "Left behind: nothing" in out and "Residue found" not in out, out
    assert "  3 more stores with nothing left" in out, out


def _erase_and_read_the_receipt(
    journey: Journey,
    capsys: pytest.CaptureFixture[str],
    who: str,
    preview: str,
    receipt: dict[str, Any],
) -> str:
    """`who` erases what the preview file answered, keeping it, and reads the receipt."""
    erasure_id = receipt["erasure_id"]
    journey.queue(_whoami(who), _started(erasure_id), served("erasure.status", receipt))
    out = _loom(
        journey, capsys, "erasure", "speaker", "erase", "--preview-file", preview,
        "--keep-preview", "--confirm", "erase",
    )  # fmt: skip
    assert f"Erasure {erasure_id} started." in out, out
    assert Path(preview).exists()
    sent = journey.bodies("erasure.request")[-1]
    assert (sent["scope_type"], sent["requester"]) == ("speaker", who)
    scope = json.loads(sent["scope_value"])
    assert scope["namespaces"] == receipt["reached_namespaces"]
    out = _loom(journey, capsys, "erasure", "status", erasure_id)
    _receipt_lines(receipt, out)
    return out


def _each_admin_erases_from_its_own_preview(
    journey: Journey,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> list[dict[str, Any]]:
    """Each admin confirms its own preview; the scoped admin's receipt counts the derived
    record it left outside `r1` and records it for a later preview."""
    added = {"added_rows_total": 4, "added_erased": {"document": 2, "memory": 1}}
    receipts = [
        _receipt(
            "er-org-1", ORG_ADMIN, "org_admin", ["eng", "ops"],
            ["github", "linear", "notion", "slack"], **added,
        ),
        _receipt("er-plat-2", PLATFORM, "platform_admin", ["onboarding"], ["notion"]),
        _receipt(
            "er-r1-3", R1_ADMIN, "namespace_admin", ["r1"], ["github"],
            derived_outside_scope=1, outside_left=1, outside_line=OUTSIDE_LINE,
        ),
    ]  # fmt: skip
    for receipt in receipts:
        _desk(monkeypatch, tmp_path, receipt["requester"])
        out = _erase_and_read_the_receipt(journey, capsys, receipt["requester"], "p.json", receipt)
        if receipt["requester"] == ORG_ADMIN:
            assert "Rows added from the identifier search: 4 · erased 2 documents · 1 memory" in out
        if receipt["requester"] == R1_ADMIN:
            assert "Derived records in namespaces this erasure could not reach: 1 (left)" in out
            assert "Copies recorded for a later preview: 1" in out and OUTSIDE_LINE in out
    return receipts


def _an_org_wide_preview_erases_what_was_left_outside(
    journey: Journey,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> dict[str, Any]:
    """After the scoped confirmation, the org admin previews every namespace: the derived
    record left outside `r1` is listed where it administers its namespace, another is
    counted, and the confirmation erases both."""
    _desk(monkeypatch, tmp_path, ORG_ADMIN)
    left = {"kind": "document", "namespace": "eng", "key": "notes://acme/digest", "basis": "quotes"}
    journey.queue(
        _preview(
            "pv-all-4",
            _block("eng", matched_ids=_matched("slack", "github", "linear", "notion")),
            _block("ops"),
            decisions_reach="org",
            outside_rows=[left],
            outside_rows_more=1,
            outside_line=OUTSIDE_LINE,
        )
    )
    out = _loom(
        journey, capsys, "erasure", "speaker", "preview", "--all-namespaces", "--email", EMAIL,
        "--upstream-id", LOGIN, "--save", "all.json",
    )  # fmt: skip
    assert journey.bodies("erasure.speaker_preview")[-1]["namespaces"] == ["*"]
    assert "Left outside the reach of earlier erasures (this erasure judges them):" in out, out
    assert "  derived document · eng/notes://acme/digest · quoted them" in out, out
    assert "1 more record left outside the reach of earlier erasures" in out, out
    receipt = _receipt(
        "er-all-4", ORG_ADMIN, "org_admin", ["eng", "ops"],
        ["github", "linear", "notion", "slack"], derived_erased={"document": 2}, outside_left=0,
    )  # fmt: skip
    out = _erase_and_read_the_receipt(journey, capsys, ORG_ADMIN, "all.json", receipt)
    assert "Derived records erased with every version: 2 documents" in out, out
    assert "Copies recorded for a later preview" not in out, out
    return receipt


def _evidence_pack(monkeypatch: pytest.MonkeyPatch, receipts: list[dict[str, Any]]) -> bytes:
    """The org admin's pack of the erasures section, as its reader writes `receipts`."""
    fake_audit_key(monkeypatch)
    capture(monkeypatch)
    rows = [
        sections.project("erasures", ErasureStatusOutput.model_validate(r).model_dump(mode="json"))
        for r in receipts
    ]
    return asyncio.run(pack_bytes(plan_of(["erasures"]), {"erasures": [rows]}))


def _the_user_erasure_and_the_evidence_pack_follow(
    journey: Journey,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    receipts: list[dict[str, Any]],
) -> None:
    """The person is a Loom user whose request covers all their data: the org admin
    exports and erases what is filed under their user id, then exports the evidence pack
    and verifies it offline, each erasure in it with nothing left."""
    desk = _desk(monkeypatch, tmp_path, ORG_ADMIN)
    memory = {"rows": [{"namespace": "eng", "memory_key": "owner"}], "count": 1}
    journey.queue(
        _whoami(ORG_ADMIN),
        served(
            "erasure.export",
            {
                "exported_at": AT, "as_of": AT, "org": ORG, "scope_type": "user_id",
                "scope_value": EMAIL, "requester": ORG_ADMIN, "counts": {"memory": 1},
                "memory": memory,
            },
        ),
    )  # fmt: skip
    out = _loom(journey, capsys, "erasure", "export", "--user-id", EMAIL, "--out", "user.json")
    assert "Exported to user.json in 1 page: memory 1" in out, out
    user = {
        "erasure_id": "er-user-5",
        "status": "completed",
        "steps": [{"step": "memory", "rows_affected": 1}],
        "requested_at": AT,
        "completed_at": "2026-06-03T10:09:00Z",
        "residue_count": 0,
        "residue": {},
    }
    journey.queue(served("erasure.request", user))
    out = _loom(
        journey, capsys, "call", "erasure.request", "scope_type=user_id", f"scope_value={EMAIL}",
        f"requester={ORG_ADMIN}",
    )  # fmt: skip
    assert (json.loads(out)["status"], json.loads(out)["residue_count"]) == ("completed", 0)
    assert journey.bodies("erasure.request")[-1]["scope_type"] == "user_id"

    user_receipt = {**user, "found": True, "scope_type": "user_id", "scope_value": EMAIL}
    every = [*receipts, user_receipt]
    plan = {
        "org": ORG,
        "since": "2026-06-01T00:00:00Z",
        "until": "2026-07-01T00:00:00Z",
        "role": "org_admin",
        "scope": "caller_reach",
        "scope_statement": MANIFEST_SENTENCES["org_admin"],
        "sections": [{"section": "erasures", "bytes": 4096}],
        "estimated_bytes": 4096,
        "max_bytes": 2 * 1024**3,
        "key_id": "ak-1",
        "stream": {"path": "/v1/compliance/pack", "body": {"org": ORG, "sections": ["erasures"]}},
    }
    zipped = {"content-type": "application/zip"}
    journey.queue(
        served("compliance.export", plan),
        Answer("compliance/pack", 200, _evidence_pack(monkeypatch, every), zipped),
    )
    _loom(
        journey, capsys, "compliance", "export", "--from", "2026-06-01", "--to", "2026-06-30",
        "--sections", "erasures",
    )  # fmt: skip
    [pack] = desk.glob("evidence-acme-*.zip")
    assert _loom(journey, capsys, "compliance", "verify", str(pack)).startswith("verified: ")
    with zipfile.ZipFile(pack) as z:
        written = [json.loads(line) for line in z.read("erasures.jsonl").decode().splitlines()]
    assert [r["erasure_id"] for r in written] == [r["erasure_id"] for r in every]
    assert all((r["residue_count"], r["residue"]) == (0, {}) for r in written)


def test_an_admin_reviews_entity_suggestions_and_erases_a_person(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    journey = journey_answers(monkeypatch, tmp_path, {})
    desk = _desk(monkeypatch, tmp_path, ORG_ADMIN)

    _suggestions_pair_records_by_their_evidence(journey, capsys)
    _a_same_decision_joins_the_pair_until_revoked(journey, capsys)
    _org_admin_previews_with_added_rows_and_exports(journey, capsys, desk)
    _scoped_admins_preview_and_export_their_reach(journey, capsys, monkeypatch, tmp_path)
    receipts = _each_admin_erases_from_its_own_preview(journey, capsys, monkeypatch, tmp_path)
    receipts.append(
        _an_org_wide_preview_erases_what_was_left_outside(journey, capsys, monkeypatch, tmp_path)
    )
    _the_user_erasure_and_the_evidence_pack_follow(journey, capsys, monkeypatch, tmp_path, receipts)

    # Outcome: the two records were one entity only while the `same` decision held them,
    # each account a preview matched was shown with the step that found it, and every
    # receipt reports no residue in what its requester confirmed.
    assert [b["decision"] for b in journey.bodies("entity.decide")] == ["same", "revoke"]
    assert all(r["residue_count"] == 0 and r["residue"] == {} for r in receipts)
    journey.done()
