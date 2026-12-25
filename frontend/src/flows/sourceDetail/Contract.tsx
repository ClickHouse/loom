import { useRef, useState } from "react";
import { readSourceCard, type ContractView, type ModeAdvice, type WordView } from "../../api/catalog";
import { inspectKnowledgeSource, requestQualification } from "../../api/knowledgeSources";
import { ModeAdvicePanel } from "../../components/ModeAdvicePanel";
import { UnreadLine } from "../../components/ReadFailure";
import { MetaList, MetaRow } from "../../components/ui";
import { wordRows } from "../../lib/catalogCard";
import { humanizeError } from "../../lib/errorWords";
import { listTimeTitle } from "../../lib/format";
import { useAbortableEffect, useMounted, useVisiblePoll } from "../../lib/hooks";
import type { KnowledgeSourceDetail, KnowledgeSourceTableContract } from "../../lib/knowledgeSources";
import { NotAppliedError, requireApplied } from "../../lib/notApplied";
import { isOpAbsent } from "../../lib/opAbsent";
import {
  linkPatternLine,
  QUALIFY_POLL_MS,
  QUALIFY_WAIT_MS,
  qualificationLine,
  qualifyFinished,
  revisionQualified,
} from "../../lib/sourceContract";
import { DeletionAction, ModeChoices } from "./ContractControls";
import { type Refusal, type Wait, WaitControls, WordsTable } from "./ContractParts";
import { Revision } from "./ContractRevision";

/** What the Contract section says for a server that sends no contract. */
export const CONTRACT_ABSENT = "This server does not report a source contract yet.";
/** What it says when the server could not read the source's card. */
export const CONTRACT_UNREAD = "The contract could not be read: its card did not answer. Open the source again later.";
export const ADVICE_UNREAD = "Mode advice could not be read.";
export const NATIVE_PROVEN = "Proven by the release's conformance run.";

const ADVICE_FIELDS = ["mode_advice"] as const;

type Advice = { kind: "none" } | { kind: "error"; error: unknown } | { kind: "ready"; advice: ModeAdvice };

const KIND_WORDS: Record<string, string> = { table: "Table", push: "Push" };
const ACCESS_WORDS: Record<string, string> = { namespace: "namespace", per_document: "per document" };
const DELETION_WORDS: Record<string, string> = {
  column: "marked rows",
  snapshot: "snapshot",
  listing: "complete listing",
};

/** The contract line: "Table contract 1 · Access: per document · Deletion: snapshot". A
 *  value this dashboard has no words for is shown as the server wrote it. */
function contractLine(c: KnowledgeSourceTableContract): string {
  const kind = KIND_WORDS[c.kind] ?? c.kind;
  const access = ACCESS_WORDS[c.access] ?? c.access;
  const deletion = DELETION_WORDS[c.deletion_mode] ?? c.deletion_mode;
  return `${kind} contract ${c.contract} · Access: ${access} · Deletion: ${deletion}`;
}

/** The line under it when the last turn's checks failed: the check and what it found, which
 *  the server answers a namespace admin alone. */
function failedLine(c: KnowledgeSourceTableContract): string {
  if (!c.kit_check) return "Contract check failed";
  return c.kit_detail
    ? `Contract check failed: ${c.kit_check} — ${c.kit_detail}`
    : `Contract check failed: ${c.kit_check}`;
}

/** "3 proven, 1 not proven": what a report proved of the words claimed. */
function countsLine(words: Record<string, WordView>): string {
  const { claimed } = wordRows(words);
  const proven = claimed.filter((row) => row.view.proven).length;
  return `${proven} proven, ${claimed.length - proven} not proven`;
}

/** A source's contract, for the place's administrator: a table or push source's contract
 *  line and whether its last turn's checks passed, its words, link pattern, terms,
 *  credential mode, each data set's mode with the admin's choice, the deletion action, the
 *  last qualification with Qualify, and the revision of its spec that waits for approval.
 *  Below it, the card's mode advice. A change hands the details back to the dialog
 *  (`onChanged`), which reads the source and the list again. */
