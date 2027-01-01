"""The names a replaced decision was about, and whether another text still uses one.

`names` finds the specific names of a text: products, packages, services, commands, flags,
variables and paths. `dropped` compares a replaced text with the one that stands now and
answers the names of the old one that are no longer in force: the new text says the name is
gone, or brings a specific name of its own, so a rewording that only leaves a word out drops
nothing. `named` says how a third text, a note, writes such a name as in force. The words and
patterns are chosen on a labelled set (`bench/names_replaced.py`).

A note uses a word by whole parts of its identifiers (`REDIS_URL` uses Redis, `RedisStore`
does not), as the text index on the excerpt splits them. What the names are is read from the
texts alone: `entities` and `concepts` are filled by a model or the caller.

Not found, on purpose: a lower-case product outside `TOOLS` with no backticks, an unlisted
name at a sentence start, a ban on one use ("never run X in CI" keeps X), a new text with no
name of its own, and "gone" said in another language than English.

Pure: no I/O. Every pattern is linear; `dropped` and `note_text` cut a text to `TEXT_MAX`.
"""

from __future__ import annotations

import calendar
import functools
import json
import re
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from typing import Any, Final, Literal, NamedTuple

from server.memory.domain.decision_statement import premise_text
from server.memory.domain.graph_quality import has_file_extension
from server.memory.domain.import_keys import is_import_key
from server.memory.domain.recall import is_stop_word
from server.memory.domain.served_label import label_text
from server.memory.domain.upstream import claim_text

NameKind = Literal["word", "phrase", "exact", "path", "command"]
ReplacementChange = Literal["replaced", "set_aside"]

# not a setting: the names kept of one old text, and those read of any text
NAMES_MAX: Final = 8
NAMES_READ: Final = 24
# not a setting: the characters of a text whose names are read
TEXT_MAX: Final = 4_000

# Names in any case. None is a plain English word too (make, black, go, spark).
TOOLS: Final = frozenset(
    """airflow ansible bazel bun celery circleci clickhouse datadog django docker duckdb dynamodb
    elasticsearch eslint etcd fastapi flask gitlab grafana graphql heroku jenkins kafka kibana
    kubernetes mariadb memcached mongodb mypy mysql nginx npm opensearch pnpm postgres prometheus
    pulumi pydantic pytest rabbitmq redis redux ruff s3 snowflake sqlalchemy sqlite supabase
    terraform uv valkey vercel vite vitest webpack zookeeper""".split()
)
# Other spellings of a name of `TOOLS`.
SAME: Final = {
    "postgresql": "postgres",
    "pg": "postgres",
    "psql": "postgres",
    "k8s": "kubernetes",
    "kube": "kubernetes",
    "mongo": "mongodb",
    "rabbit": "rabbitmq",
}
_RESPELLED: Final = frozenset(SAME.values())
# Words that open an instruction. At the end of a name they belong to it: Kafka Connect.
OPENS: Final = frozenset(
    """always never must only all none both each every any some new old todo note fixme done decided
    proposed rejected use prefer run keep deploy avoid add drop adopt choose pick set put store
    send write read call pin install migrate move switch replace build ship import enable disable
    configure start stop host query cache log monitor connect create serve require test ask tell
    page ping contact email notify""".split()
)
# Words too general to name one thing. GitHub and Kubernetes each stand for many: a phrase
# that opens with one (GitHub Actions) is a name still.
GENERAL: Final = (
    OPENS
    | frozenset(
        """api apis app apps http https url urls uri json yaml yml toml xml csv html css sql ttl utc
        cpu gpu ram ssd id ids ui ux db ci cd pr prs os ide sdk cli qa dev prod staging tests readme
        changelog license main master true false null --help --version --verbose --force --all
        --quiet --debug --yes --dry-run github kubernetes""".split()
    )
    | {word.lower() for word in (*calendar.month_name, *calendar.day_name)}
)
_RUNNERS: Final = frozenset(
    """make npm pnpm yarn bun npx uv pip poetry cargo go docker kubectl helm git gh python pytest
    just""".split()
)

