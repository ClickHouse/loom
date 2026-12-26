/**
 * What a team source's row does with a member's worker account, from its menu: a member
 * reads the source through an account of their own (`link`), stops reading it that way
 * (`unlink`), and a collection administrator ends the links of one reader they name
 * (`unlink-reader`). Each dialog says what its act does and sends it once, on a press. The
 * server decides every call: only its `ok` closes a dialog, with a toast, and any other
 * answer is said in the dialog, which stays open, or in a toast once the person has closed
 * it; a refusal is worded without naming the check that refused. The accounts are read
 * when the link dialog opens, and a typed reader
 * is drawn as text and kept nowhere. Loaded on first use, behind `lazy()`.
 */
import { useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextField } from "@clickhouse/click-ui/TextField";
import { linkWorkerSource, listWorkerAccounts, unlinkWorkerSource } from "../api/knowledgeSources";
import { toast, toastErrorLine } from "../components/Toast";
import { ChoiceGroup, Loading } from "../components/ui";
import { ListState } from "../components/ui/ListState";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { humanizeError } from "../lib/errorWords";
import { useAbortableEffect, useMounted } from "../lib/hooks";
import type { KnowledgeSource } from "../lib/knowledgeSources";
import { isOpAbsent } from "../lib/opAbsent";
import { workerAccountStatusWords, workerLinkStatusWords, type WorkerLinkVerb } from "../lib/workerStatusWords";
import { CancelButton } from "./TaskDialogFrame";
import { ACCOUNTS_ABSENT, shortId } from "./WorkerAccounts";

// One page of the caller's accounts, the most the list answers at once.
const ACCOUNTS = 50;

type Accounts =
  | { kind: "loading" }
  // `choices`: each connected account by its connection ID; `more`: a second page exists.
  | { kind: "ready"; choices: { value: string; label: string }[]; more: boolean }
  | { kind: "refused"; words: string }
  | { kind: "error"; error: unknown };

// What each dialog says: its title, what its act does, its button, and the toast once the
// server answered `ok`, which names the reader an administrator typed.
const WORDS: Record<
  WorkerLinkVerb,
  {
    title: (name: string) => string;
    description: string;
    submit: string;
    done: (name: string, reader: string) => string;
  }
> = {
  link: {
    title: (name) => `Read ${name} with my account`,
    description:
      "This source is read live through each member's own account. Loom reads it for you through the account you choose, and shows you only what that account can read at the source.",
    submit: "Read with this account",
    done: (name) => `You now read ${name} through your account.`,
  },
  unlink: {
    title: (name) => `Stop reading ${name} with my account?`,
    description:
      "Loom stops reading this source through your account now; a read in progress stops at its next step. Your account stays connected, and you can link it again. If you have no link to this source, nothing changes.",
    submit: "Stop reading",
    done: (name) => `No link of yours to ${name} is active now.`,
  },
  "unlink-reader": {
    title: (name) => `End a reader's link to ${name}`,
    description:
      "Ends one member's reads of this source through their own account. The approval, the source and every other reader stay as they are, and the member can link again while the source is shared.",
    submit: "End link",
    done: (name, reader) => `No link of ${reader} to ${name} is active now.`,
  },
};

