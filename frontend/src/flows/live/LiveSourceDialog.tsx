/**
 * Add a live source, edit one (a re-add that sends only what changed) or rotate its
 * credential. A mapped source names its source worker and live profile in place of a host
 * and a credential. The server runs the source's checklist inside the call, up to 60 s, and
 * registers nothing when an item fails: the dialog then lists the items, the server's
 * sentences as they are, and keeps every field but the credential. The credential lives in
 * this dialog's state alone and is cleared as it is sent; it never reaches the address,
 * storage or an error line. A tier other than the deployment's asks for an override reason
 * once the deployment's tier is known: from the source's tier check, or from the server's
 * refusal of a save without one. A save that a server a release behind stored without its
 * tier fails, and the dialog stays open.
 */
import { useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { PasswordField } from "@clickhouse/click-ui/PasswordField";
import { Select } from "@clickhouse/click-ui/Select";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  addLiveSource,
  rotateLiveSource,
  type LiveCheckItem,
  type LiveMatcher,
  type LiveSourceAddBody,
  type LiveSourceRow,
  type PromqlOptions,
} from "../../api/live";
import { Alert } from "../../components/ui/Alert";
import { BusyButton } from "../../components/ui/BusyButton";
import { fieldError } from "../../components/ui/fieldError";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { Summary } from "../../components/ui/Summary";
import { LIVE_TIER_HINT, tierNeedsReason, tierRefusal } from "../../lib/environmentTiers";
import { refusalLine } from "../../lib/errorWords";
import { useMounted } from "../../lib/hooks";
import { NotAppliedError, requireApplied } from "../../lib/notApplied";
import {
  AD_HOC_OFF,
  ADDED_ENGINES,
  addBody,
  advancedLimits,
  ATTEST_LABEL,
  ATTEST_LINE,
  ATTEST_ONLY_LABEL,
  AUTH_LABELS,
  changedFields,
  CHECKING,
  emptyForm,
  ENGINE_DEFAULTS,
  formOf,
  formProblems,
  KEEP_CREDENTIAL,
  LIMIT_DEFAULTS,
  LIMIT_LABELS,
  MAPPED_LABELS,
  MAPPED_LINE,
  mappedProblems,
  MATCHER_OPS,
  MATCHERS_LINE,
  MAY_HAVE_FINISHED,
  NOTHING_REGISTERED,
  OLD_CREDENTIAL_KEPT,
  PROMQL_CAPS,
  refusalChecks,
  refusalReason,
  ROTATE_LOGIN_LINE,
  sentTierFields,
  tableShape,
  takesClickHouseFields,
  TIER_FIELD_LABELS,
  TIER_NOT_STORED_THEN,
  tierReasonField,
  unanswered,
  VALUE_COLUMNS_LINE,
  withEngine,
  type LiveSourceForm,
} from "../../lib/liveSources";
import { CheckItems } from "../../views/live/LiveParts";
import { TierField } from "../TierField";

type Ns = { org: string; namespace: string };

export interface LiveSourceDialogProps {
  id: Ns;
  mode: "add" | "edit" | "rotate";
  /** The source an edit or a rotate changes. */
  row?: LiveSourceRow;
  /** Reads the list again; answers its rows, or null when the read failed. */
  reload: () => Promise<LiveSourceRow[] | null>;
  onClose: () => void;
  /** The source was registered or changed: the tab reads the list and opens it. */
  onSaved: (name: string) => void;
}

const TITLES = { add: "Add live source", edit: "Edit live source", rotate: "Rotate credential" } as const;
const SUBMIT = { add: "Add", edit: "Save", rotate: "Rotate" } as const;