_TICK = re.compile(r"`([^`\n]{2,80})`")
_COMMAND_ARG = re.compile(r"[a-z][\w:.-]+", re.ASCII)
_PLAIN_WORD = re.compile(r"[A-Za-z][A-Za-z0-9]+")
_HYPHENED = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)+")
# The shapes only a name has, outside backticks too; the first to match a span takes it.
_SHAPES: Final[tuple[tuple[NameKind, re.Pattern[str]], ...]] = (
    ("exact", re.compile(r"(?<![\w-])--[a-z][\w-]{2,}", re.ASCII)),  # --no-cache
    # a/b.py, @scope/pkg
    ("path", re.compile(r"(?<![\w/@.:-])(?:@?[\w.-]+/|/)(?:[\w.-]+/)*[\w.-]*\w", re.ASCII)),
    ("path", re.compile(r"(?<![\w/@.-])\.?[\w-]+(?:\.[\w-]+)*\.[a-z]\w{0,4}(?!\w)", re.ASCII)),
    ("exact", re.compile(r"(?<![\w.@/-])[A-Za-z_]\w+(?:\.[A-Za-z_]\w+)+", re.ASCII)),  # a.b
    # REDIS_URL
    ("exact", re.compile(r"(?<!\w)[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+(?!\w)", re.ASCII)),
)
_PHRASE = re.compile(r"(?<![\w'./@-])[A-Z][A-Za-z0-9]*(?: [A-Z][A-Za-z0-9]*)+(?![\w'])", re.ASCII)
_WORD = re.compile(r"(?<![\w'])[A-Za-z][A-Za-z0-9]+(?![\w'])", re.ASCII)
_MIXED = re.compile(r"(?=.*[a-z].)(?:.+[A-Z]|[A-Z].*\d)")  # LaunchDarkly, OAuth2
# A capital after this only starts a sentence, or a part `decision_statement.memory_value`
# writes.
_LED = re.compile(
    r"(?:^|[.!?:;\n\"(\[]|[-*] |\b(?:Decided|Proposed|because|Rejected:|Realized:))\s*$"
)
_LED_REACH: Final = 40
_PERSON_BEFORE = re.compile(
    r"(?:\b(?:ask|tell|page|ping|contact|call|email|notify|cc)\s+|@)$", re.I
)
_PERSON_AFTER = re.compile(
    r"^(?:'s\b|\s+(?:team|owns?|sa(?:id|ys)|decided|approv\w+|review\w+|wants?|asked|leads?"
    r"|signs?)\b)",
    re.I,
)
_PERSON_REACH: Final = 12
PART: Final = re.compile(r"[A-Za-z0-9]+")  # as the text index splits
_RUN = re.compile(r"(?<![\w@./:+-])[\w@./:+-]*[A-Za-z0-9]", re.ASCII)
_LINE = re.compile(r"(?::\d+){1,2}$")  # the line and column after a path


class Name(NamedTuple):
    """A name an old text uses: how two texts are compared by it (`key`), as the text wrote
    it (`shown`), and what makes a plain word that name (`needs`): its capital (Poetry, REST)
    or its backticks (`status`)."""

    key: str
    shown: str
    kind: NameKind
    needs: Literal["", "cap", "tick"] = ""

    @property
    def parts(self) -> list[str]:
        """The tokens the text index holds for it; for a path, those of its last two
        segments."""
        return PART.findall("/".join(self.key.split("/")[-2:]))

    @property
    def probe(self) -> str:
        """The one token every text that uses the name holds."""
        return self.key if self.kind == "word" else max(self.parts, key=len)


def fold(word: str) -> str:
    """`word` lowercased, another spelling of a tool as the tool's name."""
    word = word.lower()
    return SAME.get(word, word)


def tokens_of(text: str) -> set[str]:
    """The tokens of `text` a `Name.probe` is looked up in: each lowercased part, and that
    part with and without a plural s as `fold` writes it."""
    found = set(PART.findall(text.lower()))
    singular = {token[:-1] for token in found if token.endswith("s")}
    return found | {fold(token) for token in found | singular}


def _opens(word: str) -> bool:
    return word.lower() in OPENS or is_stop_word(word.lower())


def _product(word: str) -> bool:
    return fold(word) in TOOLS or bool(_MIXED.match(word))


def _led(text: str, at: int) -> bool:
    return bool(_LED.search(text[max(0, at - _LED_REACH) : at]))


