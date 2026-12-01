/**
 * Adding, checking, syncing, rotating and retiring a namespace's document source.
 * Loaded on first use, behind `lazy()`, by the Sources list (a repository card's, or the
 * Library's).
 *
 * Check probes the selected links or IDs before Add stores a source. Own connected
 * accounts use the server's caller binding. Shared credentials remain in dialog
 * memory, clear when their provider or account mode changes, and are never displayed.
 */
import { useEffect, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { PasswordField } from "@clickhouse/click-ui/PasswordField";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  addKnowledgeSource,
  checkKnowledgeSource,
  removeKnowledgeSource,
  rotateKnowledgeSource,
  syncKnowledgeSourceNow,
  parseKnowledgeSourceLinks,
  type KnowledgeSourceParsedLink,
} from "../api/knowledgeSources";
import { humanizeError, toastCommitted } from "../lib/errorWords";
import { isPublicationPending } from "../lib/errors";
import { canCallOwnConnections } from "../api/connections";
import { useStore } from "../lib/state";
import { useAbortableEffect, useMounted } from "../lib/hooks";
import { useSourceAccount } from "./SourceAccountField";
import { SourceRegistrationFields, type SetField } from "./SourceRegistrationFields";
import { SourceLinkPreview, validateSourceLinkPreview } from "./SourceLinkPreview";
import {
  actorScope,
  credentialLabel,
  emptySourceForm,
  KIND_FORM,
  normalisedName,
  probeCount,
  retiredMessage,
  sourceFormFingerprint,
  sourceFormProblems,
  sourceFormTouched,
  sourceLinks,
  type KnowledgeSource,
  type KnowledgeSourceCheckResult,
  type KnowledgeSourceProbe,
  type SourceForm,
} from "../lib/knowledgeSources";
import { toast } from "../components/Toast";
import { Alert } from "../components/ui/Alert";
import { Loading } from "../components/ui/Loading";
import { CancelButton, DialogFrame, ErrorNote } from "./TaskDialogFrame";

interface DialogProps {
  open: boolean;
  onOpenChange: (v: boolean) => void;
  org: string;
  namespace: string;
}