export function Contract({
  org,
  namespace,
  name,
  detail,
  rolling,
  headingId,
  onChanged,
  onReread,
}: {
  org: string;
  namespace: string;
  name: string;
  /** The dialog's read of the source (`knowledge.source.inspect`). */
  detail: KnowledgeSourceDetail;
  /** Whether the source's mode is its rolling window (`isRolling`). */
  rolling: boolean;
  /** The section's heading, which stays when the advice leaves. */
  headingId: string;
  /** The server took a change: the dialog reads the source again and tells the list. */
  onChanged: () => void;
  /** Read the source again, with no change to tell. */
  onReread: () => void;
}) {
  const scope = { org, namespace };
  const mounted = useMounted();
  const [read, setRead] = useState<Advice>({ kind: "none" });
  // Bumped by an applied move: the advice is read again.
  const [nonce, setNonce] = useState(0);
  useAbortableEffect(
    async (signal, live) => {
      try {
        const card = await readSourceCard(scope, name, ADVICE_FIELDS, { signal });
        if (live()) setRead(card?.mode_advice ? { kind: "ready", advice: card.mode_advice } : { kind: "none" });
      } catch (e) {
        if (live()) setRead(isOpAbsent(e) ? { kind: "none" } : { kind: "error", error: e });
      }
    },
    [org, namespace, name, nonce],
  );

  // A wait's newest read of the source, shown until the dialog's next read replaces
  // `detail`: `from` is the read it is newer than.
  const [polled, setPolled] = useState<{ from: KnowledgeSourceDetail; detail: KnowledgeSourceDetail } | null>(null);
  const shown = polled?.from === detail ? polled.detail : detail;
  const contract = shown.contract;

  const [wait, setWait] = useState<Wait | null>(null);
  const [refusal, setRefusal] = useState<Refusal | null>(null);
  // The latest thing a wait or an approval says, in the section's live region.
  const [said, setSaid] = useState("");
  const before = useRef<ContractView | null>(null);
  const started = useRef(0);
  const reading = useRef(false);

  const landed = (digest: string, next: ContractView | null | undefined) =>
    digest ? revisionQualified(before.current, next, digest) : qualifyFinished(before.current, next);

  /** Read the source once; a landed report ends the wait. A failed read waits for the next
   *  tick. `timed`: past QUALIFY_WAIT_MS without a report, the wait turns slow. */
  const check = async (digest: string, timed: boolean) => {
    if (reading.current) return;
    reading.current = true;
    try {
      const next = await inspectKnowledgeSource(scope, name);
      if (!mounted.current) return;
      if (landed(digest, next.contract)) {
        const words = digest ? next.contract?.revision?.words : next.contract?.words;
        setPolled({ from: detail, detail: next });
        setWait({ digest, phase: "done" });
        setSaid(`Qualification finished: ${countsLine(words ?? {})}.`);
        onChanged();
        return;
      }
    } catch {
      // Retried at the next tick, or by Read the report again.
    } finally {
      reading.current = false;
    }
    if (mounted.current && timed && Date.now() - started.current > QUALIFY_WAIT_MS) setWait({ digest, phase: "slow" });
  };

  useVisiblePoll(
    () => {
      if (wait?.phase === "waiting") void check(wait.digest, true);
    },
    QUALIFY_POLL_MS,
    wait?.phase === "waiting",
  );

  /** Wait for the report of `digest` ("" for the source's own spec), whose request is
   *  recorded. */
  const follow = (digest: string) => {
    before.current = shown.contract ?? null;
    started.current = Date.now();
    setRefusal(null);
    setWait({ digest, phase: "waiting" });
    setSaid("Qualification requested.");
  };

  /** Ask for a qualification of `digest` ("" for the source's own spec), then wait. */
  const qualify = async (digest: string) => {
    setWait({ digest, phase: "asking" });
    setRefusal(null);
    setSaid("");
    try {
      const out = await requestQualification(scope, name, digest);
      requireApplied("knowledge.source.sync_now", out, digest ? ["qualify", "profile_digest"] : ["qualify"]);
    } catch (e) {
      if (!mounted.current) return;
      setWait(null);
      setRefusal({ digest, words: humanizeError(e), notApplied: e instanceof NotAppliedError });
      return;
    }
    if (mounted.current) follow(digest);
  };

  const busy = wait?.phase === "asking" || wait?.phase === "waiting";
  return (
    <div className="space-y-3">
      <p role="status" className="m-0 min-h-5 text-sm">
        {said}
      </p>
      {shown.table_contract && (
        <div className="flex flex-col gap-1 text-sm">
          <p>{contractLine(shown.table_contract)}</p>
          {shown.table_contract.kit_passed === false && (
            <p className="text-danger">{failedLine(shown.table_contract)}</p>
          )}
        </div>
      )}
      {contract === undefined && <p className="text-sm text-text-muted">{CONTRACT_ABSENT}</p>}
      {contract === null && <p className="text-sm text-text-muted">{CONTRACT_UNREAD}</p>}
      {contract && (
        <>
          <WordsTable caption="Capability words" words={contract.words} />
          <MetaList>
            {contract.link_pattern && (
              <MetaRow label="Link pattern">
                <code className="font-mono">{contract.link_pattern.pattern}</code>{" "}
                {linkPatternLine(contract.link_pattern)}
              </MetaRow>
            )}
            <MetaRow label="Terms">{termsLine(contract)}</MetaRow>
            <MetaRow label="Credential">{contract.credential_mode || "—"}</MetaRow>
          </MetaList>
          <ModeChoices
            scope={scope}
            name={name}
            dataSets={contract.data_sets}
            permissionsS={contract.lag_bounds.permissions_s}
            rolling={rolling}
            onChanged={onChanged}
          />
          {contract.deletion_lag_action && (
            <DeletionAction
              key={contract.deletion_lag_action}
              scope={scope}
              name={name}
              action={contract.deletion_lag_action}
              onChanged={onChanged}
            />
          )}
          <Qualification
            contract={contract}
            wait={wait?.digest === "" ? wait : null}
            busy={busy}
            refusal={refusal?.digest === "" ? refusal : null}
            onQualify={() => void qualify("")}
            onReadAgain={() => void check("", false)}
          />
          {contract.engine !== "native" && contract.spec_digest && (
            <Revision
              scope={scope}
              name={name}
              detail={shown}
              contract={contract}
              wait={wait && wait.digest !== "" ? wait : null}
              busy={busy}
              refusal={refusal && refusal.digest !== "" ? refusal : null}
              onQualify={(digest) => void qualify(digest)}
              onFollow={follow}
              onReadAgain={(digest) => void check(digest, false)}
              onSaid={setSaid}
              onChanged={onChanged}
              onReread={onReread}
            />
          )}
        </>
      )}
      {read.kind === "ready" && (
        <ModeAdvicePanel
          advice={read.advice}
          rolling={rolling}
          scope={scope}
          name={name}
          focusAfterId={headingId}
          onApplied={() => {
            setNonce((n) => n + 1);
            onChanged();
          }}
        />
      )}
      {read.kind === "error" && <UnreadLine line={ADVICE_UNREAD} error={read.error} />}
    </div>
  );
}

