"""`loom.erasure.search_commands`: the identifier search as a POSIX shell script, the same
bytes the dashboard's Copy search commands gives (tests/fixtures/search_commands_cases.json).
The namespace listing and every grep call follow `next_cursor`, a grep reading any case
1,000 lines at a time; every memory.list call reads every agent, user and session and
advances `offset` by `rows_read` until `truncated` is false; a form is one shell word
whatever it holds, and a form and a namespace are sent as JSON; a caller the org listing
refuses AUTH_INSUFFICIENT searches the active namespaces it holds a role in, and any other
failure of the listing stops the script. The script runs against a fake `loom` and writes
every answer to rows.json, which reads as the pages the preview takes.

A defect these fail on: a namespace past the listing's first page left unsearched, a grep
that misses a form stored in another case, a memory loop that stops at a page whose rows
were filtered out, a form split or run by the shell, a namespace with a space or a `*`
split or expanded by the shell, a form that starts with @ read as a file name, a
namespace admin's search that stops at the org listing, an org admin's search narrowed
by an outage, or the two clients giving different scripts."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
from loom import erasure

ROOT = Path(__file__).resolve().parents[2]
CASES = json.loads((ROOT / "tests" / "fixtures" / "search_commands_cases.json").read_text())


@pytest.mark.parametrize("case", CASES["cases"], ids=lambda c: c["name"])
def test_the_script_is_the_fixtures(case: dict[str, object]) -> None:
    assert erasure.search_commands(case["forms"]) == case["script"]  # type: ignore[arg-type]


def test_every_call_carries_its_paging_arguments() -> None:
    script = erasure.search_commands(["a"])
    grep_calls = script.count("loom call knowledge.grep")
    assert grep_calls == 2 == script.count("ignore_case:=true limit:=1000")
    assert script.count('cursor:="$cursor"') == 2  # namespace.list and knowledge.grep
    assert script.count('pattern:="$form"') == 2 and 'contains:="$form"' in script
    assert "agent='*' user_id='*' session_id='*'" in script
    assert "offset=$((offset + $(printf '%s' \"$page\" | jq -r '.rows_read')))" in script
    assert "jq -r '.truncated')\" = true ] || break" in script


# A fake `loom call` answering two namespace.list pages, the second naming a namespace
# with a space and a `*` (or, under NOT_ORG_ADMIN, refusing it as `loom call` words an
# AUTH_INSUFFICIENT refusal and answering namespace.list_mine; under LIST_DOWN, failing
# it as an outage), then per namespace two grep pages, echoing the namespace sent as
# JSON, and two memory.list pages (the first truncated, with more rows read than
# listed), as the guide's loop meets them. Like the real one it reads `name=@file` as a
# file, which no call may send; each call's arguments are logged one a line to calls.log.
FAKE_LOOM = r"""#!/bin/sh
shift  # call
op=$1; shift
ns=''
for arg in "$@"; do
  printf '%s\n' "$arg" >> calls.log
  case "$arg" in
  namespace:=*) ns=${arg#namespace:=} ;;
  *:=*) ;;
  *=@*) echo "no such file: ${arg#*=@}" >&2; exit 2 ;;
  esac
done
case "$op" in
namespace.list)
  [ -z "${NOT_ORG_ADMIN:-}" ] || { echo 'loom call: [AUTH_INSUFFICIENT] role ORG_ADMIN required' >&2; exit 1; }
  [ -z "${LIST_DOWN:-}" ] || { echo 'loom call: [BACKEND_UNAVAILABLE] try again' >&2; exit 1; }
  case "$*" in
  *'cursor:="n1"'*) echo '{"rows": [{"namespace": "q3 *plans"}], "next_cursor": null}' ;;
  *) echo '{"rows": [{"namespace": "eng"}], "next_cursor": "n1"}' ;;
  esac ;;
namespace.list_mine)
  echo '{"rows": [{"namespace": "eng", "status": "active"}, {"namespace": "hr", "status": "pending"}]}' ;;
knowledge.grep)
  case "$*" in
  *'cursor:="c1"'*) echo "{\"lines\": [{\"namespace\": $ns, \"source_uri\": \"drive://b\"}], \"next_cursor\": null}" ;;
  *) echo "{\"lines\": [{\"namespace\": $ns, \"source_uri\": \"drive://a\"}], \"next_cursor\": \"c1\"}" ;;
  esac ;;
memory.list)
  case "$*" in
  *offset:=0*) echo '{"entries": [{"memory_id": "m1"}], "truncated": true, "rows_read": 3}' ;;
  *offset:=3*) echo '{"entries": [{"memory_id": "m2"}], "truncated": false, "rows_read": 1}' ;;
  *) echo "unexpected offset: $*" >&2; exit 1 ;;
  esac ;;
esac
"""


def _run(
    tmp_path: Path, forms: list[str], *, check: bool = True, **env: str
) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    loom = bin_dir / "loom"
    loom.write_text(FAKE_LOOM)
    loom.chmod(loom.stat().st_mode | stat.S_IEXEC)
    script = tmp_path / "search.sh"
    script.write_text(erasure.search_commands(forms))
    path = {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    return subprocess.run(
        ["sh", str(script)],
        cwd=tmp_path,
        env={**os.environ, **path, **env},
        check=check,
        timeout=60,
        capture_output=True,
        text=True,
    )


NEEDS_JQ = pytest.mark.skipif(shutil.which("jq") is None, reason="the script reads answers with jq")


@NEEDS_JQ
def test_the_script_writes_every_page_to_rows_json(tmp_path: Path) -> None:
    _run(tmp_path, ["@Ana O'Brien"])
    pages = erasure.read_added_file(tmp_path / "rows.json")
    # A namespace with a space and a `*` is searched as one name, never split or expanded.
    assert pages == [
        {"namespace": "eng", "documents": ["drive://a", "drive://b"]},
        {"namespace": "q3 *plans", "documents": ["drive://a", "drive://b"]},
        {"memories": ["m1", "m2"]},
    ]
    # The form and the namespace reach each call whole, as JSON: never a file name.
    sent = (tmp_path / "calls.log").read_text().splitlines()
    form = json.dumps("@Ana O'Brien")
    assert sent.count(f"pattern:={form}") == 4 and sent.count(f"contains:={form}") == 4
    assert sent.count('namespace:="q3 *plans"') == 4


@NEEDS_JQ
def test_a_caller_who_may_not_list_the_org_searches_its_own_namespaces(tmp_path: Path) -> None:
    done = _run(tmp_path, ["ana@acme.com"], NOT_ORG_ADMIN="1")
    assert "Searching the namespaces you hold a role in." in done.stderr
    pages = erasure.read_added_file(tmp_path / "rows.json")
    # The pending request's namespace is not one the caller reads.
    assert pages == [
        {"namespace": "eng", "documents": ["drive://a", "drive://b"]},
        {"memories": ["m1", "m2"]},
    ]


@NEEDS_JQ
def test_a_listing_that_fails_otherwise_stops_the_search(tmp_path: Path) -> None:
    """Only the org listing's AUTH_INSUFFICIENT refusal narrows the search: an outage
    stops the script with its error, never searching the caller's own namespaces alone."""
    done = _run(tmp_path, ["ana@acme.com"], check=False, LIST_DOWN="1")
    assert done.returncode != 0
    assert "[BACKEND_UNAVAILABLE] try again" in done.stderr
    assert "Searching the namespaces you hold a role in." not in done.stderr
    assert not (tmp_path / "rows.json").exists()