export function WorkerSourceLinkDialog({
  org,
  namespace,
  source,
  verb,
  onClose,
}: {
  org: string;
  namespace: string;
  /** The team source's list entry: its name, and its worker and profile where the server
   *  names them to the caller. */
  source: Pick<KnowledgeSource, "name" | "worker">;
  verb: WorkerLinkVerb;
  onClose: () => void;
}) {
  const { name, worker } = source;
  const words = WORDS[verb];
  const mounted = useMounted();
  const hintId = useId();
  // The caller's accounts, which only a link reads.
  const [accounts, setAccounts] = useState<Accounts>({ kind: "loading" });
  const [nonce, setNonce] = useState(0);
  // The connection ID of the account a link names; "" while none is chosen.
  const [chosen, setChosen] = useState("");
  // The reader an administrator's unlink names, as typed.
  const [typed, setTyped] = useState("");
  const reader = typed.trim();
  const [busy, setBusy] = useState(false);
  // What the server last answered instead of `ok`, in the live region.
  const [said, setSaid] = useState("");

  useAbortableEffect(
    async (signal, live) => {
      if (verb !== "link") return;
      try {
        const out = await listWorkerAccounts(org, namespace, { limit: ACCOUNTS }, { signal });
        if (!live()) return;
        if (out.status !== "ok") {
          setAccounts({ kind: "refused", words: workerAccountStatusWords(out.status) });
          return;
        }
        const rows = (out.profiles ?? []).filter((row) => row.account_linked && row.connection_id);
        // An only account is chosen. Of several, the one on the source's worker and profile
        // is, where the entry names them; the server refuses an account on any other.
        const fits = rows.find(
          (row) => row.worker_id === worker?.worker_id && row.profile_digest === worker.profile_digest,
        );
        setChosen((rows.length === 1 ? rows[0] : fits)?.connection_id ?? "");
        const choices = rows.map((row) => ({
          value: row.connection_id ?? "",
          label: `Worker ${shortId(row.worker_id)}, profile ${shortId(row.profile_digest)}`,
        }));
        setAccounts({ kind: "ready", choices, more: !!out.next_page });
      } catch (e) {
        if (!live()) return;
        setAccounts(isOpAbsent(e) ? { kind: "refused", words: ACCOUNTS_ABSENT } : { kind: "error", error: e });
      }
    },
    [org, namespace, verb, nonce],
  );

  // An answer other than `ok` is said in the dialog, or in a toast once the dialog has
  // closed, with the request id of a failed request under it.
  const refused = (line: string, err?: unknown) => {
    if (mounted.current) setSaid(line);
    else toastErrorLine(line, err);
  };

  const send = async () => {
    setBusy(true);
    setSaid("");
    try {
      // The caller's own unlink names no reader; an administrator's always names one.
      const out =
        verb === "link"
          ? await linkWorkerSource(org, namespace, name, chosen)
          : verb === "unlink"
            ? await unlinkWorkerSource(org, namespace, name)
            : await unlinkWorkerSource(org, namespace, name, reader);
      // The server did it, whether or not the dialog is still there to close.
      if (out.status === "ok") toast(words.done(name, reader), "ok");
      else refused(workerLinkStatusWords(out.status, verb));
      if (out.status === "ok" && mounted.current) onClose();
    } catch (e) {
      refused(isOpAbsent(e) ? "Linking is not available on this deployment yet." : humanizeError(e), e);
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  const choices = accounts.kind === "ready" ? accounts.choices : [];
  return (
    <Modal
      open
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
      title={words.title(name)}
      description={words.description}
      className="w-full max-w-[520px]"
      // An unlink asks before it ends a link: it is drawn as a confirmation.
      layer={verb === "link" ? "dialog" : "confirm"}
    >
      <div className="space-y-3 text-sm">
        {verb === "link" && accounts.kind === "loading" && <Loading label="Loading your worker accounts" />}
        {accounts.kind === "refused" && (
          <p role="status" className="m-0 text-text-muted">
            {accounts.words}
          </p>
        )}
        {accounts.kind === "error" && (
          <ListState
            kind="error"
            things="worker accounts"
            error={accounts.error}
            onRetry={() => {
              setAccounts({ kind: "loading" });
              setNonce((n) => n + 1);
            }}
          />
        )}
        {/* The read is one page: with more to come, it says nothing of the profiles past it. */}
        {accounts.kind === "ready" && choices.length === 0 && (
          <p className="m-0">
            {accounts.more
              ? `None of the first ${ACCOUNTS} profiles holds a connected account of yours.`
              : "You have no connected worker account in this collection."}{" "}
            Connect one under Worker accounts, then come back.
          </p>
        )}
        {choices.length > 0 && (
          <ChoiceGroup label="Account" value={chosen} onChange={setChosen} disabled={busy} options={choices} />
        )}
        {accounts.kind === "ready" && accounts.more && (
          <p className="m-0 text-xs text-text-muted">Only the first {ACCOUNTS} profiles are listed.</p>
        )}
        {verb === "unlink-reader" && (
          <div>
            <TextField
              label="Reader"
              spellCheck={false}
              autoComplete="off"
              value={typed}
              disabled={busy}
              onChange={setTyped}
              aria-describedby={hintId}
            />
            <p id={hintId} className="mt-1 text-xs text-text-muted">
              Their sign-in subject or email.
            </p>
          </div>
        )}
        <p aria-live="polite" className="m-0 min-h-5">
          {said}
        </p>
      </div>
      {/* No button without something to send: a link needs an account to choose from. */}
      {(verb !== "link" || choices.length > 0) && (
        <ModalFooter>
          <CancelButton />
          <Button
            type={verb === "link" ? "primary" : "danger"}
            htmlType="button"
            loading={busy}
            disabled={busy || (verb === "link" ? !chosen : verb === "unlink-reader" && !reader)}
            onClick={() => void send()}
          >
            {words.submit}
          </Button>
        </ModalFooter>
      )}
    </Modal>
  );
}
