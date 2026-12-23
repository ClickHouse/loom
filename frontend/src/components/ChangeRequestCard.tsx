import { useMemo, useState } from "react";
import { Link } from "@clickhouse/click-ui/Link";
import { getMemoryById } from "../api";
import {
  type ChangeRequest,
  type ChangeSuggestion,
  type CurrentMemory,
  decideChangeRequest,
  movedTo,
} from "../api/changeRequests";
import { parseChTime } from "../lib/chTime";
import { ApiError, isPublicationPending } from "../lib/errors";
import { asSentence, refusalLine, toastCommitted } from "../lib/errorWords";
import { formatValue } from "../lib/format";
import { useMounted } from "../lib/hooks";
import { useIdentity, useStore } from "../lib/state";
import { dayOf, writerName } from "../lib/upstream";
import { wordDiff, type WordRun } from "../lib/wordDiff";
import { AgentBadge } from "./AgentBadge";
import { confirmAction } from "./ConfirmDialog";
import { RevealedText } from "./docs/RevealedText";
import { toast } from "./Toast";
import { BusyButton } from "./ui/BusyButton";
import { ListTime } from "./ui/ListTime";

export const ACCEPTED = "Accepted. The earlier text is in the memory's history.";
export const REJECTED = "Rejected.";
export const NOT_WAITING = "This change no longer waits: it was decided, or the memory already changed that way.";
export const MOVED = "The memory changed. Nothing was written.";
export const GONE = "This memory is no longer here.";
export const WITHHELD = "This memory is sensitive: its text, and what agents wrote about it, are not shown here.";
export const PERSON_DECIDES = "A person who may edit the memory decides.";
export const REJECT_CONFIRM = {
  title: "Reject this change?",
  message: "An agent that asks for the same change again is told that a person rejected it.",
  confirmLabel: "Reject",
  danger: true,
};

/** What an agent asks for, where the card shows no new text. */
const ASKS: Record<string, string> = {
  text: "change the text of this memory",
  delete: "delete this memory",
  retire: "retire this memory",
  move: "move this memory",
  unpin: "unpin this memory",
  reject: "reject this memory",
  unverify: "remove the verification of this memory",
  lower: "lower the confidence of this memory",
  expire: "let this memory expire sooner",
};

/** A change with no new text to show, as a sentence. */
export function askSentence({ action, reason }: Pick<ChangeSuggestion, "action" | "reason">): string {
  // A newer server may name an action this build has no words for.
  const ask = `An agent asks to ${ASKS[action] ?? "change this memory"}`;
  return asSentence(reason ? `${ask}: ${reason}` : ask);
}

/** The words before the agent and the time of the last ask. */
export function askedWords({ asked, agents, asked_agent }: ChangeSuggestion): string {
  const times = asked > 1 ? `asked ${asked} times by ${agents} agent${agents === 1 ? "" : "s"}, last` : "asked";
  return asked_agent ? `${times} by` : times;
}

/** Who changed the memory after a change to it was suggested; "" when nobody did. */
export function changedLine({ changed_by, changed_at }: Pick<CurrentMemory, "changed_by" | "changed_at">): string {
  if (!changed_at) return "";
  return `Changed${changed_by ? ` by ${writerName(changed_by)}` : ""} on ${dayOf(changed_at)}, after this was suggested`;
}

const millis = (time?: string | null) => parseChTime(time)?.getTime() ?? 0;

/** The id of a card's heading, which takes the focus when the card before it is decided. */
export const cardHeadingId = (memoryId: string) => `change-request-${memoryId}`;

/** What a press that changed nothing left on the card, until the list is read again. */
interface Left {
  card: ChangeRequest;
  line: string;
  /** The memory as the refused decision found it. */
  current?: CurrentMemory;
}

/**
 * One memory and what agents ask a person to change on it, newest first. A new text stands
 * beside the text now, with the changed words marked. A change with no new text, and every
 * change of a sensitive memory, whose texts are withheld, is a sentence: the person makes it
 * on the memory itself. A decision is bound to the version shown: one that finds a newer
 * version writes nothing, and the card shows that version. `busy` holds every button while
 * the list reads or a decision runs.
 */
