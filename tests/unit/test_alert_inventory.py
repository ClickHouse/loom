"""Every alert the docs and the dashboard specs ask for is a chart rule or a Watch row, and
every chart rule has a row in monitoring.md's alert tables that links its runbook.

A documented alert is, in every Markdown file under docs/ (but docs/benchmarks/, whose
pages describe benchmark corpora) and deploy/:
- a row of a table whose header row or nearest heading says alert;
- a section below a heading that says alert (a runbook section);
- any other paragraph, list item or table row that says alert, alerts or alerting;
and each `alert` block of a deploy/dashboards spec.

An item passes when it names a chart rule and no `Loom…` name that is not one. A section,
a paragraph or a row of another table also passes when it links the Watch table or sits in
it, and a paragraph or such a row when it links an alert page or sits in a section that
names a rule or links a runbook. A dashboard block passes when the Watch table
names it. ALLOW holds the senses of the word that ask for no alert, each with its reason; an
entry that excuses no line fails, so the list keeps only senses the docs still use."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
RULES = ROOT / "deploy" / "helm" / "loom" / "rules"
MONITORING = "docs/operations/monitoring.md"
WATCH = "Watch"

WORD = re.compile(r"\balert(?:s|ing)?\b", re.I)
NAME = re.compile(r"\bLoom[A-Z][A-Za-z0-9]*\b")
HEADING = re.compile(r"^(#+)\s+(.*)")
FENCE = re.compile(r"^\s*(```|~~~)")
LIST_ITEM = re.compile(r"^\s*(?:[-*+]|\d+\.)\s")
SEPARATOR = re.compile(r"^\s*\|[\s:|-]+\|\s*$")
RELATED = re.compile(r"(?:Related|See also)\b")
# A link to a page that holds alerts: a runbook, the alert tables, the chart's rules.
ALERT_PAGE = re.compile(
    r"(?<![\w-])alerts\.md|monitoring\.md#what-to-alert-on|kubernetes\.md#alert-rules"
    r"|\]\(#(?:what-to-alert-on|alert-rules)\)"
)
WATCH_LINK = re.compile(r"(?:monitoring\.md|\]\()#watch\)")
RUNBOOK_LINK = re.compile(r"\]\((?:[\w./-]*/)?alerts\.md#([a-z0-9]+)\)")

# The senses of the word that ask for no alert.
ALLOW: tuple[tuple[str, str], ...] = (
    (
        r"(?-i:`(?:ui/)?Alert`)|an alert, pagination|one alert (?:under|in)|inside the alert",
        "the dashboard's Alert component, a message on the page",
    ),
    (r"alert[ -]inbox|alert delivery", "the inbox a namespace's budget warnings go to"),
    (r"the alert is weekly", "the curator's weekly reminder to a namespace's inbox"),
    (r"code scanning alerts", "the repository's CodeQL findings"),
    (r"alerts go silent", "when the chart's rules cannot fire"),
    (r"an alert on `severity|guard on an alert", "how a query over a metric must read"),
    (
        r"dashboards/alerts|trends and alerts|dashboard or alert user|their alerts\s+apart",
        "what a tool, a store, a grant or a label serves",
    ),
)
_ALLOW = [(re.compile(pattern, re.I), why) for pattern, why in ALLOW]


@dataclass(frozen=True)
class Item:
    """One documented alert: its kind (row, section, text or dashboard), where it is,
    what it says, the section a text item sits in, and whether it sits in the Watch
    section."""

    kind: str
    where: str
    text: str
    section: str = ""
    watch: bool = False


def chart_rules() -> set[str]:
    return {
        rule["alert"]
        for path in RULES.glob("*.rules.yaml")
        for group in yaml.safe_load(path.read_text(encoding="utf-8"))["groups"]
        for rule in group["rules"]
        if "alert" in rule
    }


def _fenced(lines: list[str]) -> list[bool]:
    """Whether each line is part of a code fence, its fence lines included."""
    out, inside = [], False
    for line in lines:
        fence = bool(FENCE.match(line))
        out.append(inside or fence)
        if fence:
            inside = not inside
    return out


def markdown_items(rel: str, text: str) -> list[Item]:
    """The documented alerts of one Markdown file."""
    lines = text.splitlines()
    fenced = _fenced(lines)
    heads = [
        (i, len(m[1]))
        for i, line in enumerate(lines)
        if not fenced[i] and (m := HEADING.match(line))
    ]

    def section(i: int) -> str:
        start = max((h for h, _ in heads if h <= i), default=0)
        end = min((h for h, _ in heads if h > i), default=len(lines))
        return "\n".join(lines[start:end])

    def body(i: int, level: int) -> str:
        end = min((h for h, lvl in heads if h > i and lvl <= level), default=len(lines))
        return "\n".join(lines[i:end])

    items: list[Item] = []
    stack: list[tuple[int, str]] = []
    table: str | None = None
    para: list[int] = []

    def watching() -> bool:
        return bool(stack) and stack[-1][1] == WATCH

    def flush() -> None:
        said = "\n".join(lines[i] for i in para)
        if para and WORD.search(said):
            items.append(Item("text", f"{rel}:{para[0] + 1}", said, section(para[0]), watching()))
        para.clear()

    for i, line in enumerate(lines):
        heading = None if fenced[i] else HEADING.match(line)
        if fenced[i] or heading or not line.strip():
            flush()
            table = None
        if heading:
            level, title = len(heading[1]), heading[2].strip()
            stack = [h for h in stack if h[0] < level]
            below_alert = any(lvl >= 2 and WORD.search(t) for lvl, t in stack)
            if below_alert and title != WATCH and not RELATED.match(title):
                items.append(Item("section", f"{rel}:{i + 1}", body(i, level)))
            stack.append((level, title))
        if fenced[i] or heading or not line.strip():
            continue
        if line.lstrip().startswith("|"):
            flush()
            if table is None:
                near = stack[-1][1] if stack else ""
                alert = WORD.search(line) or WORD.search(near)
                table = WATCH if near == WATCH else "alert" if alert else "other"
            elif SEPARATOR.match(line):
                pass
            elif table == "alert":
                items.append(Item("row", f"{rel}:{i + 1}", line))
            elif WORD.search(line):
                items.append(Item("text", f"{rel}:{i + 1}", line, section(i), table == WATCH))
            continue
        table = None
        if LIST_ITEM.match(line):
            flush()
        para.append(i)
    flush()
    return items


def dashboard_items(rel: str, spec: object) -> list[Item]:
    """Each `alert` block of a dashboard spec."""
    found: list[Item] = []

    def walk(node: object) -> None:
        if isinstance(node, dict):
            alert = node.get("alert")
            if isinstance(alert, dict):
                found.append(Item("dashboard", f"{rel}:{alert.get('name')}", json.dumps(alert)))
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(spec)
    return found


def watch_rows(monitoring: str) -> list[str]:
    """The rows of the Watch table in monitoring.md, header and separator left out."""
    rows, inside, seen = [], False, 0
    for line in monitoring.splitlines():
        heading = HEADING.match(line)
        if heading:
            inside = heading[2].strip() == WATCH
            continue
        if inside and line.lstrip().startswith("|"):
            seen += 1
            if seen > 2:
                rows.append(line)
    return rows


def verdict(item: Item, rules: set[str], watch: str) -> str:
    """What makes the item pass ('rule', 'watch', 'pointer', 'section' or 'allow: <why>'),
    or why it fails ('unruled', 'not a rule: <names>')."""
    names = set(NAME.findall(item.text))
    if names - rules:
        return "not a rule: " + ", ".join(sorted(names - rules))
    if names:
        return "rule"
    if item.kind == "dashboard":
        return "watch" if json.loads(item.text).get("name", "") in watch else "unruled"
    if item.kind == "row":
        return "unruled"
    if item.watch or WATCH_LINK.search(item.text):
        return "watch"
    if item.kind == "section":
        return "unruled"
    if ALERT_PAGE.search(item.text):
        return "pointer"
    if set(NAME.findall(item.section)) & rules or RUNBOOK_LINK.search(item.section):
        return "section"
    for pattern, why in _ALLOW:
        if pattern.search(item.text):
            return f"allow: {why}"
    return "unruled"


def inventory() -> list[Item]:
    pages = [p for p in (ROOT / "docs").rglob("*.md") if "benchmarks" not in p.parts]
    pages += list((ROOT / "deploy").rglob("*.md"))
    items = []
    for page in sorted(pages):
        items += markdown_items(str(page.relative_to(ROOT)), page.read_text(encoding="utf-8"))
    for spec in sorted((ROOT / "deploy" / "dashboards").glob("*.json")):
        items += dashboard_items(str(spec.relative_to(ROOT)), json.loads(spec.read_text()))
    return items


def runbook_rows(monitoring: str) -> set[str]:
    """The runbook anchors the rows of monitoring.md's alert tables link."""
    rows = [i for i in markdown_items(MONITORING, monitoring) if i.kind == "row"]
    return {anchor for row in rows for anchor in RUNBOOK_LINK.findall(row.text)}