def _person(text: str, start: int, end: int) -> bool:
    return bool(
        _PERSON_BEFORE.search(text[max(0, start - _PERSON_REACH) : start])
        or _PERSON_AFTER.match(text[end : end + _PERSON_REACH])
    )


class _Names:
    """The names found in one text, each span of it read once and the first reading kept."""

    def __init__(self, text: str, general: frozenset[str]) -> None:
        self.text = text
        self.general = general
        self.found: dict[str, tuple[int, Name]] = {}
        self._taken = bytearray(len(text))

    def plain(self, word: str) -> bool:
        return word in GENERAL or word in self.general or is_stop_word(word)

    def add(
        self,
        kind: NameKind,
        shown: str,
        at: int,
        needs: Literal["", "cap", "tick"] = "",
        *,
        keep: bool = True,
    ) -> None:
        """Take the span of `shown`, and keep it as a name unless `keep` says not to or the
        word is too general or too short."""
        end = at + len(shown)
        if self._taken.find(1, at, end) >= 0 or len(self.found) == NAMES_READ:
            return
        self._taken[at:end] = b"\1" * len(shown)
        name = Name(fold(shown) if kind == "word" else shown.lower(), shown, kind, needs)
        short = len(name.key) < 3 and name.key not in TOOLS and needs != "tick"
        if not keep or short or self.plain(name.key) or not name.parts:
            return
        if name.key not in self.found or not needs:
            self.found[name.key] = (at, name)

    def ticked(self) -> None:
        for m in _TICK.finditer(self.text):
            shown = m[1].strip()
            at = self.text.index(shown, m.start())
            words = shown.split()
            if len(words) > 1:
                if words[0] in _RUNNERS and _COMMAND_ARG.fullmatch(words[1]):
                    self.add("command", " ".join(words[:2]), at)
            elif _PLAIN_WORD.fullmatch(shown):
                self.add("word", shown, at, "" if _product(shown) else "tick")
            elif _HYPHENED.fullmatch(shown):
                self.add("exact", shown, at)

    def shaped(self) -> None:
        for kind, pattern in _SHAPES:
            for m in pattern.finditer(self.text):
                shown = m[0]
                # One slash and no file extension (`ci/cd`) is no path.
                if kind == "path" and not (
                    shown.count("/") > 1 or shown[0] in "@/" or has_file_extension(shown.lower())
                ):
                    continue
                self.add(kind, shown, m.start())

    def phrases(self) -> None:
        """Capitalised words side by side: GitHub Actions is neither GitHub nor Actions."""
        for m in _PHRASE.finditer(self.text):
            words = list(re.finditer(r"\S+", m[0]))
            if _led(self.text, m.start()):
                while words and _opens(words[0][0]):  # Configure Sentry
                    words.pop(0)
            while words and self.plain(words[-1][0].lower()) and not _opens(words[-1][0]):
                words.pop()  # Sentry API
            product = next((i for i, word in enumerate(words) if _product(word[0])), 0)
            words = words[product:]  # Apache Kafka is Kafka
            if len(words) < 2:
                continue
            start, end = m.start() + words[0].start(), m.start() + words[-1].end()
            self.add(
                "phrase",
                self.text[start:end],
                start,
                "" if _product(words[0][0]) else "cap",
                keep=not _person(self.text, start, end),
            )

    def words(self) -> None:
        for m in _WORD.finditer(self.text):
            if self._taken.find(1, *m.span()) >= 0:
                continue
            word = m[0]
            if _product(word):
                self.add("word", word, m.start())
            elif (
                word.isupper() or (word[0].isupper() and not _led(self.text, m.start()))
            ) and not _person(self.text, *m.span()):
                self.add("word", word, m.start(), "cap")


def names(text: str, general: frozenset[str] = frozenset()) -> list[Name]:
    """The specific names of `text` in the order it writes them, at most `NAMES_READ`.
    `general` holds words that name nothing here, such as the parts of the namespace's own
    name."""
    found = _Names(text, general)
    found.ticked()
    found.shaped()
    found.phrases()
    found.words()
    return [name for _, name in sorted(found.found.values(), key=lambda held: held[0])]


