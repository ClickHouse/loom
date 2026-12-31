"""Preview a team's nightly review. Select exact changes by hand or with scoped rules."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from loom.cli_memory_import import RESERVED_TRACES
from loom.cli_skill import DECLARED_SOURCE_CLASSES
from loom.curator_rules import Rules, rule_prefix
from loom.errors import LoomError

Row = dict[str, Any]
CAP = 5
PAGE_SIZE = 200
MAX_OFFSET = 10_000
GRACE = timedelta(days=14)
SHARED = {"agent": "*", "user_id": "-", "session_id": "-"}
EXPIRY = "Team review"
# The server excludes these rows even when their value and ID have not changed.
JUDGED_ALONE = frozenset({"requirement", "hypothesis", "experiment", "definition", "proven_query"})
RESERVED_TAGS = {
    "kind-status:": "has a tracked status",
    "kind-status-by:": "has a tracked status",
    "kind-status-on:": "has a tracked status",
    "set-aside:": "was set aside",
    "set-aside-on:": "was set aside",
    "set-aside-note:": "was set aside",
    "decision:owner:": "has a decision owner",
    "decision:maker:": "names a decision maker",
    "private-to:": "is a private note",
    "clean-up:": "was already reviewed for cleanup",
    "window-expires:": "is deleted before its source's rolling window ends",
}


def _tag_exclusion(tags: list[str]) -> str:
    for tag in tags:
        for prefix, reason in RESERVED_TAGS.items():
            if tag.startswith(prefix):
                return reason
    return ""


def _time(text: str) -> datetime:
    stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)


def _identity(row: Row) -> Row:
    return {**SHARED, "agent": row["agent"], "memory_key": row["memory_key"]}


def _shared(row: Row) -> bool:
    return row.get("user_id") == row.get("session_id") == "-" and row.get("agent") not in (
        None,
        "*",
        "",
    )


def _item(row: Row, action: str, reason: str, **fields: Any) -> Row:
    return {
        **{k: row[k] for k in ("agent", "memory_key", "memory_id", "content_sha256")},
        "version": str(row["version"]),
        "action": action,
        "reason": reason,
        "selected": False,
        **fields,
    }


def gotcha(content: str, line: str) -> str:
    """Insert just before the next heading. Leave every other byte alone."""
    if not line.strip() or len(line.splitlines()) != 1 or line != line.strip():
        raise ValueError("Supply one line for Gotchas")
    lines = content.splitlines(keepends=True)
    headings = [i for i, s in enumerate(lines) if s.strip() == "## Gotchas"]
    if len(headings) != 1:
        raise ValueError("The guide needs one ## Gotchas heading")
    start = headings[0] + 1
    end = next(
        (i for i in range(start, len(lines)) if lines[i].lstrip().startswith("#")), len(lines)
    )
    items = [s.strip() for s in lines[start:end] if s.strip()]
    if "- " + line in items:
        return content
    if len(items) >= 10 or len(lines) >= 39:
        raise ValueError("Gotchas or the guide is full")
    newline = "\r\n" if "\r\n" in content else "\n"
    prefix = "".join(lines[:end])
    if not prefix.endswith("\n"):
        prefix += newline
    return prefix + "- " + line + newline + "".join(lines[end:])


def gaps(result: Row, show: bool, minimum: int = 2) -> Row:
    counts: Counter[str] = Counter()
    withheld = 0
    for row in result["rows"]:
        scores = row["returned_scores"]
        if row["abstain"] or not row["result_count"] or (scores and max(scores) < 0.5):
            text = " ".join(row["query"].split()).casefold()
            if text:
                counts[text] += 1
            else:
                withheld += 1
    return {
        "reason": result.get("empty_reason", ""),
        "at_limit": len(result["rows"]) == 1000,
        "withheld": withheld,
        "repeated": [
            {"count": n, **({"question": text} if show else {})}
            for text, n in counts.most_common()
            if n >= minimum
        ],
    }


async def _pages(agent: Any, /, op: str, field: str, **filters: Any) -> list[Row]:
    rows: list[Row] = []
    incomplete = (
        f"Incomplete {op} scan. Use --prefix with a narrower key prefix "
        "for proposals and expiry, narrow key_prefix in the rules file, "
        "or use --merges-only AGENT for duplicate groups."
    )
    cursor = ""
    offset = 0
    while True:
        pos = {"offset": offset} if op == "memory.list" else {"cursor": cursor}
        page = await agent.call(op, {**filters, "limit": PAGE_SIZE, **pos})
        if page.get("total", 0) > MAX_OFFSET + PAGE_SIZE:
            raise ValueError(incomplete)
        if prefix := filters.get("prefix"):
            if any(not row["memory_key"].startswith(prefix) for row in page[field]):
                raise ValueError(f"{op} returned a key outside the review prefix")
        rows.extend(page[field])
        if (
            op == "memory.list"
            and page.get("truncated")
            and page.get("rows_read")
            and offset + page["rows_read"] <= MAX_OFFSET
        ):
            offset += page["rows_read"]
            continue
        after = page.get("next_cursor")
        if not after and not page.get("truncated") and len(rows) >= page.get("total", 0):
            return rows
        if not after or after == cursor or len(rows) >= MAX_OFFSET:
            raise ValueError(incomplete)
        cursor = after


async def _usage(agent: Any, key: str, now: datetime, days: int = 7) -> tuple[int, int] | None:
    """Count identified sessions and runs served this key, never lifetime recalls."""
    sessions: set[str] = set()
    runs: set[str] = set()
    total = None
    offset = 0
    while offset <= 100000:
        result = await agent.call(
            "run.list",
            {
                **SHARED,
                "served_key": key,
                "offset": offset,
                "limit": 200,
                "fields": ["run_id", "session_id", "started_at"],
            },
        )
        if not (result.get("coverage") or {}).get("complete"):
            return None
        for run in result["runs"]:
            age = now - _time(run["started_at"])
            if age > timedelta(days=30):
                return len(sessions), len(runs)
            runs.add(run["run_id"])
            if timedelta(0) <= age <= timedelta(days=days) and run["session_id"] not in ("", "-"):
                sessions.add(run["session_id"])
        offset += len(result["runs"])
        # A full page after the first omits the total.
        if result.get("total") is not None:
            total = result["total"]
        if total is not None and offset >= total:
            return len(sessions), len(runs)
        if not result["runs"]:
            break
    return None


async def _history(agent: Any, row: Row) -> list[Row]:
    data = await agent.call("memory.history", {**_identity(row), "limit": 500})
    history = data["rows"]
    if (
        not history
        or data.get("next_cursor")
        or history[0]["version"] != row["version"]
        or any(v["memory_id"] != row["memory_id"] or v.get("withheld") for v in history)
        # The first version is allocated before the row stamps its creation time.
        # A later oldest version can mean a missing prefix of the history.
        or _time(history[-1]["written_at"]).replace(microsecond=0)
        > _time(row["created_at"]).replace(microsecond=0)
    ):
        return []
    return list(history)


async def _check(agent: Any, row: Row) -> Row:
    head = await agent.call("memory.get", _identity(row))
    if (
        not head["found"]
        or not _shared(head)
        or head["status"] != "active"
        or any(
            str(head[k]) != str(row[k]) for k in ("memory_id", "agent", "version", "content_sha256")
        )
        or head.get("lock_mode")
        or head["expires_at"]
        or head.get("sensitivity")
        or head.get("duplicate_of")
    ):
        raise ValueError("The memory changed or is protected")
    return dict(head)


async def _expire(agent: Any, item: Row, preview: bool) -> Row | None:
    data = await agent.call(
        "memory.apply",
        {
            **SHARED,
            "agent": item["agent"],
            "action": "expire",
            "target": {"rows": [{"memory_key": item["memory_key"], "version": item["version"]}]},
            "reason": EXPIRY + " - " + item["reason"],
            "dry_run": preview,
            "expire": {"ttl_seconds": item.get("expiry_days", 14) * 86400, "on_expire": "demote"},
        },
    )
    if len(data["rows"]) != 1:
        return None
    row = data["rows"][0]
    if (
        row["status"] == ("would_apply" if preview else "applied")
        and row["memory_id"] == item["memory_id"]
        and not any(row[k] for k in ("verified", "pinned", "has_files"))
    ):
        return dict(row)
    return None


async def _proposals(
    agent: Any, now: datetime, notes: list[str], prefix: str | None = None
) -> list[Row]:
    items = []
    withheld = 0
    missing_versions = 0
    for p in await _pages(agent, "memory.proposals", "proposals", prefix=prefix or ""):
        if p["sensitivity"] == "high" or not p["content_sha256"]:
            withheld += 1
            continue
        if not p.get("version_text"):
            missing_versions += 1
            continue
        row = await agent.call("memory.get_by_id", {"memory_id": p["memory_id"]})
        if (
            not row.get("found")
            or row.get("namespace") != agent.namespace
            or not _shared(row)
            or not row.get("content_sha256")
            or row.get("memory_id") != p["memory_id"]
            or row.get("memory_key") != p["memory_key"]
            # Listing hashes cover storage. A full read can omit null fields or
            # render a whole float as an integer. Match the revision instead.
            or str(row["version"]) != p.get("version_text")
        ):
            withheld += 1
            continue
        action = "trial"
        reason = "Await usage or review"
        if p["sensitivity"] or p["memory_type"] == "preference":
            action, reason = "reject", "Sensitive or personal content"
        elif p["same_text_total"] or p["ready"] == "reject":
            action, reason = (
                "reject",
                "Repeated text" if p["same_text_total"] else "Failed graded runs",
            )
        elif (
            p["ready"] == "accept"
            and p["advice"] == "accept"
            and not p["harm_count"]
            and not p["conflict_with"]
            and p["memory_type"] in ("semantic", "fact")
        ):
            action, reason = (
                "accept",
                "Passed graded runs. Check scope and sensitivity against the guide",
            )
        elif now - _time(p["created_at"]) >= GRACE:
            reason = "Waiting at least two weeks. Review the evidence"
        items.append(
            _item(
                row,
                action,
                reason,
                passes=p["graded_passes"],
                fails=p["graded_fails"],
                **({"preference": True} if p["memory_type"] == "preference" else {}),
            )
        )
    if missing_versions:
        notes.append(
            f"Skipped {missing_versions} proposals without versions. "
            "Check the server version before reviewing them."
        )
    if withheld:
        notes.append(f"Hidden proposals requiring manual review in Proposals: {withheld}")
    return items


async def _skip_expiry(agent: Any, row: Row, history: list[Row] | None = None) -> bool:
    """Skip a completed expiry or a row that changed during its recheck."""
    if history is None:
        history = (await agent.call("memory.history", {**_identity(row), "limit": 2}))["rows"]
    if len(history) < 2:
        return False
    newest, prior = history[:2]
    expiry = prior.get("expires_at")
    if not expiry or prior.get("withheld") or newest.get("withheld"):
        return False
    if (
        newest["memory_id"] != row["memory_id"]
        or newest["memory_id"] != prior["memory_id"]
        # History omits copies that only add entities. The live head below must
        # still match the listed version and carry the completed expiry.
        or (
            newest["version"] != row["version"]
            and newest.get("content_sha256") != row["content_sha256"]
        )
        or not newest.get("content_sha256")
        or newest["content_sha256"] != prior.get("content_sha256")
        or not newest.get("written_at")
        or _time(newest["written_at"]) < _time(expiry)
    ):
        return False
    try:
        head = await _check(agent, row)
    except ValueError:
        # A stale version in this key must not stop review of unrelated keys.
        return True
    return str(head.get("expire_reason") or "").startswith(f"demoted on expiry: {EXPIRY} - ")


async def _sweep(agent: Any, row: Row, rules: Rules | None = None) -> Row | None:
    if (
        row["verified_by"]
        or row["pinned"]
        or row["verification"] != "none"
        or row.get("files")
        or row.get("has_files")
    ):
        return None
    reason = row["memory_type"]
    history = None
    if reason not in ("episodic", "preference"):
        history = await _history(agent, row)
        if not history or any(
            v["status"] != "active" or v["verified_by"] or v["pinned"] for v in history
        ):
            return None
        reason = "bypassed proposal"
    if await _skip_expiry(agent, row, history):
        return None
    item = _item(row, "expire", reason)
    if rules:
        item["expiry_days"] = rules.expiry_days
    return item if await _expire(agent, item, True) else None


async def _pin_candidates(
    agent: Any, row: Row, now: datetime, rules: Rules | None = None
) -> Row | None:
    if not row["pinned"] and (
        not row["verified_by"] or row.get("verification") not in ("human", "process")
    ):
        return None
    history = await _history(agent, row)
    if not history:
        return None
    if not row["pinned"] and not any(v["status"] == "proposed" for v in history):
        return None
    usage = await _usage(agent, row["memory_key"], now, rules.pin_days if rules else 7)
    if usage is None:
        return None
    sessions, monthly = usage
    if row["pinned"]:
        since = history[0]["written_at"]
        for old in history:
            if not old["pinned"]:
                break
            since = old["written_at"]
        if monthly and now - _time(since) >= timedelta(days=rules.convert_days if rules else 30):
            return _item(
                row, "convert", "Reached the pin age and still served", runs=monthly, destination={}
            )
        return _item(row, "keep", "Current pin", runs=monthly)
    if sessions >= (rules.pin_sessions if rules else 3):
        return _item(
            row,
            "pin",
            f"Served to {sessions} sessions in {rules.pin_days} days"
            if rules
            else "Served to three or more sessions this week",
            sessions=sessions,
            runs=monthly,
        )
    return None


def _rotation(pins: list[Row], count: int, cap: int = CAP) -> list[Row]:
    current = sorted(
        (r for r in pins if r["action"] != "pin"), key=lambda r: (r["runs"], r["memory_id"])
    )
    if count != len(current) or count > cap:
        return []
    choices = sorted(
        (r for r in pins if r["action"] == "pin"), key=lambda r: (-r["sessions"], r["memory_id"])
    )
    result = [r for r in current if r["action"] == "convert"]
    for index, item in enumerate(choices[:cap]):
        if index >= cap - count:
            old = current[index - (cap - count)]
            if old["action"] == "convert" or old["runs"] >= item["runs"]:
                break
            item["replace"] = old
        result.append(item)
    return result


async def _memories(
    agent: Any, now: datetime, report: Row, rules: Rules | None = None
) -> list[Row]:
    prefix = report.get("prefix")
    rows = await _pages(
        agent,
        "memory.list",
        "entries",
        **SHARED,
        prefix=rules.key_prefix if rules else prefix or "",
    )
    cap = rules.pin_cap if rules else CAP
    count = sum(1 for r in rows if r["pinned"])
    keys = Counter(r["memory_key"] for r in rows)
    pins = []
    items = []
    by_id = []
    for row in rows:
        if not _shared(row) or row["status"] != "active" or row["expires_at"] or row["sensitivity"]:
            continue
        # Expiry requires a key. A key starting with chunk: opens a passage at recheck.
        key = row["memory_key"]
        if not key or key.startswith("chunk:"):
            by_id.append(row["memory_id"])
            continue
        if keys[key] != 1:
            continue
        item = (
            await _sweep(agent, row, rules)
            if row["memory_type"] in ("episodic", "preference", "semantic", "fact")
            else None
        )
        if item:
            items.append(item)
        if (
            not prefix
            and row["memory_type"] in ("semantic", "fact")
            and (row["pinned"] or row["verified_by"])
        ):
            pin = await _pin_candidates(agent, row, now, rules)
            if pin:
                if rules and pin["action"] == "pin" and rules.select(pin):
                    items.append(pin)
                else:
                    pins.append(pin)
    if by_id:
        report["notes"].append(
            "Skipped memories with no key or a passage key. Check each ID with memory.get_by_id "
            + json.dumps(by_id)
        )
    if prefix:
        return items
    primer = report["primer"]
    total = primer.get("pinned", 0)
    outside = total - count if rules else 0
    if (
        primer["unavailable"]
        or outside < 0
        or count + outside != total
        or count != sum(r["action"] != "pin" for r in pins)
    ):
        report["notes"].append("Pin evidence incomplete. Review pins manually.")
    elif total > cap:
        report["notes"].append(f"More than {cap} pins. Choose which to keep before rotating.")
    else:
        # Pins elsewhere consume capacity but can never be replaced by this rule.
        items.extend(_rotation(pins, count, cap - outside))
    return items


async def _fresh(agent: Any, item: Row) -> Row:
    head = await agent.call("memory.get_by_id", {"memory_id": item["memory_id"]})
    if (
        not head.get("found")
        or head["namespace"] != agent.namespace
        or not _shared(head)
        or any(
            str(head[k]) != str(item[k])
            for k in ("version", "agent", "content_sha256", "memory_key")
        )
    ):
        raise ValueError("The reviewed version changed")
    return dict(head)


async def _decision(agent: Any, item: Row) -> str:
    if item["action"] == "reopen":
        await _check_recovery(agent, item)
    else:
        await _fresh(agent, item)
    key = item["memory_key"]
    result = await agent.call(
        "memory.proposal_decide",
        {
            "memory_keys": [key],
            "decision": item["action"],
            "approved_rows": {
                key: {k: item[k] for k in ("memory_id", "version", "content_sha256")}
            },
            "reason": EXPIRY + " - " + item["reason"],
        },
    )
    decision = result["results"][0]
    if result["decided"] != 1:
        if decision.get("code") == "changed":
            raise ValueError("The proposal changed. Review it again.")
        if decision.get("code") == "hash_required":
            raise ValueError("Check that this server supports approved_rows before retrying.")
        raise ValueError("Decision refused. Check the proposal's review requirements.")
    return str(decision["version_text"])


async def _set_pin(
    agent: Any, item: Row, head: Row, *, preview: bool, files: list[str] | None = None
) -> None:
    fields = {
        k: head[k]
        for k in (
            "value",
            "memory_type",
            "confidence",
            "tags",
            "entities",
            "source_trace",
            "source_resource_id",
            "stage",
            "char_limit",
            "valid_at",
            "valid_to",
        )
        if head.get(k) is not None
    }
    # The op refuses a trace the server stamps on its own writes: the pin leaves it out.
    if fields.get("source_trace", "").startswith(RESERVED_TRACES):
        del fields["source_trace"]
    # A server that decides a pin's class from its body stamps asserted on a body that
    # names no class and whose trace implies none.
    if head.get("source_class") in DECLARED_SOURCE_CLASSES:
        fields["source_class"] = head["source_class"]
    # An omitted list lets paths in the text replace explicit file bindings.
    fields["files"] = list(dict.fromkeys([*head.get("files", []), *(files or [])]))
    result = await agent.call(
        "memory.pin",
        {
            **_identity(item),
            **fields,
            "if_match_sha256": item["content_sha256"],
            "dry_run": preview,
        },
    )
    if not preview and (result["memory_id"] != item["memory_id"] or not result["pinned"]):
        raise ValueError("Pin refused")


async def _unpin(agent: Any, item: Row) -> None:
    head = await _check(agent, item)
    if not head["pinned"]:
        raise ValueError("The pin changed")
    result = await agent.call("memory.unpin", _identity(item))
    if not result["unpinned"] or result["memory_id"] != item["memory_id"]:
        raise ValueError("Unpin refused")


async def _pin(agent: Any, item: Row, cap: int = CAP) -> None:
    head = await _check(agent, item)
    await _set_pin(agent, item, head, preview=True)
    old = item.get("replace")
    status = await agent.call("curator.status", {"sections": ["primer"]})
    primer = status["primer"]
    if primer["unavailable"] or primer["pinned"] >= cap + (1 if old else 0):
        raise ValueError("The pin budget changed")
    if old and primer["pinned"] == cap:
        previous = await _check(agent, old)
        await _unpin(agent, old)
    else:
        old = None
        item.pop("replace", None)
    try:
        await _set_pin(agent, item, head, preview=False)
    except (LoomError, ValueError, httpx.HTTPError):
        if old and not (await agent.call("memory.get", _identity(item))).get("pinned"):
            await _set_pin(agent, old, previous, preview=False)
        raise


async def _convert(agent: Any, item: Row, revision: int) -> int:
    head = await _check(agent, item)
    dest = item["destination"]
    if "gotcha" in dest:
        guide = await agent.call("namespace.guide_get")
        if guide["revision"] != revision:
            raise ValueError("The guide changed")
        content = gotcha(guide["content"], dest["gotcha"])
        if content != guide["content"]:
            await agent.call(
                "namespace.guide_set",
                {
                    "expected_revision": revision,
                    "content": content,
                    "summary": guide["summary"],
                    "note": "Add a Gotcha from " + item["memory_key"],
                },
            )
            saved = await agent.call("namespace.guide_get")
            if saved["content"] != content:
                raise ValueError("Guide write could not be confirmed")
            revision = saved["revision"]
            item["guide_line_added"] = True
    elif "repo" in dest:
        result = await agent.call(
            "memory.apply",
            {
                **SHARED,
                "agent": item["agent"],
                "action": "label",
                "dry_run": False,
                "target": {
                    "rows": [{"memory_key": item["memory_key"], "version": item["version"]}]
                },
                "label": {"tags": [dest["repo"]]},
                "reason": "Scope a pin to its repository",
            },
        )
        if not result["applied"] and not result["noop"]:
            raise ValueError("Repository tag refused")
    else:
        for preview in (True, False):
            await _set_pin(agent, item, head, preview=preview, files=dest["files"])
    saved = await agent.call("memory.get", _identity(item))
    if (
        not saved["found"]
        or saved["memory_id"] != item["memory_id"]
        or saved["content_sha256"] != item["content_sha256"]
    ):
        raise ValueError("The pin changed during conversion")
    if "repo" in dest and dest["repo"] not in saved["tags"]:
        raise ValueError("Repository tag missing")
    if "files" in dest and not set(dest["files"]) <= set(saved.get("files", [])):
        raise ValueError("File binding unconfirmed. Keep this pin.")
    await _unpin(agent, {**item, "version": str(saved["version"])})
    return revision


async def _opinions(agent: Any, items: list[Row], notes: list[str]) -> None:
    # The unfiltered status holds only the newest opinions. Ask for each page by id.
    for start in range(0, len(items), 100):
        batch = items[start : start + 100]
        status = await agent.call(
            "curator.status",
            {"sections": ["opinions"], "memory_ids": [row["memory_id"] for row in batch]},
        )
        section = status.get("opinions") or {}
        opinions = {o["memory_id"]: o["verdict"]["code"] for o in section.get("items", [])}
        withheld = {o["memory_id"] for o in section.get("withheld", [])}
        if section.get("unavailable"):
            notes.append("Guide opinions could not be checked for this batch.")
        for item in batch:
            mid = item["memory_id"]
            if mid in opinions:
                item["opinion"] = opinions[mid]
            if item["action"] == "accept" and (
                section.get("unavailable") or mid in withheld or opinions.get(mid, "fits") != "fits"
            ):
                item.update(action="trial", reason="Review the guide opinion before deciding")


async def _preview(
    agent: Any,
    now: datetime,
    weekly: str | None,
    questions: bool,
    prefix: str | None = None,
    merges_only: str | None = None,
    rules: Rules | None = None,
) -> Row:
    status = await agent.call("curator.status", {"sections": ["primer"]})
    guide = await agent.call("namespace.guide_get")
    report: Row = {
        "org": agent.org,
        "namespace": agent.namespace,
        "created_at": now.isoformat(),
        "guide_revision": guide["revision"],
        "primer": status["primer"],
        "notes": [],
        "stewardship": (await agent.call("stewardship.list"))["counts"],
        "gaps": gaps(
            await agent.call(
                "memory.search_trace_log",
                {"since_hours": 168, "limit": 1000, "agent": "", "run_id": ""},
            ),
            questions,
            rules.gap_count if rules else 2,
        ),
    }
    if prefix:
        report["prefix"] = prefix
        report["notes"].append(
            f"Reviewing proposals and expiry candidates under {json.dumps(prefix)}. "
            "Pins and merges stay unchanged. Primer, review dates and gaps cover the team."
        )
    items: list[Row] = []
    if merges_only:
        report["merges_only"] = merges_only
        report["notes"].append(
            f"Reviewing only merge groups for {json.dumps(merges_only)}. "
            "Primer, review dates and gaps cover the namespace."
        )
    else:
        items = await _proposals(agent, now, report["notes"], rules.key_prefix if rules else prefix)
        await _opinions(agent, items, report["notes"])
        report["trials_at_preview"] = sum(i["action"] == "trial" for i in items)
        items.extend(await _memories(agent, now, report, rules))
    if weekly is not None:
        if weekly.strip() in ("", "*", "-"):
            raise ValueError("Give --weekly a single agent name")
        clusters = await agent.call(
            "memory.consolidate", {**SHARED, "agent": weekly, "dry_run": True}
        )
        report["weekly"] = {
            k: clusters[k]
            for k in ("examined", "clusters_found", "clusters_failed", "skipped_protected")
        }
        for cluster in clusters["consolidated"]:
            items.append(
                {
                    "action": "merge",
                    "agent": weekly,
                    "memory_key": cluster["canonical_key"],
                    "selected": False,
                    "reason": "Check every member before retiring the originals",
                    "cluster": cluster,
                }
            )
    report["items"] = items
    return report


def _answer(prompt: str) -> str:
    print(prompt, end=" ", file=sys.stderr, flush=True)
    answer = sys.stdin.readline()
    if not answer:
        raise ValueError("Review cancelled before applying any changes")
    return answer.strip()


async def choose(agent: Any, report: Row) -> None:
    """Show the exact text on the terminal, leaving stdout available for the receipt."""
    print(summary(report), file=sys.stderr)
    guide = await agent.call("namespace.guide_get")
    print("Team guide", json.dumps(guide["content"]), file=sys.stderr)
    for item in report["items"]:
        print(item["action"], json.dumps(item["memory_key"]), item["reason"], file=sys.stderr)
        if item["action"] == "trial":
            continue
        if item["action"] == "merge":
            print(json.dumps(item["cluster"], indent=2), file=sys.stderr)
        else:
            head = await _fresh(agent, item)
            print(json.dumps(head["value"]), file=sys.stderr)
        if "replace" in item:
            print("Unpin", json.dumps(item["replace"]["memory_key"]), file=sys.stderr)
        if item["action"] == "convert":
            kind = _answer("Move to files, repo or gotcha? Enter skips.")
            if kind not in ("files", "repo", "gotcha"):
                continue
            value = _answer(
                {
                    "gotcha": "One line for the guide",
                    "repo": "Checkout tag (repo: followed by ten lowercase hex digits)",
                    "files": "File paths separated by commas",
                }[kind]
            )
            item["destination"] = {
                kind: [v.strip() for v in value.split(",")] if kind == "files" else value
            }
        item["selected"] = _answer("Include this change? [y/N]").casefold() in ("y", "yes")


def _validate(plan: Row, report: Row, recover: bool) -> None:
    if any(plan.get(k) != report[k] for k in ("org", "namespace")):
        raise ValueError("This plan belongs to another org or namespace")
    age = _time(report["created_at"]) - _time(plan["created_at"])
    if age < timedelta(0) or age >= (GRACE if recover else timedelta(days=1)):
        raise ValueError("The plan or recovery window expired")
    if not recover and plan.get("guide_revision") != report["guide_revision"]:
        raise ValueError("The guide changed. Preview again.")


def _validate_dest(dest: Row) -> None:
    if isinstance(dest, dict) and len(dest) == 1:
        files = dest.get("files")
        if (
            isinstance(files, list)
            and files
            and all(isinstance(f, str) and f.strip() for f in files)
        ):
            return
        repo = dest.get("repo")
        if isinstance(repo, str) and re.fullmatch(r"repo:[0-9a-f]{10}", repo):
            return
        line = dest.get("gotcha")
        if (
            isinstance(line, str)
            and line.strip()
            and len(line.splitlines()) == 1
            and line == line.strip()
        ):
            return
        if "repo" in dest:
            raise ValueError("Use the checkout tag (repo: followed by ten lowercase hex digits)")
    raise ValueError("Choose files, repo or gotcha for each selected pin")


def _validate_choices(choices: list[Row]) -> None:
    """No later step may retire or rewrite a memory an earlier one changed."""
    seen: set[str] = set()
    for item in choices:
        if item["action"] == "convert":
            _validate_dest(item["destination"])
        if item["action"] == "merge":
            cluster = item.get("cluster")
            if (
                not isinstance(cluster, dict)
                or not re.fullmatch("[a-f0-9]{64}", cluster.get("cluster_hash", ""))
                or not cluster.get("canonical_key")
                or not cluster.get("canonical_value")
                or cluster["canonical_key"] != item.get("memory_key")
                or not item.get("reason")
                or not isinstance(cluster.get("members"), list)
                or len(cluster["members"]) < 2
            ):
                raise ValueError("Incomplete merge preview")
            rows = cluster["members"]
            if any(row.get("value_truncated") for row in rows):
                raise ValueError("Review the complete cluster in the dashboard")
        else:
            rows = [item]
            if "replace" in item:
                rows.append(item["replace"])
            if not item.get("agent") or not item.get("version") or not item.get("reason"):
                raise ValueError("Incomplete memory preview")
        for row in rows:
            mid = row.get("memory_id")
            if not mid or not row.get("memory_key") or not row.get("content_sha256"):
                raise ValueError("Incomplete memory preview")
            if mid in seen:
                raise ValueError("A memory was selected twice. Choose one action per memory.")
            seen.add(mid)


def _selected(plan: Row, report: Row) -> list[Row]:
    choices = []
    for item in plan["items"]:
        if item.get("selected") is not True:
            continue
        if item["action"] == "merge":
            if item["agent"].strip() in ("", "*", "-"):
                raise ValueError("A merge needs a single agent")
            # A saved plan can be a previous receipt. Only keep the reviewed inputs.
            fields = ("action", "agent", "memory_key", "selected", "reason", "cluster")
            choices.append({key: item[key] for key in fields if key in item})
            continue
        candidate = next((x for x in report["items"] if x["memory_id"] == item["memory_id"]), None)
        if (
            candidate is None
            or candidate["action"] == "trial"
            or any(
                candidate.get(k) != item.get(k)
                for k in (
                    "version",
                    "memory_key",
                    "agent",
                    "content_sha256",
                    "action",
                    "replace",
                    "reason",
                )
            )
        ):
            raise ValueError("A selected row changed or needs manual review. Preview again.")
        if candidate["action"] == "convert":
            candidate["destination"] = item["destination"]
        candidate["selected"] = True
        choices.append(candidate)
    return choices


async def _merge_content_matches(agent: Any, name: str, head: Row, member: Row) -> bool:
    if not isinstance(head.get("value"), (dict, list)):
        return bool(head["content_sha256"] == member["content_sha256"])
    # Reading an object can omit null fields. The list carries its stored hash.
    # A marker narrows the read by ID. Compare the full ID, version and hash
    # since the short ID can also name another row.
    memory_id = member["memory_id"]
    short_id = memory_id.replace("-", "").lower()[:12]
    marker = f"loom:{short_id}.{member['content_sha256'][:8]}"
    page = await agent.call(
        "memory.list",
        {
            **SHARED,
            "agent": name,
            "marker": marker,
            "prefix": member["memory_key"],
            "include_duplicates": True,
            "fields": ["memory_id", "version", "content_sha256"],
            "limit": 200,
        },
    )
    for row in page["entries"]:
        if row["memory_id"] == memory_id:
            return bool(
                row["version"] == head["version"]
                and row["content_sha256"] == member["content_sha256"]
            )
    if page.get("truncated") or page.get("next_cursor"):
        raise ValueError(
            f"Merge skipped. Could not verify {json.dumps(member['memory_key'])} "
            "in one page of matches. Check its version before retrying."
        )
    return False


async def _check_merge_member(agent: Any, item: Row, member: Row) -> None:
    cluster = item["cluster"]
    key = member["memory_key"]
    head = await agent.call("memory.get", {**SHARED, "agent": item["agent"], "memory_key": key})
    if not head.get("found"):
        problem = "is no longer available"
    elif (
        not {
            "memory_id",
            "content_sha256",
            "expires_at",
            "pinned",
            "lock_mode",
            "source_class",
            "status",
            "sensitivity",
        }
        <= head.keys()
    ):
        problem = "could not be verified"
    elif head.get("namespace") and head["namespace"] != agent.namespace:
        problem = "is no longer available here"
    elif head["memory_id"] != member["memory_id"]:
        problem = "changed since the preview"
    elif (
        key == cluster.get("canonical_key")
        and head.get("source_trace") == "memory.consolidate"
        and head.get("value") == cluster["canonical_value"]
        and head["content_sha256"] != member["content_sha256"]
    ):
        raise ValueError(
            f"A summary may already be saved at {json.dumps(key)}. "
            "Compare it with the remaining originals before retrying this group."
        )
    elif head["expires_at"]:
        problem = "has an expiry"
    elif head.get("pinned"):
        problem = "is pinned"
    elif head.get("lock_mode"):
        problem = "is locked"
    elif head.get("protected"):
        problem = "is protected"
    elif head.get("memory_type") in JUDGED_ALONE:
        problem = f"has type {head['memory_type']}"
    elif reason := _tag_exclusion(head.get("tags", [])):
        problem = reason
    elif head.get("source_class") == "external":
        problem = "is external"
    elif head.get("sensitivity") == "high":
        problem = "has high sensitivity"
    elif head.get("fact_scope", "everywhere") != "everywhere":
        problem = f"has {head['fact_scope']} scope"
    elif head["status"] not in ("active", "duplicate", "conflicted"):
        problem = "is no longer eligible"
    elif not await _merge_content_matches(agent, item["agent"], head, member):
        problem = "changed since the preview"
    else:
        return
    raise ValueError(
        f"Merge skipped. {json.dumps(key)} {problem}. "
        "Use --merges-only AGENT or --weekly AGENT to review a new group."
    )


async def _check_merge_members(agent: Any, item: Row) -> None:
    cluster = item["cluster"]
    target = cluster.get("canonical_key")
    # A previous apply can save the summary under an original key before retiring
    # the other members. Inspect that key first in case another key is already gone.
    for member in sorted(cluster["members"], key=lambda m: m["memory_key"] != target):
        try:
            await _check_merge_member(agent, item, member)
        except (
            KeyError,
            IndexError,
            TypeError,
            AttributeError,
            TimeoutError,
            LoomError,
            httpx.HTTPError,
        ) as e:
            key = json.dumps(member["memory_key"])
            raise ValueError(
                f"Merge skipped. Could not verify {key}. "
                "Retry this group from the saved plan before applying it."
            ) from e


async def _merge(agent: Any, item: Row) -> None:
    await _check_merge_members(agent, item)
    result = await agent.call(
        "memory.consolidate_apply",
        {**SHARED, "agent": item["agent"], "clusters": [item["cluster"]]},
    )
    saved = result["clusters"][0]
    status, reason = saved["status"], saved["reason"]
    if status == "skipped":
        if reason == "not_reached":
            raise ValueError(
                "Time ran out before this group. Retry only this group from the reviewed plan."
            )
        why = {
            "changed": "The group changed or a source is no longer eligible.",
            "checks_required": "A source needs regression checks.",
            "unsafe_merge": "The suggested summary did not pass the safety checks.",
        }.get(reason, "The server skipped this group.")
        raise ValueError(
            f"Merge skipped. {why} Use --merges-only AGENT or --weekly AGENT to prepare a new plan."
        )
    if status == "applied" and reason == "members_left_live":
        item["memory_key"] = saved["canonical_key"]
        item["retired_keys"] = saved["retired_keys"]
        raise ValueError(
            "Summary saved. Some originals are still active. "
            "Compare them with the summary before taking further action."
        )
    if status not in ("applied", "already_applied") or reason:
        raise ValueError("Merge incomplete. Check each member before trying again.")
    item["memory_key"] = saved["canonical_key"]
    item["retired_keys"] = saved["retired_keys"]


async def _check_recovery(agent: Any, item: Row) -> None:
    # A receipt from a later read can name someone else's write. Gaps in the
    # history can hide that change even if the last two revisions seem to agree.
    if item.get("version_source") != "write":
        raise ValueError("No version from the write. Review this memory manually.")
    head = await _fresh(agent, item)
    if item["action"] == "clear_expiry" and (
        not head["expires_at"] or head["expire_reason"] != EXPIRY + " - " + item["reason"]
    ):
        raise ValueError("Expiry changed")

    # The current receipt and the visible history must agree.
    rows = (await agent.call("memory.history", {**_identity(item), "limit": 2}))["rows"]
    reviewed = int(item["reviewed_version"])
    if (
        len(rows) != 2
        or any(r.get("withheld") or r["memory_id"] != item["memory_id"] for r in rows)
        or str(rows[0]["version"]) != str(item["version"])
        # The history can omit a copy that only updates entities.
        or not int(rows[1]["version"]) <= reviewed < int(rows[0]["version"])
    ):
        raise ValueError(
            "Cannot verify the saved change. Check the last two versions before recovery."
        )


async def _change(agent: Any, item: Row, revision: int, cap: int = CAP) -> int:
    action = item["action"]
    if action in ("accept", "reject", "reopen"):
        saved = await _decision(agent, item)
        if action == "reject":
            if not saved:
                raise ValueError("Check the rejected proposal before attempting recovery.")
            item["saved_version"] = saved
            item["version_source"] = "write"
    elif action == "expire":
        await _check(agent, item)
        change = await _expire(agent, item, False)
        if change is None:
            raise ValueError("Expiry refused")
        # A fresh read here could capture another reviewer's timer.
        if change.get("version") is None:
            raise ValueError("Check the scheduled expiry before attempting recovery.")
        item["saved_version"] = str(change["version"])
        item["version_source"] = "write"
    elif action == "clear_expiry":
        await _check_recovery(agent, item)
        try:
            result = await agent.call(
                "memory.touch", {**_identity(item), "clear_expiry_at_version": item["version"]}
            )
        except LoomError as error:
            if error.status == 409:
                raise ValueError("The expiry changed. Review the current version.") from error
            if error.status == 422:
                raise ValueError(
                    "Check that this server supports clear_expiry_at_version before retrying."
                ) from error
            raise
        if not result["touched"] or result.get("expires_at"):
            raise ValueError("Could not clear expiry")
    elif action == "pin":
        await _pin(agent, item, cap)
    elif action == "convert":
        return await _convert(agent, item, revision)
    elif action == "merge":
        await _merge(agent, item)
    else:
        raise ValueError("No automatic change for this action")
    return revision


async def _apply(agent: Any, report: Row, choices: list[Row], cap: int = CAP) -> None:
    if not choices:
        report["items"] = []
        report["notes"].append("No changes selected.")
        return
    revision = report["guide_revision"]
    report["items"] = choices
    for item in choices:
        try:
            revision = await _change(agent, item, revision, cap)
            item["result"] = "applied"
        except (KeyError, IndexError, TypeError, AttributeError):
            item["result"] = "check"
            item["detail"] = "Incomplete server answer. Check the saved row."
        except (ValueError, LoomError, httpx.HTTPError) as error:
            item["result"] = "check"
            item["detail"] = str(error) if isinstance(error, ValueError) else type(error).__name__
    report["guide_revision"] = revision
    try:
        report["primer"] = (await agent.call("curator.status", {"sections": ["primer"]}))["primer"]
    except (LoomError, httpx.HTTPError, KeyError, IndexError, TypeError, AttributeError):
        report["notes"].append("Could not refresh primer totals after writing")


def _review_prefix(prefix: str | None, plan: Row | None, weekly: str | None) -> str | None:
    if plan is not None:
        saved = plan.get("prefix")
        if "rule_prefix" in plan:
            scope = rule_prefix(plan["rule_prefix"])
            if saved is not None and saved != scope:
                raise ValueError("The receipt names two different prefixes")
            saved = scope
        if prefix is not None and prefix != saved:
            raise ValueError("Use the prefix from the saved review")
        prefix = saved
    if prefix is None:
        return None
    if not isinstance(prefix, str) or not prefix.strip() or len(prefix) > 256:
        raise ValueError("Give --prefix a key prefix of 1 to 256 characters")
    if weekly is not None:
        raise ValueError("Run --weekly separately. Merge groups can span several prefixes.")
    if plan is not None:
        allowed = ("trial", "accept", "reject", "expire")
        if "rule_prefix" in plan:
            allowed = ("pin", "convert", "reject", "expire")
        for item in plan["items"]:
            if (
                item.get("action") not in allowed
                or not item["memory_key"].startswith(prefix)
                or (item.get("replace") and not item["replace"]["memory_key"].startswith(prefix))
            ):
                raise ValueError("The saved review includes a change outside its prefix")
    return prefix


def _merge_scope(
    agent: str | None, plan: Row | None, weekly: str | None, prefix: str | None, recover: bool
) -> str | None:
    if plan is not None:
        saved = plan.get("merges_only")
        if agent is not None and agent != saved:
            raise ValueError("Use the agent from the saved merge review")
        agent = saved
    if agent is None:
        return None
    if not isinstance(agent, str) or agent.strip() in ("", "*", "-"):
        raise ValueError("Give --merges-only a single agent name")
    if weekly is not None or prefix is not None:
        raise ValueError("Run --merges-only separately from --weekly and --prefix")
    if recover:
        raise ValueError("Merges cannot be undone with --recover")
    if plan is not None and any(
        item.get("action") != "merge" or item.get("agent") != agent for item in plan["items"]
    ):
        raise ValueError("The saved review includes changes outside this agent's merge groups")
    return agent


async def _run_rules(agent: Any, report: Row, rules: Rules, apply: bool) -> Row:
    report["rule_prefix"] = rules.key_prefix
    report["pin_cap"] = rules.pin_cap
    choices = rules.choices(report)
    _validate_choices(choices)
    if apply:
        report["review"] = [i for i in report["items"] if not i["selected"]]
        await _apply(agent, report, choices, rules.pin_cap)
    return report


async def run(
    agent: Any,
    *,
    now: datetime,
    prefix: str | None = None,
    merges_only: str | None = None,
    weekly: str | None = None,
    questions: bool = False,
    plan: Row | None = None,
    recover: bool = False,
    apply: bool = False,
    rules: Rules | None = None,
) -> Row:
    if (
        re.fullmatch(r"u-.{1,40}-[0-9a-f]{8}(-[2-6]|-[0-9a-f]{8})?", agent.namespace)
        or agent.namespace.startswith(("col-me-", "personal-"))
        or agent.namespace
        in (
            "",
            "*",
            "-",
        )
    ):
        raise ValueError("Choose a shared memory namespace")
    if rules:
        if (rules.org, rules.namespace) != (agent.org, agent.namespace):
            raise ValueError("These rules belong to another org or namespace")
        if prefix or merges_only or plan is not None or recover:
            raise ValueError("Run --rules separately from a saved review or a narrower scope")
        for change in rules.conversions.values():
            _validate_dest(change["destination"])
    ns = await agent.call("namespace.get")
    if (
        not ns.get("found")
        or ns.get("own")
        or ns.get("owner_email") == agent.namespace
        or not ns.get("active")
        or ns.get("kind") != "memory"
        or ns["namespace"] != agent.namespace
    ):
        raise ValueError("Choose an active shared memory namespace")
    if (apply or recover) and plan is None and not rules:
        raise ValueError("Review a --plan or --recover file first")
    if plan is not None and not isinstance(plan, dict):
        raise ValueError("Give a JSON file from curator run")
    if plan is not None and "rule_prefix" in plan and not recover:
        raise ValueError("Use --rules with --apply to recheck a maintenance preview")
    if weekly and plan is not None:
        raise ValueError("Run --weekly only when preparing a preview")
    prefix = _review_prefix(prefix, plan, weekly)
    merges_only = _merge_scope(merges_only, plan, weekly, prefix, recover)
    # A saved plan already names the groups to recheck. It never needs another model call.
    scan = (merges_only or weekly) if plan is None else None
    report = await _preview(agent, now, scan, questions, prefix, merges_only, rules)
    report["mode"] = "apply" if apply else "preview"
    if rules:
        return await _run_rules(agent, report, rules, apply)
    if plan is not None:
        _validate(plan, report, recover)
        if recover:
            undo = {"reject": "reopen", "expire": "clear_expiry"}
            choices = [
                {
                    **row,
                    "reviewed_version": row["version"],
                    "version": row["saved_version"],
                    "action": undo[row["action"]],
                    "result": "preview",
                }
                for row in plan["items"]
                if row.get("result") == "applied" and row["action"] in undo
            ]
        else:
            choices = _selected(plan, report)
        _validate_choices(choices)
        if apply:
            await _apply(agent, report, choices)
        else:
            for item in choices:
                try:
                    if item["action"] == "merge":
                        await _check_merge_members(agent, item)
                    elif recover:
                        await _check_recovery(agent, item)
                except ValueError as e:
                    item.update(result="check", detail=str(e))
                except (
                    KeyError,
                    IndexError,
                    TypeError,
                    AttributeError,
                    LoomError,
                    httpx.HTTPError,
                ):
                    item.update(
                        result="check", detail="Could not verify the saved version. Preview again."
                    )
            report["items"] = choices
    return report


def _failed_previews(report: Row) -> int:
    # A failed group has no item to mark for review.
    return int(report.get("weekly", {}).get("clusters_failed", 0))


def _follow_up(report: Row, failed: int, counts: Counter[str]) -> list[str]:
    """Give a reader a next step without disclosing a namespace, key or question."""
    follow = []
    if failed:
        follow.append("Check failed items in the local receipt before retrying.")
    if counts["merge"]:
        follow.append("Compare duplicate groups with the originals before merging.")
    if report.get("held") or counts["trial"]:
        follow.append(
            "Open the review queue for held proposals. Check the local report for other holds."
        )
    if report["gaps"]["repeated"] and not report["gaps"]["reason"]:
        follow.append("Review repeated gaps in Curator and propose a sourced answer.")
    if report["mode"] == "apply" and (counts["reject"] or counts["expire"]):
        follow.append(
            "Review rejections and timers within 14 days. Preview recovery with --recover."
        )
    return follow


def summary(report: Row) -> str:
    """Only fixed labels and counts cross the webhook boundary."""
    primer = report["primer"]
    budget = (
        "Primer unavailable"
        if primer["unavailable"]
        else f"Guide {primer['guide_tokens']}/{primer['guide_budget_tokens']} tokens, "
        f"{primer['pinned']}/{report.get('pin_cap', CAP)} pins "
        f"({primer['pinned_tokens']}/{primer['pinned_budget_tokens']} tokens)"
    )
    counted = [i for i in report["items"] if i.get("result") != "check"]
    counts = Counter(i["action"] for i in counted)
    previews = _failed_previews(report)
    failed = len(report["items"]) - len(counted) + previews
    details = []
    if "selected" in report:
        details.append(f"Rules selected {report['selected']}, held {report['held']} for review")
    if previews:
        details.append(f"Failed merge previews {previews}. Review the originals before retrying.")
    if counts["expire"]:
        # Reasons also appear on recovery receipts. Send only fixed category names.
        expiry = Counter(i["reason"] for i in counted if i["action"] == "expire")
        details.append(
            f"Expiry · episodic {expiry['episodic']}, preference {expiry['preference']}, "
            f"direct writes {expiry['bypassed proposal']}"
        )
    if report["mode"] == "apply" and not report.get("merges_only"):
        trials = report["trials_at_preview"]
        added = sum(
            i["action"] == "convert" and i.get("guide_line_added") is True for i in report["items"]
        )
        removed = sum(i["action"] == "pin" and bool(i.get("replace")) for i in counted)
        details.append(
            f"On trial at preview {trials}, pins replaced {removed}, guide lines added {added}"
        )
    scope = (
        " · merges only"
        if report.get("merges_only")
        else " · filtered review"
        if report.get("prefix")
        else ""
    )
    totals = ", ".join(f"{k} {v}" for k, v in sorted(counts.items()))
    if not totals:
        totals = "Review incomplete" if failed else "No actions"
    gap = report["gaps"]
    return "\n".join(
        [
            "Curator " + report["mode"] + scope,
            totals + f", check {failed}",
            *details,
            budget,
            "Search history unavailable"
            if gap["reason"]
            else f"Repeated gaps {len(gap['repeated'])}, withheld {gap['withheld']}",
            f"Review notes {len(report['notes'])}",
            *_follow_up(report, failed, counts),
        ]
    )


async def command(agent: Any, args: Any) -> int:
    path = args.plan or args.recover
    rules_path = getattr(args, "rules", None)
    rules = (
        Rules.read(await asyncio.to_thread(Path(rules_path).read_text, encoding="utf-8"))
        if rules_path
        else None
    )
    if args.choose and not sys.stdin.isatty():
        raise ValueError("--choose needs a terminal")
    if args.choose:
        preview = await run(
            agent,
            now=datetime.now(UTC),
            weekly=args.weekly,
            questions=args.questions,
            prefix=args.prefix,
            merges_only=args.merges_only,
        )
        await choose(agent, preview)
    plan = (
        json.loads(await asyncio.to_thread(Path(path).read_text, encoding="utf-8"))
        if path
        else preview
        if args.choose
        else None
    )
    if path and (not isinstance(plan, dict) or not isinstance(plan.get("items"), list)):
        raise ValueError("Give a JSON file from curator run")

    url = os.environ.get("LOOM_CURATOR_WEBHOOK_URL", "") if args.post else ""
    if args.post and not url.startswith("https://"):
        raise ValueError("Set LOOM_CURATOR_WEBHOOK_URL to an HTTPS incoming webhook")
    report = await run(
        agent,
        now=datetime.now(UTC),
        weekly=None if args.choose else args.weekly,
        prefix=args.prefix,
        merges_only=args.merges_only,
        questions=args.questions,
        plan=plan,
        recover=bool(args.recover),
        apply=not args.dry_run,
        rules=rules,
    )
    # --choose checks the selection without running the model a second time.
    # Only carry counts from this command's preview. A saved file is user input.
    if args.choose and "weekly" in preview:
        report["weekly"] = preview["weekly"]
    failed = _failed_previews(report) > 0 or any(
        item.get("result") == "check" for item in report["items"]
    )
    if args.post:
        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(url, json={"text": summary(report)})
                response.raise_for_status()
            report["posted"] = True
        except (httpx.HTTPError, httpx.InvalidURL):
            report["posted"] = False
            report["notes"].append(
                "Webhook delivery failed. Check the destination before retrying."
            )
            failed = True
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(summary(report))
        for row in report["items"]:
            label = json.dumps(row["memory_key"])
            print(
                row.get("result", ""),
                row["action"],
                label,
                "—",
                row.get("detail", row["reason"]),
                row.get("rule_reason", ""),
            )
        for note in report["notes"]:
            print(note)
        if args.dry_run and not failed:
            if rules:
                print("Add --apply to run only selected rules on a fresh preview.")
            elif not path:
                print("Use --choose --apply to read each change and select which to make.")
            else:
                print("Add --apply to make these changes.")
    return 1 if failed else 0