def _monitoring() -> str:
    return (ROOT / MONITORING).read_text(encoding="utf-8")


def test_every_documented_alert_is_a_chart_rule_or_a_watch_row() -> None:
    rules, watch = chart_rules(), "\n".join(watch_rows(_monitoring()))
    found = [(i.where, verdict(i, rules, watch), i.text[:120]) for i in inventory()]
    assert [f for f in found if f[1] == "unruled" or f[1].startswith("not a rule")] == []


def test_every_chart_alert_has_an_inventory_row_that_links_its_runbook() -> None:
    rules = {rule.lower() for rule in chart_rules()}
    linked = runbook_rows(_monitoring())
    assert sorted(rules - linked) == []
    assert sorted(linked - rules) == []
    rows = watch_rows(_monitoring())
    assert rows
    for row in rows:
        assert all(cell.strip() for cell in row.strip().strip("|").split("|")), row


def test_every_allowed_sense_excuses_a_line() -> None:
    rules, watch = chart_rules(), "\n".join(watch_rows(_monitoring()))
    used = {verdict(i, rules, watch) for i in inventory()}
    assert [why for _, why in ALLOW if f"allow: {why}" not in used] == []


PAGE = """\
# Monitoring

## What to alert on

| Signal | Alert when |
| --- | --- |
| `loom.x` | above 0 ([`LoomX`](alerts.md#loomx)) |
| `loom.y` | above 0 |
| `loom.z` | above 0 ([`LoomNoSuchRule`](alerts.md#loomnosuchrule)) |

### Watch

Signals with no chart rule; alert on them as each row says.

| Signal | Watch for | Why no chart rule |
| --- | --- | --- |
| `loom.w` | above 0 | set per deployment |
| board's drift | above 0.05 | read on the board |

### Something to watch

Above 0 means a defect, which `LoomX` reports.

### Another

Read this.

## Operating

Alert on `loom.v` above 0.

Alert on `loom.w` above 0 ([watch](monitoring.md#watch)).

The [alerts](alerts.md) page holds each runbook.

```sh
# alert on nothing: a comment in a fence
```

| Metric | Means |
| --- | --- |
| `loom.u` | a gauge; alert at 3 |
"""


