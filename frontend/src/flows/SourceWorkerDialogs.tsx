/**
 * Source worker setup on a collection: its admins approve the worker profiles the operator
 * provides (Worker profiles), a member links their own worker account (Link a worker
 * account), and a writer adds a live source on that account (Add a worker source), which
 * previews the source, checking every resource through the account, before it is
 * confirmed with that preview's evidence. Loaded on first use by the Sources list. Each
 * call carries the signed-in person's session and the server decides each one.
 */
import { useEffect, useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  approveWorkerProfile,
  enrollWorkerAccount,
  listWorkerProfiles,
  previewWorkerSource,
  registerWorkerSource,
} from "../api/sourceWorkers";
import { humanizeError } from "../lib/errorWords";
import { useAbortableEffect, useMounted } from "../lib/hooks";
import {
  APPROVE_WORDS,
  approvalChange,
  approvalChanged,
  approvalLine,
  approvedProfile,
  emptyWorkerSourceForm,
  ENROLL_WORDS,
  enrollProblems,
  evidenceExpired,
  MODE_HINT,
  MODE_LABEL,
  MODE_REFRESH,
  modesIn,
  REGISTERED_MODE,
  PREVIEW_WORDS,
  previewEvidence,
  PROFILE_PAGE,
  PROFILES_WORDS,
  profileKey,
  READER_WORDS,
  REGISTER_WORDS,
  shortId,
  usableProfile,
  workerSetup,
  workerSourceProblems,
  type WorkerEnrollForm,
  type WorkerMode,
  type WorkerPreviewEvidence,
  type WorkerPreviewResult,
  type WorkerProfile,
  type WorkerProfileCursor,
  type WorkerSourceForm,
} from "../lib/sourceWorkers";
import { isOpAbsent } from "../lib/trackerSources";
import { Alert } from "../components/ui/Alert";
import { BusyButton } from "../components/ui/BusyButton";
import { ChoiceGroup } from "../components/ui/ChoiceGroup";
import { Loading } from "../components/ui/Loading";
import { TipTarget } from "../components/ui";
import { CancelButton, DialogFrame, ErrorNote } from "./TaskDialogFrame";

const ABSENT = "Source workers are not available on this deployment.";

/** A seed for the next step: the profile and the account a person just linked. */
export type WorkerSeed = Partial<Pick<WorkerSourceForm, "workerId" | "profileDigest" | "connectionId">>;

interface Place {
  org: string;
  namespace: string;
  /** The collection's title. */
  label: string;
}

function errorWords(e: unknown): string {
  return isOpAbsent(e) ? ABSENT : humanizeError(e);
}

/** An opaque id, cut short, with the whole id in its tooltip. */
function OpaqueId({ id }: { id: string }) {
  return (
    <TipTarget tip={id}>
      <span className="font-mono text-xs">{shortId(id)}</span>
    </TipTarget>
  );
}

type ProfilesState =
  | { kind: "loading" }
  | { kind: "ready"; profiles: WorkerProfile[]; next: WorkerProfileCursor | null }
  | { kind: "status"; words: string }
  | { kind: "error"; words: string };

/** The collection's worker profiles, a page at a time; `nonce` reads them again from the top. */
function useWorkerProfiles(org: string, namespace: string, nonce: number) {
  const [state, setState] = useState<ProfilesState>({ kind: "loading" });
  const [more, setMore] = useState(false);
  // A page asked for before a reload is dropped when it lands.
  const generation = useRef(0);
  useAbortableEffect(
    async (signal, live) => {
      generation.current += 1;
      setState({ kind: "loading" });
      setMore(false);
      try {
        const r = await listWorkerProfiles({ org, namespace }, null, PROFILE_PAGE, { signal });
        if (!live()) return;
        if (r.status !== "ok") setState({ kind: "status", words: PROFILES_WORDS[r.status] });
        else setState({ kind: "ready", profiles: r.profiles ?? [], next: r.next_page ?? null });
      } catch (e) {
        if (live()) setState({ kind: "error", words: errorWords(e) });
      }
    },
    [org, namespace, nonce],
  );
  // An `ok` approval changes only its own row: the pages already shown stay.
  const replace = (next: WorkerProfile) =>
    setState((s) =>
      s.kind === "ready"
        ? { ...s, profiles: s.profiles.map((p) => (profileKey(p) === profileKey(next) ? next : p)) }
        : s,
    );
  const loadMore = async () => {
    if (state.kind !== "ready" || !state.next || more) return;
    const asked = generation.current;
    setMore(true);
    try {
      const r = await listWorkerProfiles({ org, namespace }, state.next, PROFILE_PAGE);
      if (asked !== generation.current) return;
      if (r.status !== "ok") setState({ kind: "status", words: PROFILES_WORDS[r.status] });
      else
        setState((s) =>
          s.kind === "ready"
            ? { kind: "ready", profiles: [...s.profiles, ...(r.profiles ?? [])], next: r.next_page ?? null }
            : s,
        );
    } catch (e) {
      if (asked === generation.current) setState({ kind: "error", words: errorWords(e) });
    } finally {
      if (asked === generation.current) setMore(false);
    }
  };
  return { state, more, loadMore, replace };
}