/** "allowed", "bounded (30 days)" or "forbidden", then the note when there is one. */
function termsLine(contract: ContractView): string {
  const { storage, bounded_days, note } = contract.terms;
  const head = bounded_days ? `${storage} (${bounded_days} ${bounded_days === 1 ? "day" : "days"})` : storage;
  return note ? `${head}: ${note}` : head;
}

/** The last qualification, a pending request, and Qualify with its wait. A native kind's
 *  words are proven by its release, so it has no Qualify. */
function Qualification({
  contract,
  wait,
  busy,
  refusal,
  onQualify,
  onReadAgain,
}: {
  contract: ContractView;
  wait: Wait | null;
  busy: boolean;
  refusal: Refusal | null;
  onQualify: () => void;
  onReadAgain: () => void;
}) {
  const q = contract.qualification;
  return (
    <div className="space-y-1 text-xs">
      <p className="m-0">{qualificationLine(q)}</p>
      {q?.requalify && <p className="m-0 text-warn">A later run lost a word an earlier run proved; qualify again.</p>}
      {contract.qualify_requested_at && (
        <p className="m-0 text-text-muted">
          Requested {listTimeTitle(contract.qualify_requested_at)}; runs at the worker's next turn.
        </p>
      )}
      {contract.engine === "native" ? (
        <p className="m-0 text-text-muted">{NATIVE_PROVEN}</p>
      ) : (
        <WaitControls
          button={{ label: "Qualify", onPress: onQualify }}
          checking="Checking this source against its spec…"
          wait={wait}
          busy={busy}
          refusal={refusal}
          onReadAgain={onReadAgain}
        />
      )}
    </div>
  );
}
