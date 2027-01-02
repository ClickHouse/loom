import { lazy, Suspense, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Icon } from "@clickhouse/click-ui/Icon";
import {
  canReadAgain,
  channelLabel,
  channelName,
  channelStatusWords,
  containerStateWords,
  linkCounts,
  okChannelNames,
  proposeLine,
  pullsStatusLine,
  repositoryLine,
  skippedBlocks,
  slackChannelsOf,
  slackFollowLine,
  STUCK_HINT,
  stuckLine,
  teamLine,
  type KnowledgeSourceChannel,
  type KnowledgeSourceDetail,
  type KnowledgeSourceRepositoryState,
  type SourceCaller,
} from "../../lib/knowledgeSources";
import { fmtInt, listTimeTitle, utcDay } from "../../lib/format";
import { progressText } from "../../lib/sourceColumns";
import { derivationLine, unprocessedReasons } from "../../lib/sourceDerivation";
import { boardLine, withheldLine, type KnowledgeSourceBoard } from "../../lib/sourceBoards";
import { COVERED_LABEL, coveredWords, overlapLine } from "../../lib/sourceCovering";
import { BusyButton } from "../../components/ui/BusyButton";
import { ListTime, MetaList, MetaRow, SectionHeading } from "../../components/ui";
import {
  ALL_READ,
  NOT_COUNTED_YET,
  PRIVATE_ONLY,
  UNREAD_FAILED,
  UNREAD_FAILED_NOTE,
  allRead,
  keptOutLine,
  reasonWords,
  unreadLines,
} from "../../lib/sourceUnread";
import { SlackNotice } from "../SlackNotice";
import { Containers } from "./Containers";
import { coverageControlsShown } from "./sections";
import { UnresolvedReport } from "./UnresolvedReport";
import { WaitingChannels, WaitingCount } from "./WaitingChannels";

const CheckLinkDialog = lazy(() => import("../CheckLinkDialog").then((m) => ({ default: m.CheckLinkDialog })));

/** The button that opens Check a link. */
export const CHECK_A_LINK = "Check a link";

/** When the source's first and its last complete listing ended, from its sync block. */
export const FIRST_COMPLETE = "First complete listing";
export const LAST_COMPLETE = "Last complete listing";

/** Under a Slack source's channels: what leaves Loom when Slack deletes it, and up to when
 *  Slack's deletions and edits are reflected. */
export const SLACK_DELETIONS_FOLLOWED = "Messages deleted in Slack are removed from Loom.";
export const SLACK_NOT_YET_REREAD =
  "Loom has not yet reread every channel; the time up to which deletions and edits are reflected shows here once it has.";

/** A channel's copies older than what Slack still returns, which Loom keeps. */
export function keptBeyondLine(n: number): string {
  return `${fmtInt(n)} ${n === 1 ? "copy" : "copies"} kept that Slack no longer returns`;
}

/** The copies of a channel the reader may read. */
export function copiesLine(n: number): string {
  return `${fmtInt(n)} ${n === 1 ? "copy" : "copies"} in Loom`;
}

/** The controls of a Slack source's channel list, which the dialog holds. */
export interface ChannelControls {
  /** The channel whose removal is in flight; every other button waits for it. */
  busy: string | null;
  /** An ended session offers no button until sign-in. */
  expired: boolean;
  headingId: string;
  rowRef: (id: string, el: HTMLLIElement | null) => void;
  onReadAgain: (c: KnowledgeSourceChannel) => void;
  onRemove: (c: KnowledgeSourceChannel) => void;
}

/** A slack source's access lists' state in words, once (the source's, which each channel
 *  repeats), then its channels, each with when reading started, the day it reads back to,
 *  the oldest day Slack returned, the copies kept that Slack no longer returns, the copies
 *  the reader may read, how its members were read and what its status means, then how far
 *  Loom follows Slack's deletions and edits, the propose item's patterns and counts, and
 *  the notice with the channels it reads, followed ones included. The place's
 *  administrator reads a stopped channel again, and removes a deleted one from the source. */