// ---- Worker profiles (admin)

function ProfileRow({
  org,
  namespace,
  profile,
  onApproved,
  onReload,
}: {
  org: string;
  namespace: string;
  profile: WorkerProfile;
  onApproved: (next: WorkerProfile) => void;
  onReload: () => void;
}) {
  const mounted = useMounted();
  const provisioned = modesIn(profile.provisioned_modes);
  const [modes, setModes] = useState<WorkerMode[]>(
    profile.approval_active ? profile.approved_modes.filter((m) => provisioned.includes(m)) : [],
  );
  const [team, setTeam] = useState(profile.approval_active && profile.approved_team_access);
  const [busy, setBusy] = useState<"save" | "revoke" | null>(null);
  const [stale, setStale] = useState(false);
  const [note, setNote] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const change = approvalChange(modes, team);
  const changed = approvalChanged(profile, modes, team);
  const send = async (verb: "save" | "revoke") => {
    if (busy) return;
    setBusy(verb);
    setNote(null);
    setError(null);
    try {
      const sent = verb === "revoke" ? { modes: [], team_access: false } : change;
      const r = await approveWorkerProfile({ org, namespace }, profile, sent, profile.approval_generation);
      if (!mounted.current) return;
      // An `ok` without its generation cannot be changed again from here: read the list.
      if (r.status === "ok" && r.approval_generation) onApproved(approvedProfile(profile, sent, r.approval_generation));
      else if (r.status === "ok") onReload();
      else if (r.status === "stale") setStale(true);
      else setNote(APPROVE_WORDS[r.status]);
    } catch (e) {
      if (mounted.current) setError(humanizeError(e));
    } finally {
      if (mounted.current) setBusy(null);
    }
  };
  const label = `${shortId(profile.worker_id)} · ${shortId(profile.profile_digest)}`;
  return (
    <li className="space-y-2 border-b border-border pb-3 text-sm" aria-label={`Profile ${label}`}>
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
        <span className="text-xs text-text-muted">Worker</span>
        <OpaqueId id={profile.worker_id} />
        <span className="text-xs text-text-muted">Profile</span>
        <OpaqueId id={profile.profile_digest} />
        <Badge
          text={profile.approval_active ? "Approved" : "Not approved"}
          state={profile.approval_active ? "success" : "neutral"}
          size="sm"
        />
      </div>
      <p className="text-xs text-text-muted">
        {approvalLine(profile)}
        {provisioned.length > 0 && !profile.enrollment_configured && ". The worker can't link accounts yet."}
      </p>
      {stale ? (
        <div className="flex flex-wrap items-center gap-2" role="status">
          <span className="text-xs">Changed since it was loaded: reload to see it.</span>
          <Button type="secondary" htmlType="button" onClick={onReload}>
            Reload
          </Button>
        </div>
      ) : (
        <>
          {provisioned.length > 0 && (
            <fieldset className="space-y-1">
              <legend className="text-xs text-text-muted">Modes this collection approves</legend>
              {provisioned.map((m) => (
                <Checkbox
                  key={m}
                  label={`${MODE_LABEL[m]}: ${MODE_HINT[m]}`}
                  checked={modes.includes(m)}
                  disabled={busy !== null}
                  onCheckedChange={(v) => setModes((all) => (v === true ? [...all, m] : all.filter((x) => x !== m)))}
                />
              ))}
              {profile.provisioned_team_access && (
                <Checkbox
                  label="Team reads: other members read through their own accounts"
                  checked={team}
                  disabled={busy !== null || modes.length === 0}
                  onCheckedChange={(v) => setTeam(v === true)}
                />
              )}
            </fieldset>
          )}
          <div className="flex flex-wrap gap-2">
            {provisioned.length > 0 && (
              <Button
                type="primary"
                htmlType="button"
                loading={busy === "save"}
                disabled={busy !== null || !changed || change.modes.length === 0}
                onClick={() => void send("save")}
              >
                {profile.approval_active ? "Save approval" : "Approve"}
              </Button>
            )}
            {profile.approval_active && (
              <Button
                type="danger"
                htmlType="button"
                loading={busy === "revoke"}
                disabled={busy !== null}
                onClick={() => void send("revoke")}
              >
                Revoke
              </Button>
            )}
          </div>
        </>
      )}
      {note && <Alert role="status" state="warning" text={note} />}
      {error && <ErrorNote>{error}</ErrorNote>}
    </li>
  );
}