_PREP = r"(?:in|on|with|to|into|from|via|through|at|by)"
_KEEP = (
    r"(?:us(?:e|es|ing)|(?:need|pass|add|install|import|export|depend|run|deploy|host)\w*"
    r"|put|set|keep|kept|rel(?:y|ies)|stor\w+|liv\w+|go|goes)"
)
_ARTICLE = r"(?:(?:the|our|a|an|any|old|its|own|self-hosted)\s+){0,2}[`\"]?$"
_THING = r"(?:server|cluster|instance|service|flag|option|variable|command|script|file|step)"
# A ban says the name is gone only at its clause's end ("never run X in CI" keeps X), and
# only without an exception.
_CLAUSE_END = (
    rf"(?![^.:;\n]*\W{{0,3}}\b(?:except|unless)\b)[`\"]?(?:\s+{_THING})?"
    r"(?:\s+n?or\s+(?:`[^`\n]+`|[\w./:@+-]+))?"
    r"(?:\s+(?:any ?more|any longer|at all|again|now|(?:in|for) new (?:code|work)))?"
    r"\s*(?:$|[.;,:!?()\n]|[-–—] |(?:because|since|now that)\b)"
)
_BAN_ENDS = re.compile(_CLAUSE_END, re.I)
# Before a name, that it is gone.
_GONE_BEFORE = re.compile(
    rf"\b(?:(?:replac|remov|retir|delet|deprecat)\w+|(?:drop|abandon|swap|decommission)\w*):?"
    rf"\s+{_ARTICLE}|"
    r"\b(?:(?:got|get|getting) rid of|instead of|rather than|in place of|without|not|no|"
    rf"(?:no longer|stop(?:ped|s)?) (?:{_KEEP}|read\w*|call\w*)(?: \w+){{0,2}}?|"
    rf"(?P<ban>(?:not|don't|doesn't|mustn't|never) {_KEEP}(?: \w+){{0,2}}?)|"
    r"(?:(?:mov|migrat|switch|chang)\w+|went|away|off|took over|takes over)(?: \w+){0,3}?"
    r" (?:from|out of|off|of)|"
    rf"used to be|formerly|previously|was):?\s+(?:{_PREP}\s+)?{_ARTICLE}",
    re.I,
)
# Before a name, that nothing goes on without it: it stays in force.
_NEEDED = re.compile(
    rf"(?:\b(?:not|never|cannot|\w+n't)\b[^.;:\n]*\b|(?:^|[.;:!?\n]\s*))without\s+{_ARTICLE}", re.I
)
# After a name, that it is gone.
_GONE_AFTER = re.compile(
    rf"^[`\"]?(?:\s+(?:{_THING}|cache|store|queue|support|client|plugin|package|library|gem))?\s*"
    r"(?:->|→|=>|\b(?:is|are|was|were|has been|have been)\s+(?:now\s+)?"
    r"(?:gone|removed|replaced|swapped|dropped|retired|deleted|deprecated|decommissioned|"
    r"obsolete|history|unused|no longer"
    rf"|not (?:used|needed)(?={_CLAUSE_END})|(?:switched|turned) off|shut down)\b"
    r"|\bno longer\b|\bany ?more\b|\bany longer\b)",
    re.I,
)
_BEFORE_REACH: Final = 60
_AFTER_REACH: Final = 120
# The clause `decision_statement.memory_value` writes for a decision's alternatives.
_REJECTED = re.compile(r"(?:^|(?<=[.!?…] ))Rejected: .*?(?=(?<=[.!?…]) Realized: |$)", re.S)


def _gone_at(text: str, start: int, end: int) -> bool:
    """Whether the words around `text[start:end]` say that what it names is gone."""
    before = text[max(0, start - _BEFORE_REACH) : start]
    after = text[end : end + _AFTER_REACH]
    said = None if _NEEDED.search(before) else _GONE_BEFORE.search(before)
    if said and (not said["ban"] or _BAN_ENDS.match(after)):
        return True
    return bool(_GONE_AFTER.match(after))


def _same_path(a: str, b: str) -> bool:
    """Whether `a` writes the path `b`: whole, or its tail while that keeps a slash."""
    a, b = (_LINE.sub("", path).removeprefix("./") for path in (a, b))
    tail = a.lstrip("/")
    return a == b or ("/" in tail and b.endswith("/" + tail))


