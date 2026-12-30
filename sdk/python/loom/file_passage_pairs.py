"""Choose files for two actions only when each has independent local support."""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from itertools import combinations
from math import isclose, sqrt
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable, Set

    from loom.file_passage_links import Link, Links
    from loom.file_passage_terms import Document, Routine
    from loom.file_passages import Match


_MAX_RIVAL_SCORE = 0.8


@dataclass(frozen=True, slots=True)
class _File:
    whole: Match
    left: Match
    right: Match
    # Relative to the best score for each part of the question.
    score: float
    first: float
    second: float
    context: float

    def distinguishes(self, distinct: tuple[Set[bytes], Set[bytes]]) -> bool:
        left, right = distinct
        return not (
            self.left.code_terms.isdisjoint(left) or self.right.code_terms.isdisjoint(right)
        )


def _shortlist(
    whole: list[Match], left: list[Match], right: list[Match], context: list[Match]
) -> dict[str, _File]:
    # Keep room for an action whose vocabulary differs from the observation.
    paths = {m.path for m in (*whole[:16], *left[:4], *right[:4])}
    rows, a, b, obs = ({m.path: m for m in group} for group in (whole, left, right, context))
    if rows.keys() != a.keys() or rows.keys() != b.keys() or (obs and rows.keys() != obs.keys()):
        return {}
    return {
        p: _File(
            rows[p],
            a[p],
            b[p],
            rows[p].score / whole[0].score,
            a[p].score / left[0].score,
            b[p].score / right[0].score,
            obs[p].score / context[0].score if obs and context[0].score > 0 else 0.0,
        )
        for p in sorted(paths)
        if rows[p].score > 0
    }


def _covers(a: _File, b: _File, minimum: float) -> bool:
    return max(a.first, b.first) >= minimum and max(a.second, b.second) >= minimum


def connects_actions(
    first: tuple[Match, Match], second: tuple[Match, Match], edges: Iterable[Link]
) -> bool:
    """One call must reach the best local passage for each action on opposite sides."""

    def peak(m: Match) -> int:
        # Match.local belongs to the first window with the highest score.
        return max(m.windows, key=m.windows.__getitem__) if m.local and m.windows else -1

    peaks = (peak(first[0]), peak(second[1])), (peak(second[0]), peak(first[1]))
    return any(
        any(lo <= x < hi for lo, hi in edge.left) and any(lo <= y < hi for lo, hi in edge.right)
        for edge in edges
        for x, y in peaks
    )


def _direct(
    a: _File, b: _File, lead: _File, terms: tuple[Set[bytes], Set[bytes]], edges: tuple[Link, ...]
) -> bool | None:
    """None means a competing pair is ambiguous and must also block a fallback."""
    if min(a.score, b.score) < 0.25:
        return False
    directions: set[bool] = set()
    first: set[bytes] = set()
    second: set[bytes] = set()
    names: dict[bool, set[bytes]] = {True: set(), False: set()}
    calls = []
    for edge in edges:
        if edge.kind not in ("typed", "construct"):
            continue
        x, y = a.whole.near(edge.left), b.whole.near(edge.right)
        if edge.kind == "construct":
            source, target, local = (a, b, x) if edge.from_left else (b, a, y)
            if (
                target is lead
                and source.context >= 0.6
                and local >= 0.6
                and any(edge.terms & words for words in terms)
                and _covers(a, b, 0.5)
            ):
                return True
            continue
        if min(x, y) > 0.1:
            names[edge.from_left].add(edge.symbol)
            calls.append(edge)
        if sqrt(x * y) >= 0.6:
            directions.add(edge.from_left)
            if edge.terms & terms[0]:
                first.add(edge.symbol)
            if edge.terms & terms[1]:
                second.add(edge.symbol)
    if min(a.score, b.score) < 0.5:
        return False
    if (a is lead or b is lead) and len(directions) == 2:
        return True
    if not _covers(a, b, 0.6):
        return False
    if first and second and len(first | second) >= 2:
        return True
    # Displacing the leader requires several distinct calls in the same direction.
    supported = {direction for direction, symbols in names.items() if len(symbols) >= 3}
    if (
        a is not lead
        and b is not lead
        and min(lead.first, lead.second) < 0.25
        and max(a.context, b.context) >= 0.5
        and supported
    ):
        candidates = (e for e in calls if e.from_left in supported)
        return True if connects_actions((a.left, b.left), (a.right, b.right), candidates) else None
    return False


