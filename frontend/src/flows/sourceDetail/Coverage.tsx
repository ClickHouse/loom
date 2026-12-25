import { lazy, Suspense, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import {
  canReadAgain,
  channelLabel,
  channelName,
  channelStatusWords,
  okChannelNames,
  slackChannelsOf,
  slackFollowLine,
  type KnowledgeSourceChannel,
  type KnowledgeSourceDetail,
  type SourceCaller,
} from "../../lib/knowledgeSources";
import { fmtInt, listTimeTitle, utcDay } from "../../lib/format";
import { progressWords } from "../../lib/sourceColumns";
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
import { coverageControlsShown } from "./sections";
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

/** A slack source's channels, each with when reading started, the day it reads back to,
 *  the oldest day Slack returned, the copies kept that Slack no longer returns and what its
 *  status means, then how far Loom follows Slack's deletions and edits, and the notice with
 *  the channels it reads, followed ones included. The place's administrator reads a
 *  stopped channel again, and removes a deleted one from the source. */
function SlackChannelsSection({ detail, controls }: { detail: KnowledgeSourceDetail; controls: ChannelControls }) {
  const { busy, expired, headingId, rowRef, onReadAgain, onRemove } = controls;
  const channels = slackChannelsOf(detail);
  const follow = slackFollowLine(detail.sync);
  const old = detail.sync.slack_old_reply_edits_reflected_at;
  return (
    <section className="space-y-2">
      <SectionHeading label="Channels" level={4} count={channels.length} id={headingId} focusable />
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
      </div>
      <SlackNotice
        notice={detail.notice ?? ""}
        names={okChannelNames(detail.channels)}
        lead="Post this in a channel again whenever its members need it."
      />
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
 * How much of a source Loom has read: its progress line for every reader, and for the
 * place's administrator what its last full listing did not read, **Check a link**, which
 * says where Loom stands on pasted links across the place's sources, and the controls over
 * what it reads (a Slack source's channels, and those its follow item found that wait for
 * their notice). Another reader is told how many channels wait, never which.
 */
export function Coverage({
  org,
  namespace,
  detail,
  caller,
  hidden,
  channels,
  onWaitingChanged,
}: {
  org: string;
  namespace: string;
  detail: KnowledgeSourceDetail;
  caller: SourceCaller;
  /** The source's details are withheld from this caller. */
  hidden: boolean;
  channels: ChannelControls;
  /** Channels waiting for their notice were confirmed: the details are read again. */
  onWaitingChanged: () => void;
}) {
  const controls = coverageControlsShown(caller) && detail.kind === "slack" && !hidden;
  const notRead = coverageControlsShown(caller) && !hidden && "unread" in detail;
  const checksLinks = coverageControlsShown(caller) && !hidden;
  const [checking, setChecking] = useState(false);
  return (
    <div className="space-y-4">
      <MetaList>
        <MetaRow label="Progress">{progressWords(detail.progress)}</MetaRow>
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
      </MetaList>
      {notRead && <NotReadSection detail={detail} />}
      {checksLinks && (
        <div>
          <Button type="secondary" htmlType="button" onClick={() => setChecking(true)}>
            {CHECK_A_LINK}
          </Button>
        </div>
      )}
      {checksLinks && checking && (
        <Suspense fallback={null}>
          <CheckLinkDialog place={{ org, namespace }} onClose={() => setChecking(false)} />
        </Suspense>
      )}
      {controls ? (
        <>
          <WaitingChannels
            org={org}
            namespace={namespace}
            detail={detail}
            expired={channels.expired}
            focusAfterId={channels.headingId}
            onChanged={onWaitingChanged}
          />
          <SlackChannelsSection detail={detail} controls={channels} />
        </>
      ) : (
        !hidden && <WaitingCount detail={detail} />
      )}
    </div>
  );
}
