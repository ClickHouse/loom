// Request publication: a person whose memory was kept for them, and who cannot publish it,
// asks the people who could to publish it to a target. The drawer shows the memory's requests
// from the dry runs it sends on open (`PublicationStatus`); the dialog picks the target, the
// memory's own first when it is kept in a target's shadow, then the namespaces the person reads,
// or a typed name, and each pick reads who could publish it there before the request is sent.
import { useEffect, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Select } from "@clickhouse/click-ui/Select";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  noPublisher,
  publicationRequest,
  type PublicationRequest,
  type PublishRequestAnswer,
} from "../api/publication";
import { toast } from "./Toast";
import { Alert, Loading } from "./ui";
import { BusyButton } from "./ui/BusyButton";
import { Modal, ModalFooter } from "./ui/Modal";
import { humanizeError } from "../lib/errorWords";
import { andList, fmtInt, shortDay } from "../lib/format";
import { REQUEST_PUBLICATION } from "../lib/labelWords";

export const WITHDRAWN_LINE = "The memory changed after the request, so Loom withdrew it.";
export const TYPED = "Another namespace";
export const TYPED_LABEL = "Namespace to publish to";
/** The people a line names: the first `NAMED_MAX`, then how many more. */
const NAMED_MAX = 5;
export const people = (names: readonly string[]): string =>
  names.length > NAMED_MAX
    ? `${names.slice(0, NAMED_MAX).join(", ")} and ${fmtInt(names.length - NAMED_MAX)} more`
    : andList(names);
export const waitingLine = (names: readonly string[], since: string) =>
  `Waiting for ${people(names)} since ${shortDay(since)}.`;
export const declinedLine = (at: string | null) => `Declined on ${shortDay(at)}.`;
export const publishedLine = (target: string, at: string | null) => `Published to ${target} on ${shortDay(at)}.`;
export const whoCanLine = (names: readonly string[]) => `Who can publish it: ${people(names)}.`;
/** A request to another target than the memory's own, which its line names. */
export const elsewhereLine = (request: PublicationRequest, holders: readonly string[] = request.holders): string => {
  const { line } = requestLines(request, holders);
  if (request.state === "open" && !holders.length) return `${line} ${noPublisherLine(request.target)}`;
  return line && request.state !== "published" ? `To ${request.target}: ${line}` : line;
};
export const noPublisherLine = (target: string) => `No one can publish this to ${target}.`;

/** Whether two lists name the same people; the server stores a request's names lower-cased. */
const samePeople = (a: readonly string[], b: readonly string[]): boolean => {
  const named = new Set(b.map((n) => n.toLowerCase()));
  const now = new Set(a.map((n) => n.toLowerCase()));
  return now.size === named.size && [...now].every((n) => named.has(n));
};

/** What the drawer says of a request, and whether it offers to request again: an open request
 *  only once the people who could publish it now (`holders`) are not those it names, as a
 *  request sent again then asks them anew. */
export function requestLines(
  request: PublicationRequest | null,
  holders: readonly string[],
): { line: string; offer: boolean } {
  if (request === null) return { line: holders.length ? whoCanLine(holders) : "", offer: true };
  switch (request.state) {
    case "open": {
      const eligible = new Set(holders.map((name) => name.toLowerCase()));
      const waiting = request.holders.filter((name) => eligible.has(name.toLowerCase()));
      const since = waiting.length
        ? waitingLine(waiting, request.opened_at)
        : `Open since ${shortDay(request.opened_at)}.`;
      return {
        line:
          !waiting.length && holders.length
            ? `${since} The original reviewers can no longer publish. Request publication again to ask ${people(holders)}.`
            : since,
        offer: holders.length > 0 && !samePeople(holders, request.holders),
      };
    }
    case "declined":
      return { line: declinedLine(request.closed_at), offer: true };
    case "published":
      return { line: publishedLine(request.target, request.closed_at), offer: false };
    case "withdrawn":
      return { line: WITHDRAWN_LINE, offer: true };
    default:
      return { line: "", offer: true };
  }
}

/** The drawer's lines for a memory kept for the caller that the caller cannot publish, under
 *  the line that says it is kept (`KeptShare`): a dry run on open of the memory's own `target`,
 *  with beside it one naming no target, whose open or last request to any target is shown too
 *  when it names another one (a request the dialog sent there); for a memory kept in a personal
 *  collection (`target` null), which has none of its own, that second dry run alone, which names
 *  who could publish it to its open request's target. Request publication… is offered where the
 *  own target's request allows another. A change of reviewers on a request elsewhere
 *  reopens the dialog at that destination. */