@dataclass(frozen=True, slots=True)
class _Partner:
    file: _File
    support: float
    gain: float
    strength: float
    edge: Link | None
    specific: bool
    grounded: bool
    competing_call: bool

    @property
    def rank(self) -> float:
        return self.support + 0.35 * min(0.4, max(0.0, self.gain))

    @property
    def symbol(self) -> bytes | None:
        return self.edge.symbol if self.edge else None

    @property
    def contender(self) -> bool:
        return self.support >= 0.5 and self.gain >= (-0.2 if self.edge else 0.0)


def _action_gain(
    current: Match,
    candidate: Match,
    leader: float,
    challenger: float,
    sites: tuple[tuple[int, int], ...],
) -> float:
    """Use the file score only where its winning code terms occur together."""
    peak = candidate.peak(sites)
    if not peak or not candidate.score:
        return -leader
    usable = candidate.score
    if current.local and not any(
        i in candidate.supported for lo, hi in sites for i in range(lo, hi)
    ):
        usable = min(peak, usable)
    # Blending equal window scores can round a tie into a tiny advantage.
    if isclose(usable, current.score, rel_tol=1e-12):
        return 0.0
    return (usable - current.score) * challenger / candidate.score


def _both_at_call(caller: _File, edge: Link, distinct: tuple[Set[bytes], Set[bytes]]) -> bool:
    """One call window must support both winning passages and distinguish the questions."""
    if not caller.distinguishes(distinct):
        return False
    sites = edge.left if edge.from_left else edge.right
    return any(
        i in caller.left.supported and i in caller.right.supported
        for lo, hi in sites
        for i in range(lo, hi)
    )


def _partner(
    lead: _File,
    other: _File,
    words: Set[bytes],
    distinct: tuple[Set[bytes], Set[bytes]],
    edges: tuple[Link, ...],
) -> _Partner:
    a, b = (lead, other) if lead.whole.path < other.whole.path else (other, lead)
    strength = 0.0
    winner = None
    specific = False
    competing_call = False
    for edge in edges:
        if edge.kind == "construct":
            continue
        x, y = a.whole.near(edge.left), b.whole.near(edge.right)
        # Either action may refer to either end of the link.
        split = max(
            a.left.near(edge.left) * b.right.near(edge.right),
            a.right.near(edge.left) * b.left.near(edge.right),
        )
        weight = edge.weight * (0.65 * sqrt(x * y) + 0.2 * sqrt(split) + 0.15 * max(x, y))
        hit = bool(edge.terms & words)
        if hit and edge.kind == "typed":
            weight *= 1.2
        if weight < (0.5 if edge.kind == "state" else 0.4):
            continue
        # A stronger state link or reverse call can also connect these files.
        if edge.kind == "typed" and (edge.b if edge.from_left else edge.a) == lead.whole.path:
            # When a single target passage covers both actions, the caller
            # needs the same support in a passage containing this call.
            if lead.left.supported.isdisjoint(lead.right.supported) or _both_at_call(
                other, edge, distinct
            ):
                competing_call = True
        if weight > strength:
            strength, winner = weight, edge
            specific = edge.kind == "state" or (edge.kind == "typed" and hit)
    # One strong link is enough. Repeated calls to the same helper add no votes.
    left, right = other.first - lead.first, other.second - lead.second
    gain = max(left, right) if winner else (left + right) / 2
    support = other.score + (0.25 if winner else 0.0)
    if winner is None:
        # Without a connection the observation is the only common ground.
        grounded = min(lead.context, other.context) > 0
    elif gain <= 0:
        grounded = True
    else:
        sites = tuple(
            span
            for edge in edges
            if edge.symbol == winner.symbol and edge.from_left == winner.from_left
            for span in (edge.left if other is a else edge.right)
        )
        grounded = (left > 0 and other.left.near(sites) > 0) or (
            right > 0 and other.right.near(sites) > 0
        )
        # An unrelated passage can win the whole-file comparison for a generic
        # helper. Compare only support at the link if it drops winning terms.
        if grounded and not specific:
            gain = max(
                _action_gain(lead.left, other.left, lead.first, other.first, sites),
                _action_gain(lead.right, other.right, lead.second, other.second, sites),
            )
            grounded = gain > 0
    return _Partner(other, support, gain, strength, winner, specific, grounded, competing_call)


