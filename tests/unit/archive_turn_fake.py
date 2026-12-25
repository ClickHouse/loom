"""An archive import leg's view of a sync turn (`archive_leg.ArchiveTurn`) held in process
memory, for leg tests that need no chat turn.

`ArchiveTurnFake` admits every channel `skips` does not name, answers each channel's live
status from `live` (`not_held` by default) and its read floor from `floors` (`FLOOR` by
default), and holds the stored copies in `copies` (address -> the import job of the copy,
'' for a live one), each address as the source stores it: with `suffix` appended.
`room_left` is how many documents the source takes and `org_room_left` how many the org's
documents limit takes (None: no bound); each write takes one of both.
The pass gives `leg_s` of leg time, and `stop_after` spends it at that many member
boundaries of each leg; `lost` raises from every boundary, as a turn's own error does. The
judge keeps every message unless `verdicts` answers the item's address, and `pause` makes
it raise `ArchivePaused`. It records the items judged, the users seeded, the turns asked
for (`refused` makes each request raise, as a busy sources lease does) and whether the
turn left work for the next one.

An import's `write` reads `copies` as the real write reads the address's head: this job's
copy answers `written` with no second write, another job's `already_imported`, a live one
`exists_live`. `refuse` answers an address with a refusal instead, and `fail_after` raises
from the write after that many writes in all, as a killed process stops. Each write it
tries spends one of `left` (None: no allowance), which `stopping` then answers; `writes`
records each write's address and job id in order.

An undo's removals come out of `documents`, the documents store the test shares with
its jobs (`FakeJobs.copies`): `retire` removes a live copy at the revision it was read
at, and answers False for one rewritten or removed since, as a delete's conflict does.
Each removal tried spends one of `left` as a write does, and `fail_after` raises from it
once that many were tried in all; `retired` records each one's address and revision.
`on_hold` holds the addresses a legal hold covers, and live sync rewrites each address of
`rewrites` just before its removal, after the undo's page read it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

from server.knowledge.domain.slack_archive import (
    ArchiveItem,
    ArchivePaused,
    ArchiveUser,
    Full,
    Judged,
    SkipReason,
    WriteOutcome,
)
from server.knowledge.domain.sources import KnowledgeSource
from tests.unit.archive_jobs_fake import FakeCopy
from tests.unit.slack_fake import TEAM

FLOOR = datetime(2026, 9, 1, tzinfo=UTC)  # after every message the tests' exports hold


@dataclass
class ArchiveTurnFake:
    src: KnowledgeSource
    team_id: str = TEAM
    skips: dict[str, SkipReason] = field(default_factory=dict)
    live: dict[str, str] = field(default_factory=dict)
    floors: dict[str, datetime] = field(default_factory=dict)
    copies: dict[str, str] = field(default_factory=dict)
    suffix: str = ""
    room_left: int | None = None
    org_room_left: int | None = None
    leg_s: float = 300.0
    stop_after: int | None = None
    lost: Exception | None = None
    verdicts: dict[str, Judged] = field(default_factory=dict)
    pause: str = ""
    judged: list[ArchiveItem] = field(default_factory=list)
    seeded: dict[str, ArchiveUser] = field(default_factory=dict)
    asked: int = 0
    refused: Exception | None = None
    continues: bool = False
    legs: int = 0  # legs started
    ended: int = 0  # legs that charged the pass
    boundaries: int = 0  # member boundaries of the running leg
    refuse: dict[str, WriteOutcome] = field(default_factory=dict)
    fail_after: int | None = None
    left: int | None = None
    writes: list[tuple[str, str]] = field(default_factory=list)
    documents: dict[str, FakeCopy] = field(default_factory=dict)
    held_uris: set[str] = field(default_factory=set)
    rewrites: set[str] = field(default_factory=set)
    removed_at: datetime = FLOOR
    retired: list[tuple[str, int]] = field(default_factory=list)

    def admission(self, channel_id: str) -> SkipReason | None:
        return self.skips.get(channel_id)

    def live_status(self, channel_id: str) -> str:
        return self.live.get(channel_id, "not_held")

    def floor(self, channel_id: str) -> datetime:
        return self.floors.get(channel_id, FLOOR)

    def uri(self, address: str) -> str:
        return address + self.suffix

    def held(self, uri: str) -> tuple[Literal["", "live", "imported"], str]:
        job = self.copies.get(uri)
        if job is None:
            return "", ""
        return ("imported", job) if job else ("live", "")

    async def full(self, planned: int) -> Full | None:
        if self.room_left is not None and planned >= self.room_left:
            return "source_full"
        if self.org_room_left is not None and planned >= self.org_room_left:
            return "org_full"
        return None

    def start_leg(self) -> bool:
        if self.leg_s <= 0:
            return False
        self.legs += 1
        self.boundaries = 0
        return True

    def end_leg(self) -> None:
        self.ended += 1

    def stopping(self) -> bool:
        if self.lost is not None:
            raise self.lost
        self.boundaries += 1
        if self.left is not None and self.left <= 0:
            return True
        return self.stop_after is not None and self.boundaries >= self.stop_after

    def seed_users(self, users: Mapping[str, ArchiveUser]) -> None:
        self.seeded.update(users)

    async def judge(self, channel_id: str, item: ArchiveItem) -> Judged:
        self.judged.append(item)
        if self.pause:
            raise ArchivePaused(self.pause)
        found = self.verdicts.get(item.uri)
        return found if found is not None else Judged(None, kept=item.messages)

    async def write(
        self, channel_id: str, item: ArchiveItem, judged: Judged, *, job_id: str
    ) -> WriteOutcome:
        held = self.copies.get(item.uri)
        if held is not None:
            if held == job_id:
                return "written"
            return "already_imported" if held else "exists_live"
        if self.fail_after is not None and len(self.writes) >= self.fail_after:
            raise RuntimeError("the process stopped")
        if self.left is not None:
            self.left -= 1
        if refused := self.refuse.get(item.uri):
            return refused
        if self.org_room_left is not None:
            self.org_room_left -= 1
        self.writes.append((item.uri, job_id))
        self.copies[item.uri] = job_id
        if self.room_left is not None:
            self.room_left -= 1
        return "written"

    def on_hold(self, uri: str) -> bool:
        return uri in self.held_uris

    def spend_removal(self) -> bool:
        if self.left is None:
            return True
        if self.left <= 0:
            return False
        self.left -= 1
        return True

    async def retire(self, uri: str, *, revision: int) -> bool:
        if self.fail_after is not None and len(self.retired) >= self.fail_after:
            raise RuntimeError("the process stopped")
        self.retired.append((uri, revision))
        if uri in self.rewrites and uri in self.documents:
            self.documents[uri] = FakeCopy("", self.documents[uri].revision + 1)
        found = self.documents.get(uri)
        if found is None or found.removed_at is not None or found.revision != revision:
            return False
        found.removed_at = self.removed_at
        return True

    async def request_turn(self) -> None:
        self.asked += 1
        if self.refused is not None:
            raise self.refused

    def progressed(self) -> None:
        self.continues = True


__all__ = ["FLOOR", "ArchiveTurnFake"]