def _shows(text: str, run: re.Match[str], name: Name, part: str) -> bool:
    """Whether `run` writes `part` as the name, not as an ordinary word."""
    ticked = text[max(0, run.start() - 1) : run.start()] == "`"
    if name.needs == "tick":
        return ticked and run[0] == part
    if ticked or (run[0] != part and re.search(r"[_.:@]", run[0])):
        return True
    if name.shown.isupper():
        return part.rstrip("s").isupper()
    return part[0].isupper() and not _led(text, run.start())


def _spelled(text: str, name: Name, any_case: bool) -> Iterator[tuple[str, bool]]:
    """`_mentions` of a command or a phrase."""
    # Each gap in the key needs at least one character. A whole phrase can
    # span the entire decision, so avoid compiling it to match itself.
    if len(text) < len(name.key):
        return
    if any_case and text == name.shown:
        yield text, False
        return
    gap = r"\s+" if name.kind == "command" else r"[\s_-]+"
    words = gap.join(map(re.escape, name.key.split()))
    pattern = rf"(?<![A-Za-z0-9]){words}(?![A-Za-z0-9]|-\w)"
    for m in re.finditer(pattern, text, re.I):
        if any_case or not name.needs or all(w[0].isupper() for w in PART.findall(m[0])):
            yield " ".join(m[0].split()), _gone_at(text, *m.span())


def _mentions(text: str, name: Name, *, any_case: bool = False) -> Iterator[tuple[str, bool]]:
    """Each place `text` uses `name`: as it writes it, and whether it says it is gone.
    `any_case` also takes a word that lacks what the name `needs`, and a longer path."""
    if name.kind in ("command", "phrase"):
        yield from _spelled(text, name, any_case)
        return
    # Rule out a missing literal before visiting every run. A word may have
    # another spelling and a path may be written by its tail.
    literal = name.kind == "exact" or (name.kind == "word" and name.key not in _RESPELLED)
    if literal and name.key not in text.lower():
        return
    for m in _RUN.finditer(text):
        low = m[0].lower()
        shown = name.shown
        if name.kind == "word":
            if literal and name.key not in low:
                continue
            part = next((p for p in PART.findall(m[0]) if _is_word(p, name.key)), "")
            if not part or (name.needs and not any_case and not _shows(text, m, name, part)):
                continue
            shown = part
        elif name.kind == "path":
            if not (_same_path(low, name.key) or (any_case and _same_path(name.key, low))):
                continue
        elif low != name.key and not low.startswith(name.key + "."):
            continue
        run = _LINE.sub("", m[0])
        # An address may hold a password, so only the name itself is shown of one.
        yield shown if re.search(".[:@]", run) else run, _gone_at(text, *m.span())


def _is_word(part: str, key: str) -> bool:
    return fold(part) == key or (part[-1] in "sS" and fold(part[:-1]) == key)


def named(text: str, name: Name) -> str:
    """How the note `text` writes `name` as in force, "" when it does not. A note that says
    once that it is gone, in any case, knows of the change, whatever else it says of it."""
    shown = next((run for run, _ in _mentions(text, name)), "")
    if shown and any(gone for _, gone in _mentions(text, name, any_case=True)):
        return ""
    return shown


def mentions(text: str, name: Name, *, any_case: bool = False) -> bool:
    """Whether `text` writes `name` at all, as in force or as gone."""
    return any(True for _ in _mentions(text, name, any_case=any_case))


def written(text: str, name: Name) -> list[str]:
    """Each way `text` itself writes `name`, which may be the tail of a path."""
    flat = " ".join(text.split()).lower()
    return [run for run, _ in _mentions(text, name) if run.lower() in flat]


def keeps(text: str, name: Name) -> bool:
    """Whether the decision `text` uses `name` as in force somewhere, in any case."""
    return any(not gone for _, gone in _mentions(text, name, any_case=True))


def _split_rejected(text: str) -> tuple[str, str]:
    """A decision's text without its realized outcome and its rejected alternatives, and
    those alternatives."""
    text = premise_text(text)
    m = _REJECTED.search(text)
    return (text[: m.start()] + text[m.end() :], m[0]) if m else (text, "")