def _ambiguous_caller(lead: _File, best: _Partner, others: list[_Partner], links: Links) -> bool:
    edge = best.edge
    target = lead.whole.path
    if not edge or best.specific or (edge.b if edge.from_left else edge.a) != target:
        return False
    if not competing_caller(edge, (p.file.whole.path for p in others), links):
        return False
    a, b = (best.file, lead) if edge.from_left else (lead, best.file)
    return not connects_actions((a.left, b.left), (a.right, b.right), (edge,))


def competing_caller(edge: Link, others: Iterable[str], links: Links) -> bool:
    """Does another candidate call this declaration at the same range?"""
    target = edge.b if edge.from_left else edge.a
    # Another client's strongest link can hide its call to this same helper.
    site = edge.right if edge.from_left else edge.left
    for path in others:
        if path in {edge.a, edge.b}:
            continue
        pair = (path, target) if path < target else (target, path)
        for call in links.get(pair, ()):
            if (
                call.kind in ("typed", "named")
                and call.symbol == edge.symbol
                and call.from_left == (path < target)
                and (call.right if call.from_left else call.left) == site
            ):
                return True
    return False


def _ambiguous_recipient(
    best: _Partner, others: list[_Partner], links: Links, action: Set[bytes]
) -> bool:
    """The same passage can call one helper to store a value and another to send it."""
    edge = best.edge
    if not edge or edge.kind != "typed":
        return False
    caller = edge.a if edge.from_left else edge.b
    start, end = (edge.left if edge.from_left else edge.right)[0]
    for rival in others:
        path = rival.file.whole.path
        pair = (caller, path) if caller < path else (path, caller)
        for call in links.get(pair, ()):
            if call.kind == "typed" and call.from_left == (caller < path):
                lo, hi = (call.left if call.from_left else call.right)[0]
                if max(lo, start) < min(hi, end) and not (edge.terms - call.terms) & action:
                    return True
    return False


def _in_code(doc: Document, term: bytes) -> bool:
    return any(doc.layout.code[i] == 1 for i in doc.positions.get(term, ()))


def _other_action(routine: Routine, start: int, words: Set[bytes]) -> bool:
    # Passing the subject alone does not identify what happens to it.
    inputs: set[bytes] = set()
    writes: set[bytes] = set()
    for word, section, kind in routine.action_uses:
        if word not in words or not start <= section <= start + 1:
            continue
        if kind == "call":
            return True
        if kind == "input":
            inputs.add(word)
        else:
            writes.add(word)
    return bool(inputs and writes and len(inputs | writes) >= 2)