export function WorkerProfilesDialog({ org, namespace, label, onClose }: Place & { onClose: () => void }) {
  const [nonce, setNonce] = useState(0);
  const { state, more, loadMore, replace } = useWorkerProfiles(org, namespace, nonce);
  const reload = () => setNonce((n) => n + 1);
  return (
    <DialogFrame
      open
      onOpenChange={(v) => {
        if (!v) onClose();
      }}
      width={620}
      title={`Worker profiles · ${label}`}
      description="The source worker profiles your operator provides. Approve the modes this collection may use; members then link their own accounts."
      footer={
        <>
          <CancelButton label="Close" />
          <BusyButton type="secondary" htmlType="button" busy={state.kind === "loading"} onClick={reload}>
            Reload
          </BusyButton>
        </>
      }
    >
      {state.kind === "loading" && <Loading layout="inline" label="Loading worker profiles" />}
      {state.kind === "status" && <p className="text-sm">{state.words}</p>}
      {state.kind === "error" && <ErrorNote>{state.words}</ErrorNote>}
      {state.kind === "ready" && state.profiles.length === 0 && (
        <p className="text-sm text-text-muted">The operator provides no worker profiles to this organization.</p>
      )}
      {state.kind === "ready" && state.profiles.length > 0 && (
        <ul className="space-y-3" aria-label="Worker profiles">
          {state.profiles.map((p) => (
            // The generation is in the key, so a reload resets the row's draft.
            <ProfileRow
              key={`${profileKey(p)}/${p.approval_generation}/${nonce}`}
              org={org}
              namespace={namespace}
              profile={p}
              onApproved={replace}
              onReload={reload}
            />
          ))}
        </ul>
      )}
      {state.kind === "ready" && state.next && (
        <BusyButton type="secondary" htmlType="button" busy={more} onClick={() => void loadMore()}>
          Load more
        </BusyButton>
      )}
    </DialogFrame>
  );
}

// ---- Link a worker account (member)

