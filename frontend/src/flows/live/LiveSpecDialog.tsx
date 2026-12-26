/**
 * Set a live source's spec and approve it by its digest. Step one sends the spec's JSON,
 * typed or read from a file, with the admin's attestation of each POST operation of a
 * mapped spec that it only reads; step two shows what approving changes, operation by
 * operation, and the hosts it lets the source reach, and approves the whole digest of that
 * answer, never one read again. Opened from a pending spec, it starts at step two. A
 * digest refused as no longer pending gives way to the spec pending now, or to step one.
 * Approving runs the spec's golden check on the source, up to 60 s.
 */
import { useId, useMemo, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import {
  approveLiveSpec,
  setLiveSpec,
  type LiveCatalogueChange,
  type LiveCheckItem,
  type LiveHeaderChange,
  type LiveOpChange,
  type LivePendingSpec,
  type LiveSourceRow,
} from "../../api/live";
import { Alert } from "../../components/ui/Alert";
import { BusyButton } from "../../components/ui/BusyButton";
import { fieldError } from "../../components/ui/fieldError";
import { ListTime } from "../../components/ui/ListTime";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { refusalLine } from "../../lib/errorWords";
import { useMounted } from "../../lib/hooks";
import {
  ALREADY_ACTIVE,
  ATTEST_POSTS_LEGEND,
  ATTEST_POSTS_LINE,
  attestPostLabel,
  CHECKING,
  NO_OPERATION_CHANGES,
  postOperations,
  refusalChecks,
  refusalFindings,
  refusalReason,
  shortDigest,
  unanswered,
} from "../../lib/liveSources";
import { CheckItems, SpecDiffView } from "../../views/live/LiveParts";

type Ns = { org: string; namespace: string };

/** What step two shows: the digest to approve and what approving it changes. */
interface Review {
  digest: string;
  changes: LiveOpChange[];
  header: LiveHeaderChange | null;
  catalogueChanges: LiveCatalogueChange[];
  hostsAdded: string[];
  setBy: string;
  setAt: string | null;
  /** The spec is the active one: nothing to approve. */
  unchanged: boolean;
}

const NOT_JSON = "Enter the spec as a JSON object.";
// Refusals that mean the spec shown is no longer the pending one: the list is read again.
const GONE = new Set(["digest_mismatch", "spec_incomplete"]);

const reviewOf = (pending: LivePendingSpec): Review => ({
  digest: pending.digest,
  changes: pending.diff.changes,
  header: pending.diff.header,
  catalogueChanges: pending.diff.catalogue_changes ?? [],
  hostsAdded: pending.hosts_added,
  setBy: pending.set_by,
  setAt: pending.set_at,
  unchanged: false,
});

export function LiveSpecDialog({
  id,
  row,
  approve,
  reload,
  onClose,
  onApproved,
}: {
  id: Ns;
  row: LiveSourceRow;
  /** Open at step two, on the row's pending spec. */
  approve: boolean;
  /** Reads the list again; answers its rows, or null when the read failed. */
  reload: () => Promise<LiveSourceRow[] | null>;
  onClose: () => void;
  onApproved: (name: string) => void;
}) {
  const ids = useId();
  const mounted = useMounted();
  const file = useRef<HTMLInputElement>(null);
  const pending = row.pending ?? null;
  const [text, setText] = useState("");
  const [review, setReview] = useState<Review | null>(() => (approve && pending ? reviewOf(pending) : null));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [textError, setTextError] = useState<string | null>(null);
  const [findings, setFindings] = useState<string[]>([]);
  const [checks, setChecks] = useState<LiveCheckItem[] | null>(null);
  const [approved, setApproved] = useState(false);
  // The POST operations of a mapped spec the admin attests only read.
  const [attested, setAttested] = useState<string[]>([]);
  // Parsed again only when the spec text changes, not on every render.
  const posts = useMemo(() => postOperations(text), [text]);

  const send = async () => {
    if (busy) return;
    let spec: unknown;
    try {
      spec = JSON.parse(text);
    } catch {
      spec = null;
    }
    if (!spec || typeof spec !== "object" || Array.isArray(spec)) {
      setTextError(NOT_JSON);
      return;
    }
    setBusy(true);
    setError(null);
    setTextError(null);
    setFindings([]);
    try {
      const a = await setLiveSpec(id, row.name, spec as Record<string, unknown>, {
        attestReadPosts: attested.filter((op) => posts.includes(op)),
      });
      if (!mounted.current) return;
      setReview({
        digest: a.digest,
        changes: a.changes,
        header: a.header,
        catalogueChanges: a.catalogue_changes ?? [],
        hostsAdded: a.hosts_added,
        setBy: "",
        setAt: null,
        unchanged: a.state === "unchanged",
      });
    } catch (e) {
      if (!mounted.current) return;
      const reason = refusalReason(e);
      if (reason === "spec_invalid" || reason === "description_lint" || reason === "card_unknown") {
        setTextError(refusalLine(e));
        setFindings(refusalFindings(e));
      } else setError(refusalLine(e));
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  const confirm = async (digest: string) => {
    if (busy) return;
    setBusy(true);
    setError(null);
    setChecks(null);
    try {
      await approveLiveSpec(id, row.name, digest);
      if (mounted.current) onApproved(row.name);
    } catch (e) {
      if (!mounted.current) return;
      if (unanswered(e)) {
        // The server may have finished: the list read again says whether it did.
        const now = (await reload())?.find((r) => r.name === row.name);
        if (!mounted.current) return;
        if (now?.active_spec === digest && now.pending_spec !== digest) setApproved(true);
        else setError(refusalLine(e));
      } else if (refusalReason(e) === "check_failed") {
        setError(refusalLine(e));
        setChecks(refusalChecks(e));
      } else {
        setError(refusalLine(e));
        if (GONE.has(refusalReason(e))) {
          // The refused digest is never offered again: the spec pending now is reviewed in
          // its place, or, with none, the spec is set again.
          const now = (await reload())?.find((r) => r.name === row.name)?.pending;
          if (!mounted.current) return;
          setReview(now && now.digest !== digest ? reviewOf(now) : null);
        }
      }
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  const take = async (picked: File | undefined) => {
    if (!picked) return;
    setText(await picked.text());
    setTextError(null);
  };

  const title = review ? `Approve the spec of ${row.name}` : `Set the spec of ${row.name}`;
  return (
    <Modal open onOpenChange={(open) => !open && !busy && onClose()} title={title} className="w-full max-w-[720px]">
      <div className="space-y-4">
        {approved && review ? (
          <p className="m-0 text-sm">{`Spec ${shortDigest(review.digest)} is approved.`}</p>
        ) : review ? (
          <>
            <p className="m-0 text-sm">
              {"Digest "}
              <span className="font-mono break-all">{review.digest}</span>
            </p>
            {review.setBy && (
              <p className="m-0 text-sm">
                {`Set by ${review.setBy}`}
                {review.setAt && (
                  <>
                    {", "}
                    <ListTime time={review.setAt} quiet />
                  </>
                )}
              </p>
            )}
            {review.unchanged ? (
              <p className="m-0 text-sm">{ALREADY_ACTIVE}</p>
            ) : (
              <SpecDiffView
                diff={{ changes: review.changes, header: review.header, catalogue_changes: review.catalogueChanges }}
                hostsAdded={review.hostsAdded}
                empty={NO_OPERATION_CHANGES}
              />
            )}
            {review.unchanged && review.hostsAdded.length > 0 && (
              <SpecDiffView diff={{ changes: [], header: null }} hostsAdded={review.hostsAdded} />
            )}
          </>
        ) : (
          <>
            <TextAreaField
              id={`${ids}-spec`}
              label="Spec (JSON)"
              className="font-mono"
              rows={12}
              value={text}
              onChange={(v) => {
                setText(v);
                setTextError(null);
              }}
              {...fieldError(`${ids}-spec-error`, textError)}
            />
            {findings.length > 0 && (
              <ul aria-label="Findings" className="m-0 list-disc pl-5 text-xs">
                {findings.map((f, i) => (
                  <li key={i} className="font-mono break-words">
                    {f}
                  </li>
                ))}
              </ul>
            )}
            {posts.length > 0 && (
              <fieldset className="m-0 space-y-2 border-0 p-0">
                <legend className="text-sm font-medium">{ATTEST_POSTS_LEGEND}</legend>
                <p className="m-0 text-xs text-text-muted">{ATTEST_POSTS_LINE}</p>
                {posts.map((op) => (
                  <Checkbox
                    key={op}
                    label={attestPostLabel(op)}
                    checked={attested.includes(op)}
                    onCheckedChange={(v) =>
                      setAttested((a) => (v === true ? [...a.filter((x) => x !== op), op] : a.filter((x) => x !== op)))
                    }
                  />
                ))}
              </fieldset>
            )}
            <div>
              <Button type="secondary" htmlType="button" iconLeft="upload" onClick={() => file.current?.click()}>
                Read from a file
              </Button>
              <input
                ref={file}
                type="file"
                accept="application/json,.json"
                className="sr-only"
                aria-label="Read from a file"
                tabIndex={-1}
                onChange={(e) => void take(e.target.files?.[0])}
              />
            </div>
          </>
        )}
        {/* Mounted before it has text, so the line is announced. */}
        <div role="status" className="text-sm text-text-muted">
          {busy && review ? CHECKING : ""}
        </div>
        {error && <Alert role="alert" state="danger" text={error} />}
        {checks && checks.length > 0 && <CheckItems checks={checks} />}
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" disabled={busy} onClick={onClose}>
          {approved || review?.unchanged ? "Close" : "Cancel"}
        </Button>
        {!review && (
          <BusyButton type="primary" htmlType="button" busy={busy} disabled={!text.trim()} onClick={() => void send()}>
            Set spec
          </BusyButton>
        )}
        {review && !review.unchanged && !approved && (
          <BusyButton type="primary" htmlType="button" busy={busy} onClick={() => void confirm(review.digest)}>
            {`Approve spec ${shortDigest(review.digest)}`}
          </BusyButton>
        )}
      </ModalFooter>
    </Modal>
  );
}