export function PublicationStatus({
  org,
  memoryId,
  target,
  onRequest,
}: {
  org: string;
  memoryId: string;
  target: string | null;
  onRequest: (target?: string) => void;
}) {
  const [answer, setAnswer] = useState<PublishRequestAnswer | null>(null);
  const [none, setNone] = useState(false);
  const [error, setError] = useState<unknown>(null);
  // The memory's request to another target than its own, read beside the own target's.
  const [elsewhere, setElsewhere] = useState<PublishRequestAnswer | null>(null);
  const [otherFailed, setOtherFailed] = useState(false);
  // After a decision the default read may switch to a different open request.
  const [refresh, setRefresh] = useState<{ destination: string | null }>({ destination: null });
  useEffect(() => {
    const stop = new AbortController();
    setAnswer(null);
    setNone(false);
    setError(null);
    setElsewhere(null);
    setOtherFailed(false);
    publicationRequest(org, memoryId, target ?? refresh.destination, true, stop.signal).then(
      (a) => !stop.signal.aborted && setAnswer(a),
      (e: unknown) => !stop.signal.aborted && (target && noPublisher(e) ? setNone(true) : setError(e)),
    );
    if (target)
      publicationRequest(org, memoryId, refresh.destination, true, stop.signal).then(
        (a) => !stop.signal.aborted && a.request?.target !== target && setElsewhere(a),
        () => !stop.signal.aborted && setOtherFailed(true),
      );
    return () => stop.abort();
  }, [org, memoryId, target, refresh]);

  const changedTarget =
    elsewhere?.request?.state === "open" &&
    elsewhere.holders.length > 0 &&
    !samePeople(elsewhere.holders, elsewhere.request.holders)
      ? elsewhere.request.target
      : null;
  const update = changedTarget && (
    <Button type="secondary" htmlType="button" onClick={() => onRequest(changedTarget)}>
      Update request for {changedTarget}…
    </Button>
  );
  const other = elsewhere?.request && elsewhereLine(elsewhere.request, elsewhere.holders);
  const open = answer?.request?.state === "open" || elsewhere?.request?.state === "open";
  const retryOther = otherFailed && (
    <Alert role="alert" state="danger" text="Could not check requests to other namespaces." />
  );
  const destination = (target ? elsewhere : answer)?.request?.target ?? refresh.destination;
  const check = (open || otherFailed || error !== null) && (
    <Button type="secondary" htmlType="button" onClick={() => setRefresh({ destination })}>
      Check request status
    </Button>
  );
  if (error !== null)
    return (
      <section className="space-y-1 text-sm" aria-label="Publication">
        <Alert role="alert" state="danger" text={humanizeError(error, { read: true })} />
        {check}
      </section>
    );
  if (none && target)
    return (
      <section className="space-y-1 text-sm" aria-label="Publication">
        <p className="m-0 text-text-muted">{noPublisherLine(target)}</p>
        {other && <p className="m-0 text-text-muted">{other}</p>}
        {update}
        {retryOther}
        {check}
      </section>
    );
  if (answer === null) return <Loading layout="inline" label="Loading publication status" />;
  if (!answer.found) return null;
  const { line, offer } = requestLines(answer.request, answer.holders);
  // Without a target only an open request checks who could publish it now.
  const checked = target ?? (answer.request?.state === "open" ? answer.request.target : null);
  const unavailable = checked && !answer.holders.length && answer.request?.state !== "published";
  return (
    <section className="space-y-1 text-sm" aria-label="Publication">
      {line && <p className="m-0 text-text-muted">{line}</p>}
      {unavailable && <p className="m-0 text-text-muted">{noPublisherLine(checked)}</p>}
      {other && <p className="m-0 text-text-muted">{other}</p>}
      {update}
      {retryOther}
      {check}
      {offer && !unavailable && (
        <Button
          type="secondary"
          htmlType="button"
          onClick={() => onRequest(answer.request?.state === "open" ? answer.request.target : undefined)}
        >
          {REQUEST_PUBLICATION}
        </Button>
      )}
    </section>
  );
}

