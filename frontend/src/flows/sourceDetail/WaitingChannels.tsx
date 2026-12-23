import { lazy, Suspense, useEffect, useId, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { fmtInt, listTimeTitle } from "../../lib/format";
import {
  CHANNEL_PAGE,
  channelLabel,
  confirmable,
  MINING_GROUP,
  MINING_WAIT_NOTE,
  miningPending,
  OFFER_NOTE,
  offeredChannel,
  SETTLE_UNMINED,
  SETTLE_UNOFFERED,
  SETTLE_WITHOUT_READING,
  WAITING_HEADING,
  waitingChannels,
  waitingCountLine,
  type KnowledgeSourceChannel,
  type KnowledgeSourceDetail,
} from "../../lib/knowledgeSources";
import { SectionHeading } from "../../components/ui";

const ConfirmChannelsDialog = lazy(() =>
  import("../ConfirmChannelsDialog").then((m) => ({ default: m.ConfirmChannelsDialog })),
);

/** The element id of the waiting list's group of channels waiting for the mining notice,
 *  which the mining switch's answer focuses: a source's details show one waiting list. */
export const MINING_GROUP_ID = "waiting-mining-notice";
/** The other group's heading, shown beside the mining group. */
export const UNREAD_GROUP = "Not read yet";

/** How many waiting channels are chosen. */
export function selectedLine(n: number): string {
  return `${fmtInt(n)} selected`;
}

/** A confirmed offer's line: the step left before it is read. */
export function awaitingLine(c: Pick<KnowledgeSourceChannel, "hint">): string {
  return c.hint ? `Confirmed; ${c.hint}` : "Confirmed; add the app to the channel";
}

/**
 * A Slack source's channels its follow item found that wait for their notice, those its
 * propose item offered, and the read channels waiting for the notice that names decision
 * mining (a group of their own, last), for the place's administrator: each with its id
 * and since when it waits or was offered, a checkbox each, in pages of CHANNEL_PAGE, with
 * Select all over every page, how many are chosen and Confirm…, which opens the notice
 * and the statement. A confirmed offer is listed with the step left and no checkbox. How
 * to settle a channel without reading it, or without mining it, is said under the
 * heading, for followed channels, for offers and for channels waiting for the mining
 * notice, each when the list holds one. The dialog outlives the list: a run that
 * confirmed every channel shows its outcome until Done.
 */
export function WaitingChannels({
  org,
  namespace,
  detail,
  expired,
  focusAfterId,
  atMining = false,
  onChanged,
}: {
  org: string;
  namespace: string;
  detail: KnowledgeSourceDetail;
  /** An ended session offers no Confirm… until sign-in. */
  expired: boolean;
  /** The element that takes the focus when the dialog closes and the list is gone. */
  focusAfterId: string;
  /** Opened from the mining switch's answer: the list starts on the page that holds the
   *  first channel waiting for the mining notice, which the details focus. */
  atMining?: boolean;
  /** The server confirmed channels: the details are read again. */
  onChanged: () => void;
}) {
  const headingId = useId();
  const opener = useRef<HTMLButtonElement>(null);
  // The channels not read yet, then those waiting for the mining notice, which are read.
  const sorted = waitingChannels(detail);
  const unread = sorted.filter((c) => !miningPending(c));
  const unmined = sorted.filter(miningPending);
  const waiting = [...unread, ...unmined];
  // The rows a confirmation takes: all but the confirmed offers waiting for the app.
  const choosable = waiting.filter(confirmable);
  // How to settle a channel without reading it goes by who found it: the follow item's
  // way, the propose item's, or both for a list that holds both; a channel waiting for the
  // mining notice is settled without mining it.
  const lead =
    unread.length === 0
      ? []
      : [
          unmined.length
            ? "Nothing of a channel not read yet is read until you post the source's notice in it and confirm it."
            : "Nothing of these channels is read until you post the source's notice in each and confirm it.",
        ];
  const settle = [
    ...lead,
    ...(unread.every(offeredChannel) ? [] : [SETTLE_WITHOUT_READING]),
    ...(unread.some(offeredChannel) ? [OFFER_NOTE, SETTLE_UNOFFERED] : []),
    ...(unmined.length ? [MINING_WAIT_NOTE, SETTLE_UNMINED] : []),
  ];
  // The mining group follows every channel not read yet, so it may start past page one.
  const [page, setPage] = useState(() => (atMining && unmined.length ? Math.floor(unread.length / CHANNEL_PAGE) : 0));
  const [chosen, setChosen] = useState<ReadonlySet<string>>(new Set());
  const [confirming, setConfirming] = useState(false);
  const pages = Math.max(1, Math.ceil(waiting.length / CHANNEL_PAGE));
  // A reload that leaves fewer channels keeps the page in range, and the choice to what
  // still waits.
  const ids = choosable.map((c) => c.id).join(" ");
  useEffect(() => {
    const still = new Set(ids.split(" "));
    setChosen((was) => new Set([...was].filter((id) => still.has(id))));
  }, [ids]);
  useEffect(() => {
    if (page >= pages) setPage(pages - 1);
  }, [page, pages]);
  const listed = waiting.slice(page * CHANNEL_PAGE, (page + 1) * CHANNEL_PAGE);
  // The page's rows in their groups, labelled while the list holds channels of both.
  const groups = [
    {
      label: unmined.length && unread.length ? UNREAD_GROUP : "",
      id: "",
      rows: listed.filter((c) => !miningPending(c)),
    },
    { label: MINING_GROUP, id: MINING_GROUP_ID, rows: listed.filter(miningPending) },
  ].filter((g) => g.rows.length > 0);
  const all = chosen.size === choosable.length;
  const toggle = (id: string) =>
    setChosen((was) => {
      const next = new Set(was);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  // Confirm… takes the focus back while it can be pressed. Once its channels are confirmed
  // it is disabled, or gone with the list, and a heading takes it.
  const focusBack = () => {
    const back = opener.current;
    const target =
      back && !back.disabled ? back : (document.getElementById(headingId) ?? document.getElementById(focusAfterId));
    target?.focus();
  };
  // The section and the dialog keep their places, so the dialog keeps its run when the
  // section leaves with the last waiting channel.
  return (
    <>
      {waiting.length > 0 && (
        <section aria-labelledby={headingId} className="space-y-2">
          <SectionHeading label={WAITING_HEADING} level={4} count={waiting.length} id={headingId} focusable />
          <p className="text-xs text-text-muted">{settle.join(" ")}</p>
          {choosable.length > 0 && (
            <div className="flex flex-wrap items-center gap-3 text-sm">
              <Checkbox
                label={`Select all (${fmtInt(choosable.length)})`}
                checked={all ? true : chosen.size > 0 ? "indeterminate" : false}
                onCheckedChange={() => setChosen(all ? new Set() : new Set(choosable.map((c) => c.id)))}
              />
              <span role="status" className="text-xs text-text-muted">
                {selectedLine(chosen.size)}
              </span>
            </div>
          )}
          {groups.map((g) => (
            <div key={g.label}>
              {g.label && (
                <h5 id={g.id || undefined} tabIndex={g.id ? -1 : undefined} className="text-xs font-medium">
                  {g.label}
                </h5>
              )}
              <ul className="divide-y divide-border text-sm">
                {g.rows.map((c) => (
                  <li key={c.id} className="py-1.5">
                    {confirmable(c) ? (
                      <Checkbox
                        label={channelLabel(c)}
                        checked={chosen.has(c.id)}
                        onCheckedChange={() => toggle(c.id)}
                      />
                    ) : (
                      <div className="break-words">{channelLabel(c)}</div>
                    )}
                    <div className={`${confirmable(c) ? "pl-6 " : ""}text-xs text-text-muted`}>{rowNote(c)}</div>
                  </li>
                ))}
              </ul>
            </div>
          ))}
          {pages > 1 && (
            <nav aria-label="Pages of waiting channels" className="flex items-center gap-2 text-xs">
              <Button type="secondary" htmlType="button" disabled={page === 0} onClick={() => setPage((p) => p - 1)}>
                Previous
              </Button>
              <span>
                Page {page + 1} of {pages}
              </span>
              <Button
                type="secondary"
                htmlType="button"
                disabled={page >= pages - 1}
                onClick={() => setPage((p) => p + 1)}
              >
                Next
              </Button>
            </nav>
          )}
          {!expired && choosable.length > 0 && (
            <Button
              ref={opener}
              type="primary"
              htmlType="button"
              disabled={chosen.size === 0}
              onClick={() => setConfirming(true)}
            >
              Confirm…
            </Button>
          )}
        </section>
      )}
      {confirming && (
        <Suspense fallback={null}>
          <ConfirmChannelsDialog
            org={org}
            namespace={namespace}
            source={detail.name}
            notice={detail.notice ?? ""}
            days={detail.backfill_days ?? 0}
            channels={choosable.filter((c) => chosen.has(c.id))}
            onChanged={onChanged}
            onClose={() => setConfirming(false)}
            onCloseAutoFocus={(e) => {
              e.preventDefault();
              focusBack();
            }}
          />
        </Suspense>
      )}
    </>
  );
}

/** Under a waiting channel: since when it waits for its notice or the mining notice, since
 *  when it was offered, or, confirmed, the step left. */
function rowNote(c: KnowledgeSourceChannel): string {
  if (c.follow === "awaiting_member") return awaitingLine(c);
  if (c.follow === "proposed") return c.proposed_since ? `Proposed since ${listTimeTitle(c.proposed_since)}` : "";
  return c.pending_since ? `Waiting since ${listTimeTitle(c.pending_since)}` : "";
}

/** What a reader below the place's administrator is shown of the waiting channels: their
 *  count alone, never a channel's name. It counts the channels not read yet, as the
 *  follow item's count does: one waiting for the mining notice is read. */
export function WaitingCount({ detail }: { detail: KnowledgeSourceDetail }) {
  const n = detail.follow?.pending ?? waitingChannels(detail).filter((c) => !miningPending(c)).length;
  if (detail.kind !== "slack" || n === 0) return null;
  return <p className="text-xs text-text-muted">{waitingCountLine(n)}</p>;
}