export function LiveSourceDialog({ id, mode, row, reload, onClose, onSaved }: LiveSourceDialogProps) {
  const ids = useId();
  const mounted = useMounted();
  const [form, setForm] = useState<LiveSourceForm>(() => (row && mode === "edit" ? formOf(row) : emptyForm()));
  // Rotate's own two fields.
  const [login, setLogin] = useState(row?.login ?? "");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [checks, setChecks] = useState<LiveCheckItem[] | null>(null);
  const [credentialError, setCredentialError] = useState<string | null>(null);
  const [shown, setShown] = useState(false);
  // The deployment's tier, as the source's tier check or a tier refusal named it: a tier
  // that differs from it asks for an override reason. "" while not known, or none is set.
  const [deploymentTier, setDeploymentTier] = useState(row?.tier_check?.deployment_tier ?? "");
  const set = <K extends keyof LiveSourceForm>(key: K, value: LiveSourceForm[K]) =>
    setForm((f) => ({ ...f, [key]: value }));
  const setObject = (i: number, patch: Partial<LiveSourceForm["objects"][number]>) =>
    setForm((f) => ({ ...f, objects: f.objects.map((o, j) => (j === i ? { ...o, ...patch } : o)) }));
  const setPromql = (patch: Partial<PromqlOptions>) => setForm((f) => ({ ...f, promql: { ...f.promql, ...patch } }));
  const setMatchers = (edit: (ms: LiveMatcher[]) => LiveMatcher[]) =>
    setForm((f) => ({ ...f, promql: { ...f.promql, enforced_matchers: edit(f.promql.enforced_matchers) } }));
  const setMatcher = (i: number, patch: Partial<LiveMatcher>) =>
    setMatchers((ms) => ms.map((m, j) => (j === i ? { ...m, ...patch } : m)));

  const promql = form.engine === "promql";
  const mapped = form.engine === "mapped";
  const problems = formProblems(form);
  const mappedIssues = mapped ? mappedProblems(form) : null;
  const hasProblem =
    mode !== "rotate" &&
    (!!problems.port ||
      problems.objects.some((p) => p !== null) ||
      problems.matchers.some((p) => p !== null) ||
      !!problems.valueColumns ||
      !!problems.filters ||
      (mappedIssues !== null && Object.values(mappedIssues).some((p) => p !== null)));
  // A PromQL source signs in with a login only for basic auth, and with no credential at all
  // for none; a mapped one's source worker holds every upstream credential.
  const showsLogin = !mapped && (!promql || form.promql.auth === "basic");
  const showsCredential = !mapped && (!promql || form.promql.auth !== "none");
  const override = mode === "edit" ? row?.tier_check?.override : null;
  const reason = tierReasonField(form, tierNeedsReason(form.tier, deploymentTier, override));
  const changes = mode === "edit" && row ? { ...changedFields(row, form), ...reason } : null;
  const unchanged = changes !== null && Object.keys(changes).length === 0;
  const defaults = ENGINE_DEFAULTS[form.engine] ?? {};
  const clickhouseFields = takesClickHouseFields(form.engine);
  const name = row?.name ?? form.name.trim();
  const offWhy = row?.ad_hoc_sql_off ? AD_HOC_OFF[row.ad_hoc_sql_off] : null;

  // A server a release behind stores an add or an edit without its tier fields and names
  // them in `ignored_args`. The source then takes the deployment's tier, which may let it
  // serve where the tier chosen would not, so the save shows as failed.
  const save = (body: LiveSourceAddBody) =>
    addLiveSource(body).then((answer) =>
      requireApplied("live.source.add", answer, sentTierFields(body), {
        governance: true,
        stored: mode === "add" ? "Added" : "Saved",
        labels: TIER_FIELD_LABELS,
        then: TIER_NOT_STORED_THEN,
      }),
    );

  const send = () => {
    const credential = form.credential;
    if (mode === "rotate" && row) {
      const typed = login.trim();
      return rotateLiveSource({
        ...id,
        name: row.name,
        credential,
        ...(typed !== (row.login ?? "") ? { login: typed } : {}),
      });
    }
    if (mode === "edit" && row) return save({ ...id, name: row.name, ...changes });
    return save({ ...id, ...addBody(form), ...reason });
  };

  const submit = async () => {
    if (busy) return;
    if (hasProblem) {
      setShown(true);
      return;
    }
    setBusy(true);
    setError(null);
    setChecks(null);
    setCredentialError(null);
    const before = row ? { generation: row.generation, checked_at: row.checked_at } : null;
    const call = send();
    // Sent: the credential leaves the dialog's state at once.
    set("credential", "");
    try {
      const answer = await call;
      if (mounted.current) onSaved(answer.name);
    } catch (e) {
      if (!mounted.current) return;
      // A tier refusal of an add or an edit: the tier field can answer it. A rotate has no
      // tier field, so it reads the server's words, which say what comes first.
      const tiers = mode === "rotate" ? null : tierRefusal(e);
      if (e instanceof NotAppliedError) {
        // Stored without its tier: the list read again shows the source as it now is.
        void reload();
        setError(e.message);
      } else if (unanswered(e)) {
        // The server may have finished: the list read again says whether it did.
        const now = (await reload())?.find((r) => r.name === name);
        if (!mounted.current) return;
        const moved = before
          ? !!now && (now.generation !== before.generation || now.checked_at !== before.checked_at)
          : !!now;
        setError(moved ? MAY_HAVE_FINISHED : refusalLine(e));
      } else if (refusalReason(e) === "checklist") {
        setChecks(refusalChecks(e) ?? []);
        setError(mode === "rotate" ? OLD_CREDENTIAL_KEPT : NOTHING_REGISTERED);
      } else if (refusalReason(e) === "credential_required") {
        setCredentialError(refusalLine(e));
      } else if (tiers) {
        // A tier that differs from the deployment's: the alert names both tiers, and the
        // tier field now asks for the override reason.
        setDeploymentTier(tiers.deploymentTier);
        setError(tiers.text);
      } else {
        setError(refusalLine(e));
      }
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  const credentialField = (
    <div>
      <PasswordField
        id={`${ids}-credential`}
        label="Credential"
        value={form.credential}
        onChange={(v) => set("credential", v)}
        autoComplete="new-password"
        {...fieldError(`${ids}-credential-error`, credentialError)}
      />
      {mode === "edit" && <p className="m-0 mt-1 text-xs text-text-muted">{KEEP_CREDENTIAL}</p>}
    </div>
  );

  return (
    <Modal
      open
      onOpenChange={(open) => !open && !busy && onClose()}
      title={TITLES[mode]}
      description={mode === "add" ? undefined : name}
      className="w-full max-w-[640px]"
    >
      <form
        aria-label={TITLES[mode]}
        onSubmit={(e) => {
          e.preventDefault();
          void submit();
        }}
      >
        <div className="space-y-4">
          {mode === "rotate" ? (
            <>
              {credentialField}
              <div>
                <TextField id={`${ids}-login`} label="Login" value={login} onChange={setLogin} />
                <p className="m-0 mt-1 text-xs text-text-muted">{ROTATE_LOGIN_LINE}</p>
              </div>
            </>
          ) : (
            <>
              <div className="grid gap-3 sm:grid-cols-2">
                {mode === "add" && (
                  <TextField
                    id={`${ids}-name`}
                    label="Name"
                    value={form.name}
                    onChange={(v) => set("name", v)}
                    required
                  />
                )}
                {mode === "add" && (
                  <Select
                    id={`${ids}-engine`}
                    label="Engine"
                    value={form.engine}
                    onSelect={(v) => setForm((f) => withEngine(f, v))}
                  >
                    {ADDED_ENGINES.map((e) => (
                      <Select.Item key={e.engine} value={e.engine}>
                        {e.label}
                      </Select.Item>
                    ))}
                  </Select>
                )}
                {mapped && mappedIssues && (
                  <>
                    <TextField
                      id={`${ids}-worker`}
                      label={MAPPED_LABELS.workerId}
                      value={form.workerId}
                      onChange={(v) => set("workerId", v)}
                      {...fieldError(`${ids}-worker-error`, shown ? mappedIssues.workerId : null)}
                    />
                    <TextField
                      id={`${ids}-profile`}
                      label={MAPPED_LABELS.profileDigest}
                      value={form.profileDigest}
                      onChange={(v) => set("profileDigest", v)}
                      {...fieldError(`${ids}-profile-error`, shown ? mappedIssues.profileDigest : null)}
                    />
                    <TextField
                      id={`${ids}-account-profile`}
                      label={MAPPED_LABELS.accountProfileDigest}
                      value={form.accountProfileDigest}
                      onChange={(v) => set("accountProfileDigest", v)}
                      {...fieldError(`${ids}-account-profile-error`, shown ? mappedIssues.accountProfileDigest : null)}
                    />
                  </>
                )}
                {!mapped && (
                  <>
                    <TextField id={`${ids}-host`} label="Host" value={form.host} onChange={(v) => set("host", v)} />
                    <TextField
                      id={`${ids}-port`}
                      label="Port"
                      value={form.port}
                      onChange={(v) => set("port", v)}
                      placeholder={defaults.port != null ? String(defaults.port) : undefined}
                      inputMode="numeric"
                      {...fieldError(`${ids}-port-error`, shown ? problems.port : null)}
                    />
                  </>
                )}
                {!promql && !mapped && (
                  <TextField
                    id={`${ids}-database`}
                    label="Database"
                    value={form.database}
                    onChange={(v) => set("database", v)}
                    placeholder={defaults.database}
                  />
                )}
                {promql && (
                  <div>
                    <Select
                      value={form.promql.auth}
                      onSelect={(v) => setPromql({ auth: v as PromqlOptions["auth"] })}
                      label="Auth"
                    >
                      {Object.entries(AUTH_LABELS).map(([auth, label]) => (
                        <Select.Item key={auth} value={auth}>
                          {label}
                        </Select.Item>
                      ))}
                    </Select>
                  </div>
                )}
                {showsLogin && (
                  <TextField id={`${ids}-login`} label="Login" value={form.login} onChange={(v) => set("login", v)} />
                )}
                {showsCredential && credentialField}
              </div>
              {mapped && mappedIssues ? (
                <>
                  <p className="m-0 text-xs text-text-muted">{MAPPED_LINE}</p>
                  <TextAreaField
                    id={`${ids}-placement`}
                    label={MAPPED_LABELS.placementValues}
                    value={form.placementValues}
                    onChange={(v) => set("placementValues", v)}
                    rows={2}
                    {...fieldError(`${ids}-placement-error`, shown ? mappedIssues.placementValues : null)}
                  />
                </>
              ) : (
                <Checkbox label="Use TLS" checked={form.secure} onCheckedChange={(v) => set("secure", v === true)} />
              )}
              {mapped ? null : promql ? (
                <>
                  <div className="grid gap-3 sm:grid-cols-2">
                    <TextField
                      id={`${ids}-path-prefix`}
                      label="Path prefix"
                      placeholder="/prometheus"
                      value={form.promql.path_prefix}
                      onChange={(v) => setPromql({ path_prefix: v })}
                    />
                    <span />
                    <TextField
                      id={`${ids}-tenant-header`}
                      label="Tenant header"
                      placeholder="X-Scope-OrgID"
                      value={form.promql.tenant_header}
                      onChange={(v) => setPromql({ tenant_header: v })}
                    />
                    <TextField
                      id={`${ids}-tenant-value`}
                      label="Tenant value"
                      value={form.promql.tenant_value}
                      onChange={(v) => setPromql({ tenant_value: v })}
                    />
                  </div>
                  <fieldset className="m-0 space-y-2 border-0 p-0">
                    <legend className="text-sm font-medium">Enforced matchers</legend>
                    <p className="m-0 text-xs text-text-muted">{MATCHERS_LINE}</p>
                    {form.promql.enforced_matchers.map((m, i) => (
                      <div key={i} className="flex flex-wrap items-end gap-3">
                        <div className="min-w-[10rem] flex-1">
                          <TextField
                            id={`${ids}-matcher-${i}-label`}
                            label={`Matcher ${i + 1} label`}
                            value={m.label}
                            onChange={(v) => setMatcher(i, { label: v })}
                            {...fieldError(`${ids}-matcher-${i}-error`, shown ? problems.matchers[i] : null)}
                          />
                        </div>
                        <div className="w-24">
                          <Select
                            value={m.op}
                            onSelect={(v) => setMatcher(i, { op: v as LiveMatcher["op"] })}
                            triggerProps={{ "aria-label": `Matcher ${i + 1} operator` }}
                          >
                            {MATCHER_OPS.map((op) => (
                              <Select.Item key={op} value={op}>
                                {op}
                              </Select.Item>
                            ))}
                          </Select>
                        </div>
                        <div className="min-w-[10rem] flex-1">
                          <TextField
                            id={`${ids}-matcher-${i}-value`}
                            label={`Matcher ${i + 1} value`}
                            value={m.value}
                            onChange={(v) => setMatcher(i, { value: v })}
                          />
                        </div>
                        <Button
                          type="secondary"
                          htmlType="button"
                          aria-label={`Remove matcher ${i + 1}`}
                          onClick={() => setMatchers((ms) => ms.filter((_, j) => j !== i))}
                        >
                          Remove
                        </Button>
                      </div>
                    ))}
                    <Button
                      type="secondary"
                      htmlType="button"
                      onClick={() => setMatchers((ms) => [...ms, { label: "", op: "=", value: "" }])}
                    >
                      Add matcher
                    </Button>
                  </fieldset>
                  <fieldset className="m-0 border-0 p-0">
                    <legend className="text-sm font-medium">Caps</legend>
                    <div className="grid gap-3 sm:grid-cols-2">
                      {PROMQL_CAPS.map((f) => (
                        <TextField
                          key={f}
                          id={`${ids}-limit-${f}`}
                          label={LIMIT_LABELS[f]}
                          value={form.limits[f]}
                          placeholder={String(LIMIT_DEFAULTS[f])}
                          inputMode="decimal"
                          onChange={(v) => set("limits", { ...form.limits, [f]: v })}
                        />
                      ))}
                    </div>
                  </fieldset>
                </>
              ) : (
                <fieldset className="m-0 space-y-2 border-0 p-0">
                  <legend className="text-sm font-medium">Tables</legend>
                  {clickhouseFields && <p className="m-0 text-xs text-text-muted">{ATTEST_LINE}</p>}
                  {form.objects.map((o, i) => (
                    <div key={i} className="flex flex-wrap items-end gap-3">
                      <div className="min-w-[14rem] flex-1">
                        <TextField
                          id={`${ids}-object-${i}`}
                          label={o.attestOnly ? ATTEST_ONLY_LABEL : `Table ${i + 1}`}
                          placeholder={tableShape(form.engine)}
                          value={o.table}
                          onChange={(v) => setObject(i, { table: v })}
                          {...fieldError(`${ids}-object-${i}-error`, shown ? problems.objects[i] : null)}
                        />
                      </div>
                      {!o.attestOnly && clickhouseFields && (
                        <Checkbox
                          label={ATTEST_LABEL}
                          checked={o.attested}
                          onCheckedChange={(v) => setObject(i, { attested: v === true })}
                        />
                      )}
                      <Button
                        type="secondary"
                        htmlType="button"
                        aria-label={`Remove ${o.table.trim() || `table ${i + 1}`}`}
                        onClick={() => setForm((f) => ({ ...f, objects: f.objects.filter((_, j) => j !== i) }))}
                      >
                        Remove
                      </Button>
                    </div>
                  ))}
                  <div className="flex flex-wrap gap-2">
                    <Button
                      type="secondary"
                      htmlType="button"
                      onClick={() =>
                        setForm((f) => ({
                          ...f,
                          objects: [...f.objects, { table: "", attested: false, attestOnly: false }],
                        }))
                      }
                    >
                      Add table
                    </Button>
                    {clickhouseFields && (
                      <Button
                        type="secondary"
                        htmlType="button"
                        onClick={() =>
                          setForm((f) => ({
                            ...f,
                            objects: [...f.objects, { table: "", attested: true, attestOnly: true }],
                          }))
                        }
                      >
                        Add a physical table under a view
                      </Button>
                    )}
                  </div>
                </fieldset>
              )}
              <TierField
                id={`${ids}-tier`}
                value={form.tier}
                onValue={(v) => set("tier", v)}
                reason={form.tierReason}
                onReason={(v) => set("tierReason", v)}
                admin
                namespace={id.namespace}
                deploymentTier={deploymentTier}
                override={override}
                hint={LIVE_TIER_HINT}
              />
              <details className="rounded-lg border border-border">
                <Summary className="px-3 py-2.5 text-sm">Advanced</Summary>
                <div className="space-y-3 px-3 pb-3">
                  <div className="grid gap-3 sm:grid-cols-2">
                    {advancedLimits(form.engine).map((f) => (
                      <TextField
                        key={f}
                        id={`${ids}-limit-${f}`}
                        label={LIMIT_LABELS[f]}
                        value={form.limits[f]}
                        placeholder={String(LIMIT_DEFAULTS[f])}
                        inputMode="decimal"
                        onChange={(v) => set("limits", { ...form.limits, [f]: v })}
                      />
                    ))}
                  </div>
                  {clickhouseFields && (
                    <>
                      <TextAreaField
                        id={`${ids}-replicas`}
                        label="Replica hosts (one per line)"
                        value={form.replicaHosts}
                        onChange={(v) => set("replicaHosts", v)}
                        rows={2}
                      />
                      <TextAreaField
                        id={`${ids}-filters`}
                        label="Required filters (one db.table: column per line)"
                        value={form.requiredFilters}
                        onChange={(v) => set("requiredFilters", v)}
                        rows={2}
                        {...fieldError(`${ids}-filters-error`, shown ? problems.filters : null)}
                      />
                      <div>
                        <TextAreaField
                          id={`${ids}-values`}
                          label="Value columns (one db.table.column per line)"
                          value={form.valueColumns}
                          onChange={(v) => set("valueColumns", v)}
                          rows={2}
                          {...fieldError(`${ids}-values-error`, shown ? problems.valueColumns : null)}
                        />
                        <p className="m-0 mt-1 text-xs text-text-muted">{VALUE_COLUMNS_LINE}</p>
                      </div>
                    </>
                  )}
                  {!mapped && (
                    <div className="flex flex-wrap items-center gap-2">
                      <Checkbox
                        label={promql ? "Ad hoc PromQL" : "Ad hoc SQL"}
                        checked={form.adHocSql}
                        disabled={offWhy !== null}
                        onCheckedChange={(v) => set("adHocSql", v === true)}
                      />
                      {offWhy && <span className="text-xs text-text-muted">{offWhy}</span>}
                    </div>
                  )}
                </div>
              </details>
            </>
          )}
          {/* Mounted before it has text, so the line is announced. */}
          <div role="status" className="text-sm text-text-muted">
            {busy ? CHECKING : ""}
          </div>
          {error && <Alert role="alert" state="danger" text={error} />}
          {checks && checks.length > 0 && <CheckItems checks={checks} />}
        </div>
        <ModalFooter>
          <Button type="secondary" htmlType="button" disabled={busy} onClick={onClose}>
            Cancel
          </Button>
          <BusyButton
            type="primary"
            htmlType="submit"
            busy={busy}
            disabled={unchanged || (mode === "rotate" && !form.credential) || (mode === "add" && !form.name.trim())}
          >
            {SUBMIT[mode]}
          </BusyButton>
        </ModalFooter>
      </form>
    </Modal>
  );
}