@dataclass(frozen=True, slots=True)
class Evidence:
    """Terms for the observation and actions, with postings to check a disputed call."""

    docs: tuple[Document, ...]
    words: Set[bytes]
    observation: Set[bytes] = frozenset()
    roles: tuple[tuple[bytes, bytes], ...] = ()

    def _together(self, doc: Document, whole: Match, first: Set[bytes], second: Set[bytes]) -> bool:
        """Require the observation and both actions in one active passage."""
        joint = whole.code_terms
        if not joint & self.observation or not doc.routines:
            return False
        # Even an exact action name can come from an import or declaration.
        for word, role in self.roles:
            if word not in first | second or role in self.words:
                continue
            if any(_in_code(d, word) for d in self.docs if d is not doc):
                continue
            other = joint & (second if word in first else first)
            if any(
                any(doc.active[i : i + 2])
                and ((role, i) in routine.role_calls or (role, i + 1) in routine.role_calls)
                and _other_action(routine, i, other)
                for routine in doc.routines
                for i in whole.supported
            ):
                return True
        return False

    def unlinked(
        self,
        lead: _File,
        other: _File,
        rivals: list[_Partner],
        distinct: tuple[Set[bytes], Set[bytes]],
    ) -> tuple[str, ...] | None:
        """None keeps a pair when the report leader can explain a separate action."""
        if (
            not lead.whole.local
            or min(other.first, other.second) < 1
            or max(lead.first, lead.second) == 1
        ):
            return None
        first = (other.left.code_terms & distinct[0]) - self.observation
        second = (other.right.code_terms & distinct[1]) - self.observation
        if not first or not second:
            return None
        docs = {d.path: d for d in self.docs}
        if lead.whole.path not in docs or other.whole.path not in docs:
            return None
        # A weaker passage can still contribute a different action.
        asked = (distinct[0] | distinct[1]) - self.observation
        seen = {w for w in asked if _in_code(docs[lead.whole.path], w)}
        if seen - (first | second) or (seen & first and seen & second):
            return None
        if (
            not _MAX_RIVAL_SCORE < other.score < 1
            or any(
                p.file.score > _MAX_RIVAL_SCORE
                or max(p.file.first, p.file.second) == 1
                or self.supports_both(p.file, distinct)
                for p in rivals
            )
            or not self._together(docs[other.whole.path], other.whole, first, second)
        ):
            return ()
        return (other.whole.path,)

    def supports_both(self, lead: _File, distinct: tuple[Set[bytes], Set[bytes]]) -> bool:
        # A large caller can mention each action in a different, unrelated routine.
        first = (lead.left.code_terms & distinct[0]) - self.observation
        second = (lead.right.code_terms & distinct[1]) - self.observation
        if not first or not second:
            return False
        # The report can match a definition while both actions occur together
        # further down. Keep that passage if it shares an action with the report.
        joint = lead.whole.code_terms
        if not joint & (first | second):
            return False
        return bool(
            (joint & first and joint & second) or lead.left.supported & lead.right.supported
        )

    def supports_pair(
        self, lead: _File, best: _Partner, distinct: tuple[Set[bytes], Set[bytes]]
    ) -> bool:
        if best.edge:
            if best.gain > 0:
                return True
            if self.supports_both(lead, distinct):
                # A weaker passage can still contain the action at the call site.
                doc = next((d for d in self.docs if d.path == best.file.whole.path), None)
                asked = (distinct[0] | distinct[1]) - self.observation
                return doc is None or any(_in_code(doc, word) for word in asked)
            if best.edge.kind == "state":
                return True
        # A typed call can name one action without explaining the other.
        for words, first, second in (
            (distinct[0], lead.left, best.file.left),
            (distinct[1], lead.right, best.file.right),
        ):
            if best.edge and best.edge.kind == "typed" and best.edge.terms & words:
                continue
            a, b = words & first.code_terms, words & second.code_terms
            if a and b:
                continue
            match = a or b
            if not match or (not best.edge and match <= self.observation):
                return False
        return True

    def covered(self, caller: str, sites: set[int], target: _File) -> bool:
        doc = next((d for d in self.docs if d.path == caller), None)
        if not doc or not sites:
            return False
        # A file's highest-scoring passage can hide a different action at
        # the call itself. Look for it even if the other words match elsewhere.
        covered = target.whole.code_terms | target.left.code_terms | target.right.code_terms
        for term in self.words - covered:
            for position in doc.positions.get(term, ()):
                if doc.layout.code[position] == 1:
                    section = bisect_right(doc.layout.ends, position)
                    if section in sites or section - 1 in sites:
                        return False
        return True


def _caller_matches_elsewhere(
    lead: _File,
    best: _Partner,
    others: list[_Partner],
    links: Links,
    distinct: tuple[Set[bytes], Set[bytes]],
    evidence: Evidence | None,
) -> bool:
    """The target covers both actions and the caller's best evidence misses every link."""
    edge = best.edge
    if (
        not evidence
        or lead.context != 1
        or isclose(lead.context, best.file.context)
        or best.grounded
        or best.gain >= 0
        or not edge
        or edge.kind != "typed"
        or (edge.b if edge.from_left else edge.a) != lead.whole.path
        or any(p.contender for p in others)
        or not lead.distinguishes(distinct)
        or lead.left.supported.isdisjoint(lead.right.supported)
    ):
        return False
    definition = edge.right if edge.from_left else edge.left
    if not any(i in lead.whole.supported for lo, hi in definition for i in range(lo, hi)):
        return False
    # Check the caller's side of every connection, including reverse calls.
    matches = (best.file.whole, best.file.left, best.file.right)
    sites = {
        i
        for link in links[edge.a, edge.b]
        for lo, hi in (link.left if edge.from_left else link.right)
        for i in range(lo, hi)
    }
    return all(m.supported and sites.isdisjoint(m.supported) for m in matches) and evidence.covered(
        best.file.whole.path, sites, lead
    )