export function ChangeRequestCard({
  card,
  busy,
  onBusy,
  onDecided,
}: {
  card: ChangeRequest;
  busy: boolean;
  onBusy: (busy: boolean) => void;
  /** The change left the queue: the list is read again. */
  onDecided: (fingerprint: string) => void;
}) {
  const { org, namespace } = useIdentity();
  const inspect = useStore((s) => s.inspect);
  const mounted = useMounted();
  const [held, setLeft] = useState<Left | null>(null);
  const left = held?.card === card ? held : null;
  const current = left?.current ?? card.current;
  const key = card.memory_key;

  const open = async () => {
    const say = (line: string) => mounted.current && setLeft({ card, line, current: left?.current });
    try {
      // The drawer reads by key: the row's own identity tells it from a namesake.
      const row = await getMemoryById(org, card.memory_id, { omit_high_value: true });
      if (!mounted.current) return;
      if (!row.found || row.namespace !== namespace) say(GONE);
      else inspect(row.memory_key, { agent: row.agent, userId: row.user_id, sessionId: row.session_id });
    } catch (e) {
      say(refusalLine(e));
    }
  };

  const decide = async (s: ChangeSuggestion, decision: "accept" | "reject") => {
    if (decision === "reject" && !(await confirmAction(REJECT_CONFIRM))) return;
    onBusy(true);
    setLeft(left && { ...left, line: "" });
    try {
      const { decided } = await decideChangeRequest(
        { org, namespace },
        { memory_id: card.memory_id, fingerprint: s.fingerprint, decision, if_version: current.version_text },
      );
      if (!decided) toast(NOT_WAITING, "info");
      else toast(decision === "accept" ? ACCEPTED : REJECTED);
    } catch (e) {
      if (!isPublicationPending(e)) {
        const newer = movedTo(e);
        const gone = e instanceof ApiError && e.code === "RESOURCE_NOT_FOUND";
        const line = newer ? MOVED : gone ? GONE : refusalLine(e);
        setLeft({ card, line, current: newer ?? left?.current });
        return onBusy(false);
      }
      toastCommitted(e);
    }
    onDecided(s.fingerprint);
  };

  const button = (text: string, name: string, onClick: () => void) => (
    <BusyButton type="secondary" htmlType="button" busy={busy} aria-label={name} onClick={onClick}>
      {text}
    </BusyButton>
  );

  const headingId = cardHeadingId(card.memory_id);
  return (
    <section aria-labelledby={headingId} className="space-y-3 rounded-md border border-border p-3">
      <h3 id={headingId} tabIndex={-1} className="m-0 text-sm font-normal">
        <Link
          component="button"
          type="button"
          size="sm"
          weight="mono"
          className="break-all text-left"
          onClick={() => void open()}
        >
          {key}
        </Link>
      </h3>
      {left?.line && (
        <p role="alert" className="m-0 text-sm text-danger">
          {left.line}
        </p>
      )}
      {current.withheld && <p className="m-0 text-sm text-text-muted">{WITHHELD}</p>}
      <ol className="m-0 list-none space-y-4 p-0">
        {card.suggestions.map((s, i) => {
          const isText = s.action === "text" && !current.withheld;
          const reason = current.withheld ? "" : (s.reason ?? "");
          // A newer version can hold the same text, last changed before the ask.
          const newer = left?.current;
          const changed = changedLine(newer && millis(newer.changed_at) > millis(s.asked_at) ? newer : s);
          const which = card.suggestions.length > 1 ? ` change ${i + 1}` : "";
          return (
            <li key={s.fingerprint} className="space-y-2 text-sm">
              <div className="flex flex-wrap items-center gap-1.5 text-text-muted">
                <span>{askedWords(s)}</span>
                {s.asked_agent && <AgentBadge agent={s.asked_agent} />}
                <ListTime time={s.asked_at} />
              </div>
              {(!isText || reason) && (
                <p className="m-0 [overflow-wrap:anywhere]">
                  <RevealedText text={isText ? reason : askSentence({ action: s.action, reason })} />
                </p>
              )}
              {changed && <p className="m-0">{changed}</p>}
              {isText && <TwoTexts current={current} suggested={formatValue(s.value)} />}
              {card.may_decide && (
                <div className="flex flex-wrap gap-2">
                  {isText
                    ? button("Accept", `Accept${which} for ${key}`, () => void decide(s, "accept"))
                    : button("Open memory", `Open memory ${key}`, () => void open())}
                  {button("Reject", `Reject${which} for ${key}`, () => void decide(s, "reject"))}
                </div>
              )}
            </li>
          );
        })}
      </ol>
      {!!card.more_suggestions && (
        <p className="m-0 text-sm text-text-muted">{card.more_suggestions} more, listed once these are decided.</p>
      )}
      {!card.may_decide && <p className="m-0 text-sm text-text-muted">{PERSON_DECIDES}</p>}
    </section>
  );
}

/** The text now and the suggested one side by side, the words that differ marked. */
function TwoTexts({ current, suggested }: { current: CurrentMemory; suggested: string }) {
  const now = formatValue(current.value);
  const diff = useMemo(() => wordDiff(now, suggested), [now, suggested]);
  return (
    <div className="grid gap-3 md:grid-cols-2">
      <OneText label="Current text" mark="removed" runs={diff?.before ?? [{ changed: false, text: now }]} />
      <OneText label="Suggested text" mark="added" runs={diff?.after ?? [{ changed: false, text: suggested }]} />
    </div>
  );
}

function OneText({ label, mark, runs }: { label: string; mark: "removed" | "added"; runs: WordRun[] }) {
  const Mark = mark === "removed" ? "del" : "ins";
  const look = mark === "removed" ? "bg-danger/15 text-danger line-through" : "bg-success/15 text-success underline";
  return (
    <div className="min-w-0 space-y-1">
      <p className="section-label m-0">{label}</p>
      {/* biome-ignore lint/a11y/useSemanticElements: the named box of a text, not form controls */}
      <div
        role="group"
        aria-label={label}
        // biome-ignore lint/a11y/noNoninteractiveTabindex: a long text scrolls in this box, which holds no control, and the keyboard scrolls it only once it has focus
        tabIndex={0}
        className="diff-lines max-h-[70vh] overflow-auto whitespace-pre-wrap rounded-sm bg-surface-2 px-3 py-2 [overflow-wrap:anywhere]"
      >
        {runs.map((run, i) =>
          run.changed ? (
            <Mark key={i} className={look}>
              <span className="sr-only">{mark}: </span>
              <RevealedText text={run.text} />
            </Mark>
          ) : (
            <RevealedText key={i} text={run.text} />
          ),
        )}
      </div>
    </div>
  );
}