def dropped(old: str, new: str | None, *, general: frozenset[str] = frozenset()) -> list[Name]:
    """The names of `old` no longer in force in `new`, at most `NAMES_MAX`; all of them when
    `new` is None, for a decision set aside. A name `new` only stops writing counts when
    `new` brings a specific name `old` did not have (a plain word in backticks is none):
    else a rewording that leaves out "see Grafana" would name every note about Grafana."""
    was = _split_rejected(old[:TEXT_MAX])[0]
    mine = [name for name in names(was, general) if keeps(was, name)]
    if new is None:
        return mine[:NAMES_MAX]
    now, rejected = _split_rejected(new[:TEXT_MAX])
    left = [name for name in mine if not keeps(now, name)]
    brings = any(
        name.needs != "tick" and keeps(now, name) and not keeps(was, name)
        for name in names(now, general)
    )
    if not brings:
        said = f"{now}\n{rejected}"
        left = [name for name in left if any(_mentions(said, name, any_case=True))]
    return left[:NAMES_MAX]


_ESCAPES = re.compile(r'(?:\\(?:u[0-9a-fA-F]{4}|["\\/bfnrt]))+')


def searched_text(stored: str) -> str:
    """The text of a stored value as its names are read: a string decoded. An object, a list
    and an excerpt cut short, which is no JSON any more, stay JSON text with their escapes
    decoded, so that a newline or an arrow parts two names there as it does in a string."""
    text = claim_text(stored)
    if stored[:1] in ("{", "[") or (stored[:1] == '"' and text is stored):
        # The callers cut to `TEXT_MAX`: a cut here would count an escape as six characters.
        # Each run decodes to one character or more, so none past `TEXT_MAX` runs is read.
        return _ESCAPES.sub(lambda run: json.loads(f'"{run[0]}"'), text, count=TEXT_MAX)
    return text


def note_text(stored: str, memory_key: str) -> str:
    """The text of a memory whose names count: its stored value or its excerpt
    (`searched_text`), without the alternatives a decision rejected, and its key after it as
    the excerpt has it (`excerpt.build_excerpt`)."""
    suffix = "" if is_import_key(memory_key) else f" (#{memory_key})"
    text = searched_text(stored.removesuffix(suffix))
    return _split_rejected(text[:TEXT_MAX])[0] + suffix


# What `memory.get` says of a mark, and the short form a line of several memories opens
# with. "A decision about": the new text may only have stopped naming it.
NOTE: Final = (
    "Names `{name}`. A decision about {about} was {change} on {day}: {where}. "
    "Check this note before you rely on it."
)
SHORT: Final = "names `{name}`; a decision about {about} was {change} on {day} ({where})"
_CHANGE_WORDS: Final[dict[ReplacementChange, str]] = {
    "replaced": "replaced",
    "set_aside": "set aside",
}
_NOT_IN_A_NAME = re.compile(r"[^A-Za-z0-9_@./:+-]+")
_NAME_CHARS: Final = 60
_WHERE_CHARS: Final = 120


def printed(name: str) -> str:
    """`name` as a mark serves it: a part of a name's own characters, so no stored text puts
    an instruction or a quote into a sentence of Loom's."""
    return " ".join(_NOT_IN_A_NAME.sub(" ", name).split())[:_NAME_CHARS].rstrip()


def sentence(
    form: str,
    *,
    name: str,
    about: str,
    change: ReplacementChange,
    at: datetime,
    now: datetime,
    namespace: str,
    memory_key: str,
) -> str:
    """`NOTE` or `SHORT` for one mark, its names as `printed` gives them: the day in UTC,
    with its year when that is not this year's, and the key that opens the decision."""
    at, now = at.astimezone(UTC), now.astimezone(UTC)
    day = f"{at.day} {calendar.month_name[at.month]}"
    return form.format(
        name=name,
        about=about,
        change=_CHANGE_WORDS[change],
        day=day if at.year == now.year else f"{day} {at.year}",
        where=label_text(f"{namespace}/{memory_key}", _WHERE_CHARS),
    )


def lead(hit: Any) -> str:
    """What the line of a served hit (a model or its dump) says before the memory's text: the
    `SHORT` of its newest `names_replaced`, or "" for a hit that has none."""
    served = hit.get if isinstance(hit, Mapping) else functools.partial(getattr, hit)
    marks = served("names_replaced", None)
    if not marks:
        return ""
    newest = marks[0]
    return f"{newest['text'] if isinstance(newest, Mapping) else newest.text}. "