function SlackChannelsSection({ detail, controls }: { detail: KnowledgeSourceDetail; controls: ChannelControls }) {
  const { busy, expired, headingId, rowRef, onReadAgain, onRemove } = controls;
  const channels = slackChannelsOf(detail);
  const follow = slackFollowLine(detail.sync);
  const old = detail.sync.slack_old_reply_edits_reflected_at;
  const listing = channels.find((c) => c.listing_state)?.listing_state;
  const proposing = proposeLine(detail.propose);
  return (
    <section className="space-y-2">
      <SectionHeading label="Channels" level={4} count={channels.length} id={headingId} focusable />
      {listing && <p className="text-xs text-text-muted">{containerStateWords(listing)}</p>}
      <ul className="divide-y divide-border text-sm">
        {channels.map((c) => {
          const words = channelStatusWords(c.status, channelName(c));
          return (
            <li key={c.id} ref={(el) => rowRef(c.id, el)} tabIndex={-1} className="flex items-start gap-2 py-1.5">
              <div className="min-w-0 flex-1">
                <div className="break-words">{channelLabel(c)}</div>
                {c.read_from && (
                  <div className="text-xs text-text-muted">Reading since {listTimeTitle(c.read_from)}</div>
                )}
                {c.read_floor && <div className="text-xs text-text-muted">Reading back to {utcDay(c.read_floor)}</div>}
                {c.oldest_seen && <div className="text-xs text-text-muted">Oldest seen {utcDay(c.oldest_seen)}</div>}
                {!!c.beyond_api_window && (
                  <div className="text-xs text-text-muted">{keptBeyondLine(c.beyond_api_window)}</div>
                )}
                {c.documents != null && <div className="text-xs text-text-muted">{copiesLine(c.documents)}</div>}
                {c.acl_state && <div className="text-xs text-text-muted">{containerStateWords(c.acl_state)}</div>}
                {words && <div className="text-xs text-text-muted break-words">{words}</div>}
              </div>
              {!expired && canReadAgain(c.status) && (
                <Button
                  type="secondary"
                  htmlType="button"
                  className="shrink-0"
                  aria-label={`Read ${channelName(c)} again`}
                  disabled={busy !== null}
                  onClick={() => onReadAgain(c)}
                >
                  Read again…
                </Button>
              )}
              {!expired && c.status === "channel_not_found" && (
                <BusyButton
                  type="secondary"
                  htmlType="button"
                  className="shrink-0"
                  aria-label={`Remove ${channelName(c)} from this source`}
                  busy={busy === c.id}
                  disabled={busy !== null && busy !== c.id}
                  onClick={() => onRemove(c)}
                >
                  Remove from this source
                </BusyButton>
              )}
            </li>
          );
        })}
      </ul>
      <div className="space-y-0.5 text-xs text-text-muted">
        <p>{SLACK_DELETIONS_FOLLOWED}</p>
        {follow ? (
          <p className={follow.behind ? "text-warn" : undefined}>{follow.text}</p>
        ) : (
          <p>{SLACK_NOT_YET_REREAD}</p>
        )}
        {old && <p>Edits of replies in threads quiet for more than 7 days are reflected up to {listTimeTitle(old)}.</p>}
        {proposing && <p>{proposing}</p>}
      </div>
      <SlackNotice
        notice={detail.notice ?? ""}
        names={okChannelNames(detail.channels)}
        lead="Post this in a channel again whenever its members need it."
      />
    </section>
  );
}

/** What a source's last turn did to the links its items state: the counts, each reason
 *  the relation registry refused links for, with how many, and the machine blocks its
 *  derives ignored, one line each. The title names the turn, so a refusal that stops once
 *  its item stops changing reads as the last turn's. Nothing for an answer without the
 *  counts, or for a source the server shows none of. */