def test_each_kind_of_item_passes_or_fails_by_what_it_names() -> None:
    rules = {"LoomX"}
    items = markdown_items("p.md", PAGE)
    watch = "\n".join(watch_rows(PAGE))
    got = [(i.kind, i.where, verdict(i, rules, watch)) for i in items]
    assert got == [
        ("row", "p.md:7", "rule"),
        ("row", "p.md:8", "unruled"),
        ("row", "p.md:9", "not a rule: LoomNoSuchRule"),
        ("text", "p.md:13", "watch"),
        ("section", "p.md:20", "rule"),
        ("section", "p.md:24", "unruled"),
        ("text", "p.md:30", "unruled"),
        ("text", "p.md:32", "watch"),
        ("text", "p.md:34", "pointer"),
        ("text", "p.md:42", "unruled"),
    ]
    assert runbook_rows(PAGE) == {"loomx", "loomnosuchrule"}
    spec = {"tiles": [{"alert": {"name": "board's drift"}}, {"alert": {"name": "spike"}}]}
    blocks = [verdict(i, rules, watch) for i in dashboard_items("d.json", spec)]
    assert blocks == ["watch", "unruled"]
    near_rule = Item("text", "p.md:1", "alert on it", section="## X\n`LoomX` covers it")
    assert verdict(near_rule, rules, watch) == "section"