export function LinkWorkerAccountDialog({
  org,
  namespace,
  label,
  seed = {},
  onClose,
  onLinked,
}: Place & { seed?: WorkerSeed; onClose: () => void; onLinked: (seed: WorkerSeed) => void }) {
  const mounted = useMounted();
  const [form, setForm] = useState<WorkerEnrollForm>({
    workerId: seed.workerId ?? "",
    profileDigest: seed.profileDigest ?? "",
    connectionId: seed.connectionId ?? "",
    connectionGeneration: "",
  });
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const problems = enrollProblems(form);
  const set = (key: keyof WorkerEnrollForm) => (v: string) => {
    setNote(null);
    setForm((f) => ({ ...f, [key]: v }));
  };
  const submit = async () => {
    if (busy || problems.length) return;
    setBusy(true);
    setNote(null);
    setError(null);
    try {
      const r = await enrollWorkerAccount({ org, namespace }, form);
      if (!mounted.current) return;
      if (r.status === "ok") {
        onLinked({
          workerId: form.workerId.trim().toLowerCase(),
          profileDigest: form.profileDigest.trim(),
          connectionId: r.connection_id ?? form.connectionId.trim().toLowerCase(),
        });
        onClose();
      } else setNote(ENROLL_WORDS[r.status]);
    } catch (e) {
      if (mounted.current) setError(errorWords(e));
    } finally {
      if (mounted.current) setBusy(false);
    }
  };
  const touched = Object.values(form).some((v) => v.trim() !== "");
  return (
    <DialogFrame
      open
      onOpenChange={(v) => {
        // A pending link cannot be dismissed: its answer says whether the account is linked.
        if (!v && !busy) onClose();
      }}
      width={560}
      title={`Link a worker account · ${label}`}
      description="Link the worker account your operator set up for you, so you can add sources that read through it. Only you can use it."
      footer={
        <>
          <CancelButton disabled={busy} />
          <Button
            type="primary"
            htmlType="button"
            loading={busy}
            disabled={busy || problems.length > 0}
            onClick={() => void submit()}
          >
            Link account
          </Button>
        </>
      }
    >
      <TextField label="Worker id" value={form.workerId} autoComplete="off" onChange={set("workerId")} autoFocus />
      <TextField label="Profile digest" value={form.profileDigest} autoComplete="off" onChange={set("profileDigest")} />
      <TextField label="Account id" value={form.connectionId} autoComplete="off" onChange={set("connectionId")} />
      <TextField
        label="Account generation"
        value={form.connectionGeneration}
        autoComplete="off"
        inputMode="numeric"
        onChange={set("connectionGeneration")}
      />
      {touched && problems.length > 0 && (
        <ul className="text-xs text-text-muted list-disc pl-5" aria-label="Before linking">
          {problems.map((p) => (
            <li key={p}>{p}</li>
          ))}
        </ul>
      )}
      {note && <Alert role="status" state="warning" text={note} />}
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}

// ---- Add a worker source (writer)

const OTHER = "other";
const MAX_PICKER_PAGES = 10;

/** Seconds since `on` turned true, ticking while it stays so. */
function useElapsed(on: boolean): number {
  const [seconds, setSeconds] = useState(0);
  useEffect(() => {
    if (!on) return;
    setSeconds(0);
    const start = Date.now();
    const t = setInterval(() => setSeconds(Math.floor((Date.now() - start) / 1000)), 1000);
    return () => clearInterval(t);
  }, [on]);
  return seconds;
}

/** The wall clock, read again each second while `on`. */
function useNow(on: boolean): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!on) return;
    setNow(Date.now());
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, [on]);
  return now;
}

function PreviewDisclosure({
  preview,
  result,
  now,
}: {
  preview: WorkerPreviewEvidence;
  result: WorkerPreviewResult;
  now: number;
}) {
  const left = Math.max(0, Math.ceil(preview.expiresAt - now / 1000));
  const until = new Date(preview.expiresAt * 1000).toLocaleTimeString();
  return (
    <section aria-label="Preview" className="space-y-2 text-sm">
      <dl className="grid grid-cols-[max-content_1fr] gap-x-3 gap-y-1">
        <dt className="text-text-muted">Who can read it</dt>
        <dd>{result.reader_policy ? READER_WORDS[result.reader_policy] : "Not stated"}</dd>
        <dt className="text-text-muted">Stored copy</dt>
        <dd>{result.stores_copy ? "Loom stores a copy of each resource." : "None: Loom keeps no copy."}</dd>
        {result.disclosure && (
          <>
            <dt className="text-text-muted">What it reads and keeps</dt>
            <dd className="break-words">{result.disclosure}</dd>
          </>
        )}
        <dt className="text-text-muted">Refresh</dt>
        <dd>{MODE_REFRESH[preview.setup.mode]}</dd>
        <dt className="text-text-muted">Resources</dt>
        <dd className="tabular-nums">{result.selected ?? preview.setup.selection.length}</dd>
        <dt className="text-text-muted">Preview expires</dt>
        <dd>
          {left > 0 ? (
            <>
              at {until}, in <span className="tabular-nums">{left}</span> s: confirm before then.
            </>
          ) : (
            "Expired: preview again."
          )}
        </dd>
      </dl>
    </section>
  );
}