/** What a probe found: the count and up to five titles. */
function ProbeResult({
  probe,
  lead,
  connected = false,
}: {
  probe: KnowledgeSourceProbe;
  lead: string;
  connected?: boolean;
}) {
  return (
    <div className="text-sm space-y-1" role="status">
      <p>
        {!connected
          ? `${lead} ${probeCount(probe)}.`
          : probe.checked
            ? `Access checked for ${probe.checked}${probe.sampled ? " sampled" : ""} items. This check does not import documents.`
            : // Another person's source: the server checks the connection, never its owner's items.
              "The owner's connection was accepted. Only the owner's own check reads their items."}
      </p>
      {!connected && probe.sample.length > 0 && (
        <ul className="list-disc pl-5 text-xs text-text-muted" aria-label="Sample documents">
          {probe.sample.map((t, i) => (
            // Titles can repeat, so the position is the key.
            <li key={i} className="break-words">
              {t}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

type AddSourceProps = DialogProps & { label: string; onAdded: (name: string) => void; allowShared?: boolean };

export function AddSourceDialog(props: AddSourceProps) {
  const scope = useStore(actorScope);
  return <SourceRegistration key={JSON.stringify([props.org, props.namespace, props.allowShared, scope])} {...props} />;
}

function SourceRegistration({
  open,
  onOpenChange,
  org,
  namespace,
  label,
  onAdded,
  allowShared = true,
}: AddSourceProps) {
  const whoami = useStore((s) => s.whoami);
  const mounted = useMounted();
  const actor = actorScope(useStore.getState());
  const current = () => mounted.current && actor === actorScope(useStore.getState());
  const running = useRef(false);
  const previewRequest = useRef<AbortController | null>(null);
  useEffect(() => () => previewRequest.current?.abort(), []);
  const [form, setForm] = useState<SourceForm>(() => {
    const f = emptySourceForm();
    return !allowShared || (whoami?.org === org && canCallOwnConnections(whoami))
      ? { ...f, credentialMode: "connected", inputMode: "links" }
      : f;
  });
  const connected = form.credentialMode === "connected";
  const account = useSourceAccount(org, form.kind === "recording" ? null : form.kind, connected);
  const [checked, setChecked] = useState<{ fingerprint: string; probe: KnowledgeSourceProbe } | null>(null);
  // A Check whose form or account changed before it answered is dropped, and says so.
  const [dropped, setDropped] = useState(false);
  const [preview, setPreview] = useState<{
    fingerprint: string;
    links: KnowledgeSourceParsedLink[];
    valid: boolean;
  } | null>(null);
  const [busy, setBusy] = useState<"check" | "add" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const set: SetField = (key, value) => {
    // The credential and last error belong to the kind they were entered for.
    const switched = (key === "kind" && value !== form.kind) || key === "credentialMode";
    if (switched) setError(null);
    setForm((f) => ({
      ...f,
      [key]: value,
      ...(switched ? { credential: "" } : {}),
      ...(key === "kind" && value === "recording" ? { credentialMode: "shared" } : {}),
    }));
  };
  const problems = sourceFormProblems(form);
  // The dialog's key resets it for another caller or place; this covers the form and account.
  const fingerprint = JSON.stringify([sourceFormFingerprint(form), connected ? account.stamp : "shared"]);
  const accountReady = !connected || account.ready;
  const currentFingerprint = useRef(fingerprint);
  currentFingerprint.current = fingerprint;
  const usesLinks = form.inputMode === "links" && form.kind !== "recording";
  const previewReady = !usesLinks || (preview?.fingerprint === fingerprint && preview.valid);
  const passed = checked !== null && checked.fingerprint === fingerprint && accountReady && previewReady;

  const run = async (dryRun: boolean) => {
    if (!current() || running.current || problems.length || !accountReady || (!dryRun && !passed)) return;
    running.current = true;
    setBusy(dryRun ? "check" : "add");
    setError(null);
    setDropped(false);
    const controller = new AbortController();
    if (dryRun) {
      setChecked(null);
      setPreview(null);
    }
    try {
      if (dryRun && usesLinks) {
        const selected = sourceLinks(form.links);
        previewRequest.current = controller;
        const parsed = await parseKnowledgeSourceLinks({ org, namespace }, selected, { signal: controller.signal });
        if (!current()) return;
        if (currentFingerprint.current !== fingerprint) {
          setDropped(true);
          return;
        }
        const { matches, problems } = validateSourceLinkPreview(parsed.links, form.kind, selected);
        if (matches) setPreview({ fingerprint, links: parsed.links, valid: problems.length === 0 });
        if (problems.length) {
          setError(problems.join(" "));
          return;
        }
      }
      const out = await addKnowledgeSource({ org, namespace }, form, dryRun);
      if (!current()) return;
      if (dryRun && currentFingerprint.current !== fingerprint) {
        setDropped(true);
        return;
      }
      if (dryRun) setChecked({ fingerprint, probe: out.probe });
      else {
        onAdded(out.name);
        onOpenChange(false);
      }
    } catch (e) {
      if (!current()) return;
      if (dryRun && currentFingerprint.current !== fingerprint) {
        setDropped(true);
        return;
      }
      // A write that committed with only lists behind reads as done; any other failure
      // is reported once, inline.
      if (!dryRun && isPublicationPending(e)) {
        toastCommitted(e);
        onAdded(normalisedName(form.name));
        onOpenChange(false);
        return;
      }
      // A refused add preserves the draft; it never switches account or content.
      if (dryRun) setChecked(null);
      setError(humanizeError(e));
    } finally {
      running.current = false;
      if (previewRequest.current === controller) previewRequest.current = null;
      if (mounted.current) setBusy(null);
    }
  };

  return (
    <DialogFrame
      open={open}
      onOpenChange={(v) => {
        // A pending Add cannot be dismissed: its answer reports the stored source.
        if (v || busy !== "add") onOpenChange(v);
      }}
      width={560}
      title={`Add a document source · ${label}`}
      description={
        connected ? "Choose your account and the content to keep in this destination." : KIND_FORM[form.kind].about
      }
      footer={
        <>
          <CancelButton disabled={busy === "add"} />
          <Button
            type="secondary"
            htmlType="button"
            loading={busy === "check"}
            disabled={busy !== null || problems.length > 0 || !accountReady}
            onClick={() => void run(true)}
          >
            Check
          </Button>
          <Button
            type="primary"
            htmlType="button"
            loading={busy === "add"}
            disabled={busy !== null || !passed}
            onClick={() => void run(false)}
          >
            Add source
          </Button>
        </>
      }
    >
      <SourceRegistrationFields
        form={form}
        set={set}
        label={label}
        account={account}
        busy={busy !== null}
        allowShared={allowShared}
      />
      {problems.length > 0 && sourceFormTouched(form) && (
        <ul className="text-xs text-text-muted list-disc pl-5" aria-label="Before checking">
          {problems.map((p) => (
            <li key={p}>{p}</li>
          ))}
        </ul>
      )}
      {checked && passed && (
        <ProbeResult
          connected={connected}
          probe={checked.probe}
          lead={`${KIND_FORM[form.kind].reads}: ${normalisedName(form.name)} lists`}
        />
      )}
      {((checked && !passed) || (dropped && !checked)) && (
        <p className="text-xs text-text-muted">
          {accountReady
            ? "The account or form changed since the check: check again."
            : "Your account could not be confirmed: refresh it, then check again."}
        </p>
      )}
      {preview?.fingerprint === fingerprint && <SourceLinkPreview links={preview.links} expectedKind={form.kind} />}
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}

export function CheckSourceDialog({
  open,
  onOpenChange,
  org,
  namespace,
  name,
  connected = false,
}: DialogProps & { name: string; connected?: boolean }) {
  const [result, setResult] = useState<KnowledgeSourceCheckResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [nonce, setNonce] = useState(0);
  useAbortableEffect(
    async (signal, live) => {
      setResult(null);
      setError(null);
      try {
        const r = await checkKnowledgeSource({ org, namespace }, name, { signal });
        if (live()) setResult(r);
      } catch (e) {
        if (live()) setError(humanizeError(e));
      }
    },
    [org, namespace, name, nonce],
  );
  const running = result === null && error === null;
  return (
    <DialogFrame
      open={open}
      onOpenChange={onOpenChange}
      width={460}
      title={`Check ${name}`}
      description="Checks access to this source; nothing is imported."
      footer={
        <>
          <CancelButton label="Close" />
          <Button type="secondary" htmlType="button" disabled={running} onClick={() => setNonce((n) => n + 1)}>
            Check again
          </Button>
        </>
      }
    >
      {running && <Loading layout="inline" label="Checking the source" />}
      {result?.reachable && <ProbeResult connected={connected} probe={result} lead="Reachable: it lists" />}
      {result && !result.reachable && <Alert state="warning" text={result.summary || "The source is unreachable."} />}
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}

export function SyncNowDialog({
  open,
  onOpenChange,
  org,
  namespace,
  name,
  onRequested,
}: DialogProps & { name: string; onRequested: () => void }) {
  const [full, setFull] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      const out = await syncKnowledgeSourceNow({ org, namespace }, name, full);
      toast(
        out.enabled
          ? `Sync requested: ${name} is synced next`
          : `Sync requested; sync is off on this deployment, so it waits until it is on`,
        "ok",
      );
      onRequested();
      onOpenChange(false);
    } catch (e) {
      setError(humanizeError(e));
    } finally {
      setBusy(false);
    }
  };
  return (
    <DialogFrame
      open={open}
      onOpenChange={onOpenChange}
      width={460}
      title={`Sync ${name} now`}
      description="Records a request: this source is the next one Loom syncs. Nothing is fetched while you wait."
      footer={
        <>
          <CancelButton />
          <Button type="primary" htmlType="button" loading={busy} onClick={() => void submit()}>
            Request sync
          </Button>
        </>
      }
    >
      <Checkbox
        label="List every document, not only those changed since the last sync"
        checked={full}
        onCheckedChange={(v) => setFull(v === true)}
      />
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}

export function RotateSourceDialog({
  open,
  onOpenChange,
  org,
  namespace,
  name,
  kind,
  onRotated,
}: DialogProps & { name: string; kind: string; onRotated: () => void }) {
  const [credential, setCredential] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      await rotateKnowledgeSource({ org, namespace }, name, credential.trim());
      onRotated();
      onOpenChange(false);
    } catch (e) {
      setError(humanizeError(e));
    } finally {
      setBusy(false);
    }
  };
  return (
    <DialogFrame
      open={open}
      onOpenChange={onOpenChange}
      width={460}
      title={`Rotate the credential · ${name}`}
      description="The new key is checked against the source before it replaces the old one; a key that fails changes nothing."
      footer={
        <>
          <CancelButton />
          <Button
            type="primary"
            htmlType="button"
            loading={busy}
            disabled={!credential.trim()}
            onClick={() => void submit()}
          >
            Rotate
          </Button>
        </>
      }
    >
      <PasswordField
        label={credentialLabel(kind)}
        value={credential}
        autoComplete="new-password"
        onChange={setCredential}
        autoFocus
      />
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}

export function RetireSourceDialog({
  open,
  onOpenChange,
  org,
  namespace,
  name,
  enabled,
  access,
  onRetired,
}: DialogProps & { name: string; enabled: boolean; access: KnowledgeSource["access"]; onRetired: () => void }) {
  const [typed, setTyped] = useState("");
  const [deleteDocuments, setDeleteDocuments] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const retireDocuments = access === "mirrored" || deleteDocuments;
  const description =
    access === "mirrored"
      ? "Loom stops pulling from this source. Mirrored copies are always queued for retirement. Only this source's imported copies are retired over future sync passes; retirement waits until sync is on."
      : access === "namespace"
        ? "Loom stops pulling from the source and clears its stored credential. The documents it wrote stay unless you ask for them to go too."
        : "Loom stops pulling from this source. Its stored access policy is unavailable: imported copies may be retired even if you leave the retirement request unchecked.";
  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      const out = await removeKnowledgeSource({ org, namespace }, name, typed.trim(), retireDocuments);
      toast(retiredMessage(name, retireDocuments, out.documents_pending, enabled, access), "ok");
      onRetired();
      onOpenChange(false);
    } catch (e) {
      setError(humanizeError(e));
    } finally {
      setBusy(false);
    }
  };
  return (
    <DialogFrame
      open={open}
      onOpenChange={onOpenChange}
      width={460}
      title={`Retire ${name}?`}
      description={description}
      footer={
        <>
          <CancelButton />
          <Button
            type="danger"
            htmlType="button"
            loading={busy}
            disabled={typed.trim() !== name}
            onClick={() => void submit()}
          >
            Retire source
          </Button>
        </>
      }
    >
      {access !== "mirrored" && (
        <Checkbox
          label={
            access === "namespace" ? "Also retire the documents it wrote" : "Request retirement of imported documents"
          }
          checked={deleteDocuments}
          onCheckedChange={(v) => setDeleteDocuments(v === true)}
        />
      )}
      <TextField
        label={
          <>
            Type <span className="font-mono">{name}</span> to confirm
          </>
        }
        value={typed}
        autoComplete="off"
        onChange={setTyped}
        autoFocus
      />
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}