export function LinksLastPass({ detail }: { detail: KnowledgeSourceDetail }) {
  const links = linkCounts(detail);
  if (!links) return null;
  const issues = detail.sync.block_issues ?? [];
  const when = listTimeTitle(detail.sync.last_synced_at);
  return (
    <section className="space-y-2">
      <SectionHeading label={when ? `Links, last pass (${when})` : "Links, last pass"} level={4} />
      <MetaList>
        {links.counts.map(([label, n]) => (
          <MetaRow key={label} label={label}>
            {fmtInt(n)}
          </MetaRow>
        ))}
        <MetaRow label="Refused">{fmtInt(links.refused.reduce((sum, [, n]) => sum + n, 0))}</MetaRow>
      </MetaList>
      {links.refused.length > 0 && (
        <ul aria-label="Links refused, by reason" className="space-y-0.5 text-xs">
          {links.refused.map(([reason, n]) => (
            <li key={reason}>
              <span className="font-mono">{reason}</span> {fmtInt(n)}
            </li>
          ))}
        </ul>
      )}
      {issues.length > 0 && (
        <ul aria-label="Machine blocks ignored" className="space-y-0.5 text-xs">
          {issues.map((issue, i) => (
            <li key={`${i}:${issue.address}`} className="break-all">
              <span className="font-mono">{issue.block}</span> {issue.reason.replaceAll("_", " ")} in{" "}
              <span className="font-mono">{issue.address}</span>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

/** The re-derivation of the source's items after a change of its link profile: a line
 *  while a backfill runs or after a cancel, and the items it gave up on, one line per
 *  reason. Nothing while it is current with nothing given up, or for an answer without
 *  it. */
export function Derivation({ detail }: { detail: KnowledgeSourceDetail }) {
  const line = derivationLine(detail.derivation);
  const given = unprocessedReasons(detail.derivation);
  if (!line && given.length === 0) return null;
  return (
    <div className="space-y-1 text-sm">
      {line && <p>{line}</p>}
      {given.length > 0 && (
        <ul aria-label="Items not re-derived, by reason" className="space-y-0.5 text-xs">
          {given.map(([reason, n]) => (
            <li key={reason}>
              <span className="font-mono">{reason}</span> {fmtInt(n)}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

/** What a page store source's last turn left out of the copies it wrote: each block type,
 *  with how many, in name order. Nothing when it left none out. */
export function BlocksLeftOut({ detail }: { detail: KnowledgeSourceDetail }) {
  const left = skippedBlocks(detail.sync);
  if (!left.length) return null;
  const when = listTimeTitle(detail.sync.last_synced_at);
  return (
    <section className="space-y-2">
      <SectionHeading label={when ? `Blocks left out, last pass (${when})` : "Blocks left out, last pass"} level={4} />
      <ul aria-label="Blocks left out, by type" className="space-y-0.5 text-xs">
        {left.map(([type, n]) => (
          <li key={type}>
            <span className="font-mono">{type}</span> {fmtInt(n)}
          </li>
        ))}
      </ul>
    </section>
  );
}

/** The embedded parts a mirrored source's last turn left out of the copies it wrote, each
 *  standing as a placeholder line in its copy. Nothing when it left none out, or for an
 *  answer without the count. */
export function PartsLeftOut({ detail }: { detail: KnowledgeSourceDetail }) {
  const n = detail.sync.parts_left_out ?? 0;
  if (n <= 0) return null;
  const when = listTimeTitle(detail.sync.last_synced_at);
  return (
    <section className="space-y-2">
      <SectionHeading label={when ? `Parts left out, last pass (${when})` : "Parts left out, last pass"} level={4} />
      <p className="text-sm">
        {fmtInt(n)} {n === 1 ? "part" : "parts"} with their own access, such as comments not every reader of their file
        may read, shown as a placeholder line.
      </p>
    </section>
  );
}

/** What the source's last complete full listing did not read, from the inspect answer the
 *  dialog read: counts by reason in words with each id after them, then the keep-out lines
 *  and the sampled items; for a source whose every item is private, below platform admin,
 *  that only platform admins are shown it. A server that does not count it sends no
 *  `unread`, and the section is not drawn. */
function NotReadSection({ detail }: { detail: KnowledgeSourceDetail }) {
  const unread = detail.unread;
  const failed = (detail.degraded ?? []).some((note) => note.includes(UNREAD_FAILED_NOTE));
  const items = unread?.items ?? [];
  const sampled = items.filter((i) => !i.entry_id);
  return (
    <section className="space-y-2">
      <SectionHeading label="Not read" level={4} />
      {!unread ? (
        <div className="space-y-0.5 text-sm text-text-muted">
          <p>{NOT_COUNTED_YET}</p>
          {failed && <p>{UNREAD_FAILED}</p>}
        </div>
      ) : unread.private_only ? (
        <p className="text-sm text-text-muted">{PRIVATE_ONLY}</p>
      ) : allRead(unread) ? (
        <p className="text-sm text-text-muted">{ALL_READ}</p>
      ) : (
        <>
          <MetaList>
            {unreadLines(unread).map((line) => (
              <MetaRow key={line.reason} label={line.words}>
                {line.count === null ? "unknown" : fmtInt(line.count)}{" "}
                <span className="font-mono text-xs text-text-muted">{line.reason}</span>
              </MetaRow>
            ))}
          </MetaList>
          <ul className="space-y-0.5 text-sm">
            {items
              .filter((i) => i.entry_id)
              .map((i) => (
                <li key={`kept:${i.entry_id}`}>{keptOutLine(i)}</li>
              ))}
            {sampled.map((i) => (
              <li key={`${i.reason}:${i.address}`} className="break-words">
                {reasonWords(i.reason)}
                {i.rule_id && <span className="ml-1 font-mono text-xs text-text-muted">{i.rule_id}</span>}
                <span className="ml-2 font-mono text-xs">{i.address}</span>
              </li>
            ))}
          </ul>
          {unread.truncated && (
            <p className="text-xs text-text-muted">The sample leaves out some of the items not read.</p>
          )}
        </>
      )}
    </section>
  );
}

/**
 * How much of a source Loom has read: its progress line and the re-derivation of its
 * items for every reader, the health of each of its channels, projects, repositories or
 * boards for a reader shown its details, and for the place's administrator what its last full
 * listing did not read, **Check a link**, which says where Loom stands on pasted links
 * across the place's sources, the controls over what it reads (a Slack source's channels,
 * and those its follow item found that wait for their notice), what its last turn did to
 * its items' links, its unresolved references (read when that panel opens), the blocks it
 * left out of a page store's copies and the embedded parts a mirrored source's copies left
 * out. Another reader is told how many channels wait, never which.
 */
export function Coverage({
  org,
  namespace,
  detail,
  caller,
  hidden,
  channels,
  waitingAtMining = 0,
  onWaitingChanged,
}: {
  org: string;
  namespace: string;
  detail: KnowledgeSourceDetail;
  caller: SourceCaller;
  /** The source's details are withheld from this caller. */
  hidden: boolean;
  channels: ChannelControls;
  /** How many times the channels waiting for the mining notice were asked for: each ask
   *  starts the waiting list again on their page, and 0 on its first. */
  waitingAtMining?: number;
  /** Channels waiting for their notice were confirmed: the details are read again. */
  onWaitingChanged: () => void;
}) {
  const admin = coverageControlsShown(caller) && !hidden;
  const controls = admin && detail.kind === "slack";
  const notRead = admin && "unread" in detail;
  const [checking, setChecking] = useState(false);
  return (
    <div className="space-y-4">
      <MetaList>
        <MetaRow label="Progress">{progressText(detail)}</MetaRow>
        {detail.sync.first_full_at && (
          <MetaRow label={FIRST_COMPLETE}>
            <ListTime time={detail.sync.first_full_at} />
          </MetaRow>
        )}
        {detail.sync.last_full_at && (
          <MetaRow label={LAST_COMPLETE}>
            <ListTime time={detail.sync.last_full_at} />
          </MetaRow>
        )}
        {!!detail.covered && <MetaRow label={COVERED_LABEL}>{coveredWords(detail.covered)}</MetaRow>}
      </MetaList>
      {!hidden && <Containers detail={detail} />}
      <Derivation detail={detail} />
      {!hidden && <Overlaps detail={detail} />}
      {notRead && <NotReadSection detail={detail} />}
      {admin && (
        <div>
          <Button type="secondary" htmlType="button" onClick={() => setChecking(true)}>
            {CHECK_A_LINK}
          </Button>
        </div>
      )}
      {admin && checking && (
        <Suspense fallback={null}>
          <CheckLinkDialog place={{ org, namespace }} onClose={() => setChecking(false)} />
        </Suspense>
      )}
      {admin && <LinksLastPass detail={detail} />}
      <UnresolvedReport place={{ org, namespace }} sourceName={detail.name} caller={caller} />
      {admin && <BlocksLeftOut detail={detail} />}
      {admin && <PartsLeftOut detail={detail} />}
      {controls ? (
        <>
          <WaitingChannels
            // Asked for the mining group: the list starts again on its page.
            key={waitingAtMining}
            org={org}
            namespace={namespace}
            detail={detail}
            expired={channels.expired}
            focusAfterId={channels.headingId}
            atMining={waitingAtMining > 0}
            onChanged={onWaitingChanged}
          />
          <SlackChannelsSection detail={detail} controls={channels} />
        </>
      ) : (
        !hidden && <WaitingCount detail={detail} />
      )}
      {!hidden && !!detail.teams?.length && <TrackerTeams detail={detail} />}
      {!hidden && !!detail.sync.repositories?.length && <Repositories repositories={detail.sync.repositories} />}
      {!hidden && !!detail.boards?.length && <Boards boards={detail.boards} />}
    </div>
  );
}

/** The items the source and each other registration of its upstream both hold, the most
 *  first, as its last pass counted them, and why an administrator keeps it beside them.
 *  Nothing before a pass counted any and for a server that does not count them; a row
 *  that names no registration is neither listed nor counted. */
export function Overlaps({ detail }: { detail: KnowledgeSourceDetail }) {
  const overlaps = (detail.overlaps ?? []).filter((o) => o.namespace);
  const reason = detail.duplicate_reason ?? "";
  if (!overlaps.length && !reason) return null;
  return (
    <section className="space-y-2">
      <SectionHeading label="Also registered" level={4} count={overlaps.length || undefined} />
      {overlaps.length > 0 && (
        <ul aria-label="Items in common with other registrations" className="space-y-0.5 text-sm">
          {overlaps.map((o, i) => (
            <li key={`${i}:${o.namespace}/${o.name}`} className="break-words">
              {overlapLine(o)}
            </li>
          ))}
        </ul>
      )}
      {reason && <p className="text-sm break-words">Kept for: {reason}</p>}
    </section>
  );
}

/** A github source's repositories: each one's status in words, why and its copies, how
 *  the reading of its pull requests stands, and for one whose listing is stuck at a page,
 *  since when and what to do. */
function Repositories({ repositories }: { repositories: KnowledgeSourceRepositoryState[] }) {
  return (
    <section>
      <SectionHeading label="Repositories" count={repositories.length} />
      <ul className="space-y-1 text-sm">
        {repositories.map((r) => {
          const pulls = pullsStatusLine(r);
          return (
            <li key={r.repository}>
              <span className="font-medium">{r.repository}</span>: {repositoryLine(r)}
              {pulls && <p className="text-xs text-text-muted">{pulls}</p>}
              {r.stuck_since && (
                <div className="space-y-0.5 text-xs text-text-muted">
                  <p>{stuckLine(r)}</p>
                  <p>{STUCK_HINT}</p>
                </div>
              )}
            </li>
          );
        })}
      </ul>
    </section>
  );
}

/** A github source's selected boards: each one's title, how its last listing went and its
 *  items by state, and the repositories outside the installation whose items it withheld. */
function Boards({ boards }: { boards: KnowledgeSourceBoard[] }) {
  return (
    <section>
      <SectionHeading label="Boards" count={boards.length} />
      <ul className="space-y-1 text-sm">
        {boards.map((b) => {
          const withheld = withheldLine(b);
          return (
            <li key={b.board}>
              <span className="font-medium">{b.title ? `${b.title} (${b.board})` : b.board}</span>: {boardLine(b)}
              {withheld && <p className="text-xs text-text-muted">{withheld}</p>}
            </li>
          );
        })}
      </ul>
    </section>
  );
}

/** What the lock beside a private team says to a screen reader. */
export const PRIVATE_TEAM_LABEL = "Private team";

/** A tracker source's teams: each one's name and key, a lock for a private one, its status
 *  and its counts, and, to a caller the server shows a private team in full (its members
 *  and a platform admin), how its members were read, in words (`teamLine`). */
function TrackerTeams({ detail }: { detail: KnowledgeSourceDetail }) {
  const teams = detail.teams ?? [];
  return (
    <section>
      <SectionHeading label="Teams" count={detail.teams_total ?? teams.length} />
      <ul className="space-y-1 text-sm">
        {teams.map((t) => (
          <li key={t.id}>
            {t.private && (
              <span role="img" aria-label={PRIVATE_TEAM_LABEL} className="mr-1 inline-flex align-middle">
                <Icon name="lock" size="xs" color="var(--color-text-muted)" aria-hidden="true" />
              </span>
            )}
            <span className="font-medium">{t.name || t.id}</span>
            {t.key && <span className="text-text-muted"> ({t.key})</span>}: {teamLine(t)}
          </li>
        ))}
      </ul>
    </section>
  );
}