export function RequestPublicationDialog({
  org,
  memoryId,
  memoryKey,
  targets,
  initialTarget,
  ownFirst,
  onClose,
  onDone,
}: {
  org: string;
  memoryId: string;
  memoryKey: string;
  /** The targets offered (`publicationTargets`), the memory's own first when it has one. */
  targets: readonly string[];
  initialTarget?: string;
  /** The first target is the memory's own, picked when the dialog opens; a memory kept in a
   *  personal collection has none, and nothing is picked. */
  ownFirst: boolean;
  onClose: () => void;
  /** The request is open: the drawer reads it again. */
  onDone: () => void;
}) {
  const initial = initialTarget ?? (ownFirst ? targets[0] : undefined);
  const typedTarget = initial && !targets.includes(initial) ? initial : "";
  const [picked, setPicked] = useState(typedTarget ? TYPED : (initial ?? ""));
  const [typed, setTyped] = useState(typedTarget);
  const [answer, setAnswer] = useState<PublishRequestAnswer | null>(null);
  const [none, setNone] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  const target = (picked === TYPED ? typed : picked).trim();

  useEffect(() => {
    setAnswer(null);
    setNone(false);
    setError(null);
    if (!target) return;
    const stop = new AbortController();
    const wait = setTimeout(
      () =>
        publicationRequest(org, memoryId, target, true, stop.signal).then(
          (a) => !stop.signal.aborted && setAnswer(a),
          (e: unknown) => !stop.signal.aborted && (noPublisher(e) ? setNone(true) : setError(e)),
        ),
      picked === TYPED ? 400 : 0,
    );
    return () => {
      clearTimeout(wait);
      stop.abort();
    };
  }, [org, memoryId, target, picked]);

  const pending = answer?.request?.state === "open" && samePeople(answer.holders, answer.request.holders);
  const canSend = !!target && !pending && !none && answer?.found && answer.holders.length > 0;
  const send = async () => {
    if (!canSend || busy) return;
    setBusy(true);
    setError(null);
    try {
      const sent = await publicationRequest(org, memoryId, target, false);
      if (!sent.found) {
        setAnswer(sent);
        return;
      }
      toast(
        sent.requested
          ? `Asked to publish ${memoryKey} to ${target}`
          : `A request to publish ${memoryKey} to ${target} is already open`,
      );
      onDone();
      onClose();
    } catch (e) {
      if (noPublisher(e)) setNone(true);
      else setError(e);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      open
      onOpenChange={(open) => !open && !busy && onClose()}
      title="Request publication"
      className="w-full max-w-[560px]"
    >
      <div className="space-y-4">
        <p className="m-0 text-sm">
          This memory is private because some readers may not have access to its sources. Choose a namespace to see who
          can review the sources and publish the memory there.
        </p>
        <Select
          label="Publish to"
          value={picked}
          disabled={busy}
          onSelect={(v) => setPicked(v)}
          placeholder="Pick a namespace"
          className="w-80"
        >
          {targets.map((t) => (
            <Select.Item key={t} value={t}>
              {t}
            </Select.Item>
          ))}
          <Select.Item value={TYPED}>{TYPED}</Select.Item>
        </Select>
        {picked === TYPED && (
          <TextField
            id="publish-request-target"
            disabled={busy}
            label={TYPED_LABEL}
            value={typed}
            onChange={setTyped}
          />
        )}
        {error !== null && <Alert role="alert" state="danger" text={humanizeError(error, { read: true })} />}
        {target && (none || (answer?.found && !answer.holders.length)) && (
          <p className="m-0 text-sm">{noPublisherLine(target)}</p>
        )}
        {answer && !answer.found && <p className="m-0 text-sm">This memory is no longer available for publication.</p>}
        {!none && target && answer === null && error === null && <Loading layout="inline" label="Loading publishers" />}
        {pending && !none && (
          <p className="m-0 text-sm">A request to publish this memory to {target} is already open.</p>
        )}
        {!none && answer?.found && answer.holders.length > 0 && (
          <p className="m-0 text-sm">{whoCanLine(answer.holders)}</p>
        )}
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={onClose} disabled={busy}>
          Cancel
        </Button>
        <BusyButton type="primary" htmlType="button" busy={busy} disabled={!canSend} onClick={() => void send()}>
          Request publication
        </BusyButton>
      </ModalFooter>
    </Modal>
  );
}