export function AddWorkerSourceDialog({
  org,
  namespace,
  label,
  seed = {},
  canListProfiles,
  onClose,
  onAdded,
}: Place & { seed?: WorkerSeed; canListProfiles: boolean; onClose: () => void; onAdded: (name: string) => void }) {
  const mounted = useMounted();
  const [form, setForm] = useState<WorkerSourceForm>(() => emptyWorkerSourceForm(seed));
  // An admin picks from the approved profiles; anyone else types the ids the operator gave.
  const listed = useWorkerProfilesIf(canListProfiles, org, namespace);
  const usable = listed.filter(usableProfile);
  const [picked, setPicked] = useState<string>(OTHER);
  const profile = usable.find((p) => profileKey(p) === picked) ?? null;
  // Once the list lands, a seed or a single approved profile is picked for the person.
  const pickedOnce = useRef(false);
  useEffect(() => {
    if (pickedOnce.current || usable.length === 0) return;
    pickedOnce.current = true;
    const seeded = usable.find((p) => p.worker_id === seed.workerId && p.profile_digest === seed.profileDigest);
    const first = seeded ?? (usable.length === 1 && !seed.workerId ? usable[0] : null);
    if (first) pick(profileKey(first));
  });
  const [busy, setBusy] = useState<"preview" | "register" | null>(null);
  const [preview, setPreview] = useState<{ evidence: WorkerPreviewEvidence; result: WorkerPreviewResult } | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => request.current?.abort(), []);
  const elapsed = useElapsed(busy === "preview");
  const now = useNow(preview !== null);

  const problems = workerSourceProblems(form);
  const setup = problems.length === 0 ? workerSetup(form) : null;
  const current =
    preview !== null && setup !== null && JSON.stringify(setup) === JSON.stringify(preview.evidence.setup);
  const expired = preview !== null && evidenceExpired(preview.evidence, now);

  const set = <K extends keyof WorkerSourceForm>(key: K, value: WorkerSourceForm[K]) => {
    setNote(null);
    setForm((f) => ({ ...f, [key]: value }));
  };
  // The form holds no mode or team choice, so a pick changes only the ids, which the id
  // fields show again after "Another profile".
  function pick(key: string) {
    setPicked(key);
    setNote(null);
    const p = usable.find((x) => profileKey(x) === key);
    if (p) setForm((f) => ({ ...f, workerId: p.worker_id, profileDigest: p.profile_digest }));
  }

  const runPreview = async () => {
    if (busy || !setup) return;
    const controller = new AbortController();
    request.current = controller;
    setBusy("preview");
    setPreview(null);
    setNote(null);
    setError(null);
    try {
      const r = await previewWorkerSource({ org, namespace }, setup, { signal: controller.signal });
      if (!mounted.current || controller.signal.aborted) return;
      const evidence = previewEvidence(setup, r);
      if (evidence) setPreview({ evidence, result: r });
      else if (r.status === "ok") setError("The preview's answer was incomplete: preview again.");
      else setNote(PREVIEW_WORDS[r.status]);
    } catch (e) {
      if (!mounted.current) return;
      if (controller.signal.aborted) setNote("Preview cancelled. Nothing was added.");
      else setError(errorWords(e));
    } finally {
      if (request.current === controller) request.current = null;
      if (mounted.current) setBusy(null);
    }
  };
  const cancelPreview = () => request.current?.abort();

  const confirm = async () => {
    if (busy || !preview || !current) return;
    if (evidenceExpired(preview.evidence, Date.now())) {
      setNote(REGISTER_WORDS.stale);
      return;
    }
    const { setup: sent, fingerprint, evidence } = preview.evidence;
    setBusy("register");
    setNote(null);
    setError(null);
    try {
      const r = await registerWorkerSource({ org, namespace }, sent, fingerprint, evidence);
      if (!mounted.current) return;
      if (r.status === "ok") {
        onAdded(r.name ?? sent.name);
        onClose();
        return;
      }
      // `overloaded` asks for a retry, and the evidence holds until it expires, so the
      // preview and Confirm stay; every other refusal needs a new preview.
      if (r.status !== "overloaded") setPreview(null);
      setNote(REGISTER_WORDS[r.status]);
    } catch (e) {
      if (mounted.current) setError(errorWords(e));
    } finally {
      if (mounted.current) setBusy(null);
    }
  };

  const touched = form.name.trim() !== "" || form.selection.trim() !== "";
  const manual = profile === null;
  return (
    <DialogFrame
      open
      onOpenChange={(v) => {
        // Closing cancels a running preview; a pending confirm cannot be dismissed.
        if (!v && busy !== "register") onClose();
      }}
      width={620}
      title={`Add a worker source · ${label}`}
      description="A worker source reads the resources you list through your own linked worker account. Preview checks that your account can read each one; nothing is added until you confirm."
      footer={
        <>
          <CancelButton disabled={busy === "register"} />
          {busy === "preview" ? (
            <Button type="secondary" htmlType="button" onClick={cancelPreview}>
              Cancel preview
            </Button>
          ) : (
            <Button
              type="secondary"
              htmlType="button"
              disabled={busy !== null || setup === null}
              onClick={() => void runPreview()}
            >
              {preview ? "Preview again" : "Preview"}
            </Button>
          )}
          <Button
            type="primary"
            htmlType="button"
            loading={busy === "register"}
            disabled={busy !== null || !current || expired}
            onClick={() => void confirm()}
          >
            Confirm and add
          </Button>
        </>
      }
    >
      <TextField
        label="Name (2-32 lower-case letters, digits, - or _, starting with a letter)"
        value={form.name}
        autoComplete="off"
        disabled={busy !== null}
        onChange={(v) => set("name", v)}
        autoFocus
      />
      {usable.length > 0 && (
        <ChoiceGroup
          label="Worker profile"
          value={picked}
          disabled={busy !== null}
          onChange={pick}
          options={[
            ...usable.map((p) => ({
              value: profileKey(p),
              label: `${shortId(p.worker_id)} · ${shortId(p.profile_digest)}`,
              hint: approvalLine(p),
            })),
            { value: OTHER, label: "Another profile, by its ids" },
          ]}
        />
      )}
      {manual && (
        <>
          <TextField
            label="Worker id"
            value={form.workerId}
            autoComplete="off"
            disabled={busy !== null}
            onChange={(v) => set("workerId", v)}
          />
          <TextField
            label="Profile digest"
            value={form.profileDigest}
            autoComplete="off"
            disabled={busy !== null}
            onChange={(v) => set("profileDigest", v)}
          />
        </>
      )}
      <TextField
        label="Your linked account id"
        value={form.connectionId}
        autoComplete="off"
        disabled={busy !== null}
        onChange={(v) => set("connectionId", v)}
      />
      <p className="text-sm">
        Mode: {MODE_LABEL[REGISTERED_MODE]}. {MODE_HINT[REGISTERED_MODE]} Only you read through it.
      </p>
      <TextAreaField
        id="worker-source-selection"
        label="Resource ids, one per line, exactly as the worker names them"
        value={form.selection}
        rows={5}
        disabled={busy !== null}
        onChange={(v) => set("selection", v)}
      />
      {touched && problems.length > 0 && (
        <ul className="text-xs text-text-muted list-disc pl-5" aria-label="Before previewing">
          {problems.map((p) => (
            <li key={p}>{p}</li>
          ))}
        </ul>
      )}
      {busy === "preview" && (
        <div className="space-y-1">
          {/* The live region keeps one label; the counter outside it is not announced each second. */}
          <Loading layout="inline" label="Checking each resource through your account" />
          <p className="text-xs text-text-muted tabular-nums" aria-hidden="true">
            {elapsed} s
          </p>
          <p className="text-xs text-text-muted">
            This can take up to five minutes for a long list. Cancel stops it; nothing is added.
          </p>
        </div>
      )}
      {preview && <PreviewDisclosure preview={preview.evidence} result={preview.result} now={now} />}
      {preview && !current && setup !== null && (
        <p className="text-xs text-text-muted">The form changed since the preview: preview again.</p>
      )}
      {note && <Alert role="status" state="warning" text={note} />}
      {error && <ErrorNote>{error}</ErrorNote>}
    </DialogFrame>
  );
}

/** The profiles an admin's add form picks from: every page, read once on open. A read
 *  that fails leaves the form's own id fields, which serve as well. */
function useWorkerProfilesIf(on: boolean, org: string, namespace: string): WorkerProfile[] {
  const [profiles, setProfiles] = useState<WorkerProfile[]>([]);
  useAbortableEffect(
    async (signal, live) => {
      if (!on) return;
      const all: WorkerProfile[] = [];
      let after: WorkerProfileCursor | null = null;
      try {
        // Bounded: an org's provisioned profiles come from the operator's routes file.
        for (let page = 0; page < MAX_PICKER_PAGES; page++) {
          const r = await listWorkerProfiles({ org, namespace }, after, PROFILE_PAGE, { signal });
          if (!live() || r.status !== "ok") return;
          all.push(...(r.profiles ?? []));
          after = r.next_page ?? null;
          if (!after) break;
        }
        setProfiles(all);
      } catch {
        // The id fields stay; the preview's answer says what the server allows.
      }
    },
    [on, org, namespace],
  );
  return profiles;
}
