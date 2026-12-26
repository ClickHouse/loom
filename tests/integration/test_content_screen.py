"""`content.screen` and the outbound screen's term ops against a live server: an org admin's
term flags a viewer's text for a group as a `term` span that never names the term, the
caller alone is never screened, a detector redacts by default and blocks once the admin
sets it to, and the list shows the term with its author. Another org's caller is answered
as for an org nobody registered and never reads or changes this org's terms; a
namespace's admin or viewer is refused the term ops. The role cases need a server that
enforces auth."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org

ORG = unique_org("screen")
OTHER_ORG = unique_org("screen-other")
GROUP = "group:acme-readers"
Mint = Callable[..., str]


@pytest.fixture
def tokens(mint_test_token: Mint) -> dict[str, str]:
    def mint(org: str, namespaces: list[str], role: str, subject: str) -> str:
        return mint_test_token(org=org, namespaces=namespaces, roles=[role], subject=subject)

    return {
        "org_admin": mint(ORG, ["*"], "org_admin", "screen-admin@example.com"),
        "other_org": mint(OTHER_ORG, ["*"], "org_admin", "other-admin@example.com"),
        "other_viewer": mint(OTHER_ORG, ["team"], "viewer", "other-viewer@example.com"),
        "ns_admin": mint(ORG, ["team"], "admin", "ns-admin@example.com"),
        "viewer": mint(ORG, ["team"], "viewer", "viewer@example.com"),
    }


def _post(base_url: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{base_url}/v1/{op}",
        json=body,
        headers={"Authorization": f"Bearer {token}"},
        timeout=60.0,
    )


def _term() -> str:
    return f"Project {uuid.uuid4().hex[:8]}"


def _add(base_url: str, token: str, term: str, action: str = "block") -> httpx.Response:
    return _post(
        base_url,
        token,
        "content.screen_terms.set",
        {"org": ORG, "add": [{"term": term, "action": action}]},
    )


def _listed(base_url: str, token: str, contains: str) -> list[dict[str, Any]]:
    r = _post(base_url, token, "content.screen_terms.list", {"org": ORG, "contains": contains})
    assert r.status_code == 200, r.text
    return list(r.json()["terms"])


def _screen(base_url: str, token: str, text: str, destination: str, org: str = ORG) -> Any:
    r = _post(
        base_url,
        token,
        "content.screen",
        {"org": org, "namespace": "team", "text": text, "destination": destination},
    )
    assert r.status_code == 200, r.text
    return r.json()


def _same_refusal(real: httpx.Response, missing: httpx.Response) -> None:
    assert real.status_code == missing.status_code == 403, (real.text, missing.text)
    assert real.json()["detail"]["code"] == missing.json()["detail"]["code"]


def test_a_term_blocks_a_text_for_a_group_and_names_no_term(
    control_plane_url: str, tokens: dict[str, str]
) -> None:
    term = _term()
    assert _add(control_plane_url, tokens["org_admin"], term).status_code == 200
    text = f"The plan for {term} is ready."
    out = _screen(control_plane_url, tokens["viewer"], text, GROUP)
    assert out["verdict"] == "block" and out["screened"] is True
    assert out["redacted"] == ""
    assert [s["kind"] for s in out["spans"]] == ["term"]
    assert text[out["spans"][0]["start"] : out["spans"][0]["end"]] == term
    assert term not in str(out)
    # The caller alone: nothing is screened.
    alone = _screen(control_plane_url, tokens["viewer"], text, "")
    assert alone["verdict"] == "pass" and alone["screened"] is False and alone["redacted"] == text
    listed = _listed(control_plane_url, tokens["org_admin"], term)
    assert [(t["term"], t["action"]) for t in listed] == [(term, "block")]
    assert listed[0]["author"]


def _detector(base_url: str, token: str, action: str) -> None:
    r = _post(
        base_url, token, "content.screen_terms.set", {"org": ORG, "detectors": {"email": action}}
    )
    assert r.status_code == 200, r.text


def test_a_detector_redacts_until_set_to_block(
    control_plane_url: str, tokens: dict[str, str]
) -> None:
    text = "Write to ada@example.com today."
    out = _screen(control_plane_url, tokens["viewer"], text, "everyone")
    assert out["verdict"] == "redact" and "ada@example.com" not in out["redacted"]
    assert [s["kind"] for s in out["spans"]] == ["email"]
    _detector(control_plane_url, tokens["org_admin"], "block")
    try:
        out = _screen(control_plane_url, tokens["viewer"], text, "everyone")
        assert out["verdict"] == "block" and out["redacted"] == ""
        assert [s["kind"] for s in out["spans"]] == ["email"]
    finally:
        _detector(control_plane_url, tokens["org_admin"], "redact")
    out = _screen(control_plane_url, tokens["viewer"], text, "everyone")
    assert out["verdict"] == "redact"


def test_content_screen_terms_set_out_of_reach_answers_as_missing(
    control_plane_url: str, tokens: dict[str, str]
) -> None:
    """Another org's admin setting this org's terms gets the answer an org nobody
    registered gets, and nothing is written."""
    term = _term()
    body = {"add": [{"term": term, "action": "block"}]}
    real = _post(
        control_plane_url, tokens["other_org"], "content.screen_terms.set", {"org": ORG, **body}
    )
    missing = _post(
        control_plane_url,
        tokens["other_org"],
        "content.screen_terms.set",
        {"org": unique_org("screen-none"), **body},
    )
    _same_refusal(real, missing)
    assert _listed(control_plane_url, tokens["org_admin"], term) == []


def test_content_screen_terms_list_out_of_reach_answers_as_missing(
    control_plane_url: str, tokens: dict[str, str]
) -> None:
    """Another org's admin listing this org's terms gets the answer an org nobody
    registered gets, with no term in it."""
    term = _term()
    assert _add(control_plane_url, tokens["org_admin"], term).status_code == 200
    real = _post(control_plane_url, tokens["other_org"], "content.screen_terms.list", {"org": ORG})
    missing = _post(
        control_plane_url,
        tokens["other_org"],
        "content.screen_terms.list",
        {"org": unique_org("screen-none")},
    )
    _same_refusal(real, missing)
    assert term not in real.text


def test_content_screen_out_of_reach_answers_as_missing(
    control_plane_url: str, tokens: dict[str, str]
) -> None:
    """Another org's viewer naming this org is answered as for an org nobody registered,
    and under its own org this org's terms find nothing."""
    term = _term()
    assert _add(control_plane_url, tokens["org_admin"], term).status_code == 200
    text = f"The plan for {term} is ready."
    body = {"namespace": "team", "text": text, "destination": GROUP}
    real = _post(control_plane_url, tokens["other_viewer"], "content.screen", {"org": ORG, **body})
    missing = _post(
        control_plane_url,
        tokens["other_viewer"],
        "content.screen",
        {"org": unique_org("screen-none"), **body},
    )
    _same_refusal(real, missing)
    theirs = _screen(control_plane_url, tokens["other_viewer"], text, GROUP, org=OTHER_ORG)
    assert theirs["verdict"] == "pass" and theirs["spans"] == []


@pytest.mark.parametrize("who", ["ns_admin", "viewer"])
def test_a_caller_without_the_orgs_admin_is_refused_the_terms(
    control_plane_url: str, tokens: dict[str, str], who: str
) -> None:
    for op, body in (
        ("content.screen_terms.list", {"org": ORG}),
        ("content.screen_terms.set", {"org": ORG, "add": [{"term": _term()}]}),
    ):
        refused = _post(control_plane_url, tokens[who], op, body)
        assert refused.status_code == 403, (op, refused.text)
        assert refused.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