def _choose(
    lead: _File,
    partners: list[_Partner],
    close: bool,
    weak: bool,
    observed: bool,
    links: Links,
    distinct: tuple[Set[bytes], Set[bytes]],
    recipient_action: Set[bytes] | None,
    evidence: Evidence | None,
) -> tuple[str, ...]:
    ranked = sorted(partners, key=lambda p: -p.rank)
    if ranked:
        best = ranked[0]
        linked = best.symbol is not None
        # Close clients of the same helper do not identify a unique partner.
        shared = linked and any(
            best.rank - p.rank <= 0.05 and p.symbol == best.symbol for p in ranked[1:]
        )
        if (
            not shared
            and best.contender
            and not _caller_matches_elsewhere(lead, best, ranked[1:], links, distinct, evidence)
        ):
            if not best.grounded or (not linked and best.gain == 0):
                return ()
            if len(ranked) > 1 and (
                best.rank == ranked[1].rank or not linked and best.rank - ranked[1].rank < 0.02
            ):
                return ()
            if (close and weak) or (not observed and best.strength < 0.6):
                return ()
            # A nearby caller may only repeat the symptom. Require a win on
            # an action, a witnessed role or a call near both passage peaks.
            stronger = best.gain > 0 and max(best.file.first, best.file.second) == 1
            if not stronger and not best.specific and best.strength < 2 / 3:
                return ()
            if _ambiguous_caller(lead, best, ranked[1:], links):
                return ()
            if recipient_action is not None and _ambiguous_recipient(
                best, ranked[1:], links, recipient_action
            ):
                return ()
            if not linked and evidence:
                single = evidence.unlinked(lead, best.file, ranked[1:], distinct)
                if single is not None:
                    return single
            if evidence and not evidence.supports_pair(lead, best, distinct):
                return ()
            return lead.whole.path, best.file.whole.path
    if (
        observed
        and not close
        and all(p.file.score <= _MAX_RIVAL_SCORE for p in ranked)
        and lead.whole.local >= 2
        and min(lead.first, lead.second) >= 0.4
        and min(lead.left.local, lead.right.local) > 0
    ):
        # One word per question cannot distinguish a helper from a caller
        # that also explains the observation.
        if lead.left.local == lead.right.local == 1 and any(
            p.file.context > 0 and p.competing_call for p in ranked
        ):
            return ()
        if evidence is not None and not evidence.supports_both(lead, distinct):
            return ()
        return (lead.whole.path,)
    return ()


def select(
    whole: list[Match],
    left: list[Match],
    right: list[Match],
    context: list[Match],
    terms: tuple[Set[bytes], Set[bytes]],
    links: Links,
    *,
    recipient_action: Set[bytes] | None = None,
    evidence: Evidence | None = None,
) -> tuple[str, ...]:
    """Return an empty tuple when either action lacks evidence or the files are ambiguous."""
    if len(whole) < 2 or whole[0].score < 2.5 or not left or not right:
        return ()
    distinct = terms[0] - terms[1], terms[1] - terms[0]
    if not all(distinct) or min(left[0].score, right[0].score) <= 0:
        return ()
    files = _shortlist(whole, left, right, context)
    if not files:
        return ()
    lead = files[whole[0].path]
    chosen: tuple[str, ...] = ()
    for x, y in combinations(files, 2):
        edges = links.get((x, y))
        if not edges:
            continue
        decision = _direct(files[x], files[y], lead, distinct, edges)
        if decision is None:
            return ()
        if decision:
            if chosen:
                return ()
            chosen = (x, y) if files[x].score >= files[y].score else (y, x)
    direct = bool(chosen)
    if not chosen:
        words = terms[0] | terms[1]
        partners = []
        for path, row in files.items():
            if row is not lead:
                lo, hi = sorted((lead.whole.path, path))
                partners.append(_partner(lead, row, words, distinct, links.get((lo, hi), ())))
        chosen = _choose(
            lead,
            partners,
            whole[1].score >= 0.9 * whole[0].score,
            min(left[0].score, right[0].score) < 0.5,
            bool(context and context[0].score > 0),
            links,
            distinct,
            recipient_action,
            evidence,
        )
    if not chosen:
        return ()
    selected = [files[p].whole for p in chosen]
    # Grammar tables and lookup keys may be literals. Require an independent
    # call between the two files and a body match at the other end.
    if not all(m.local for m in selected) and not (
        direct
        and any(m.local for m in selected)
        and all(m.local or m.literals >= 2 for m in selected)
    ):
        return ()
    # A strong match to the observation alone may completely ignore the other action.
    a, b = files[chosen[0]], files[chosen[-1]]
    if not _covers(a, b, 0.2) or max(a.first, a.second, b.first, b.second) < 0.5:
        return ()
    return chosen
