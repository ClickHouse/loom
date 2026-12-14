"""Served marks and check views as a reader is told them, for the note and hit tests."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Any

from server.knowledge.domain.mark_notes import CheckView, ServedMark, ServedPart, ServedPlace
from server.knowledge.domain.text_owner import TextOwner

AT = datetime(2026, 12, 1, 9, 0)
ANCHORED = "3f9c0a1b2c4d" + "5e6f7a8b9c0d1e2f3a4b5c6d"
LATEST = "a1b2c3d4e5f6" + "a7b8c9d0e1f2a3b4c5d6e7f8"
CHECKED = "0123456789ab" + "cdef0123456789abcdef0123"
REPO = TextOwner(kind="repository", repo="r1", repo_name="widgets", repo_path="docs/specs/auth.md")


def part(**over: Any) -> ServedPart:
    """A changed body of `validateToken`, now `verifyToken` in another file."""
    base = ServedPart(
        key="p1",
        kind="symbol",
        channel="inline",
        declared="#validateToken",
        declared_in="",
        repo_id="r1",
        code_namespace="widgets",
        change_readable=True,
        state="changed",
        change_kind="body",
        open=True,
        anchored_commit=ANCHORED,
        first_commit=LATEST,
        latest_commit=LATEST,
        latest_author="ada",
        place=ServedPlace("src/auth/verify.ts", "verifyToken", 12, 40),
        was=ServedPlace("src/auth/validate.ts", "validateToken", 3, 30),
        opened_at=AT,
        returned_at=None,
        closed=None,
    )
    return replace(base, **over)


def unreadable(p: ServedPart) -> ServedPart:
    """`p` as `marks_read.served` tells a caller who cannot read its repository."""
    return replace(
        p,
        code_namespace="",
        change_readable=False,
        anchored_commit="",
        first_commit="",
        latest_commit="",
        latest_author="",
        place=None,
        was=None,
    )


def mark(*parts: ServedPart, **over: Any) -> ServedMark:
    """An open code mark of the section `Auth` holding `parts` (one changed part when
    none is given)."""
    held = parts or (part(),)
    readable = all(p.change_readable for p in held)
    base = ServedMark(
        mark_id="m1",
        cause="code",
        section_key="s1",
        section="Auth",
        section_path=("Auth",),
        repo_ids=("r1",),
        code_namespaces=("widgets",),
        repo_labels=("widgets",),
        worst_state=held[0].state,
        demotes=True,
        sorts_last=False,
        change_readable=readable,
        first_commit=LATEST if readable else "",
        latest_commit=LATEST if readable else "",
        latest_commit_author="ada" if readable else "",
        section_sha256="h1",
        opened_at=AT,
        changed_at=AT,
        parts=held,
        body_label=False,
    )
    return replace(base, **over)


def check(**over: Any) -> CheckView:
    """`widgets` checked up to CHECKED, level with the index, for a reader."""
    base = CheckView(
        repo_label="widgets",
        state="checked",
        reason="",
        checked_commit=CHECKED,
        lag_s=0,
        error="",
        documents_off=False,
        anchored=True,
        repo_id="r1",
        readable=True,
    )
    return replace(base, **over)
