import { useId, useRef, useState } from "react";
import { Tabs } from "@clickhouse/click-ui/Tabs";
import {
  getNamespace,
  reregisterNamespace,
  setWriterProposals,
  deleteNamespace,
  type DocumentRulesOut,
  type MemoryProtection,
  type NamespaceInfo,
  type NamespaceRegisterFields,
  type RegisterResult,
} from "../api";
import type { MaintenanceRule } from "../api/admin";
import { type PrefixEdit, prefixesAfter } from "../api/documentRules";
import { useStore } from "../lib/state";
import { roleOnNamespace } from "../lib/namespaceRole";
import { administersNamespace, canUpdateNamespace, restrictedReason } from "../lib/namespaceUpdate";
import { useGrantRows } from "../lib/useGrantRows";
import { holdsDirectRow, loadingLine, manageLine, unreadLine } from "../lib/callReason";
import { toast, toastError } from "../components/Toast";
import { confirmAction } from "../components/ConfirmDialog";
import { useAbortableEffect } from "../lib/hooks";
import { oneOf } from "../lib/oneOf";
import { ApiError } from "../lib/errors";
import { refusalLine } from "../lib/errorWords";
import { Modal } from "../components/ui/Modal";
import { saveProtection } from "../lib/memoryProtection";
import { NAMESPACE_FIELD_LABELS } from "../lib/namespaceFields";
import { notApplied, NotAppliedError, requireApplied } from "../lib/notApplied";
import { Loading, SectionHeading } from "../components/ui";
import { TabTrigger } from "../components/ui/TabTrigger";
import type { BudgetAlertsHandle } from "./NamespaceBudgetAlerts";
import type { PolicyControlsHandle, RereadOr, ReviewPolicy, WriterProposals } from "./NamespacePolicyControls";
import { GeneralTab } from "./namespaceSettings/GeneralTab";
import type { Hold } from "./namespaceSettings/fields";
import { GovernanceTab } from "./namespaceSettings/GovernanceTab";
import { SettingRows } from "./namespaceSettings/SettingRows";
import { readOnlySections, SETTINGS_TAB_TITLE, tabsShown, type SettingsTab } from "./namespaceSettings/tabs";
import { VectorSearchTab } from "./namespaceSettings/VectorSearchTab";

// Compare all fields even if the server orders the keys or actions differently.
function scheduleKey(rule?: MaintenanceRule | null) {
  return rule ? JSON.stringify({ ...rule, actions: [...rule.actions].sort() }, Object.keys(rule).sort()) : "";
}

// What a turn-on of the review rule is told while a rollout is under way.
const ROLLOUT_UNFINISHED = "Not every replica enforces the policy yet. Try again when the rollout is done.";
// The server's words for a turn-on refused until every replica enforces the rule
// (server/identity/app/namespace.py).
const ROLLOUT_REFUSAL = "not every replica enforces the review policy";

interface Props {
  open: boolean;
  onOpenChange: (v: boolean) => void;
  org: string;
  namespace: string;
  /** A repository's name ("owner/name @ branch"), which its reasons name it by. */
  label?: string;
  /** The tab each opening starts on (a link's), or below admin the section it scrolls to;
   *  General by default. */
  initialTab?: SettingsTab;
}

/**
 * Namespace-level settings, on the General, Answers, Governance and Vector search tabs for
 * a caller who manages the namespace, a repository's included. Below that the dialog is one
 * pane with no tab bar: General with every field locked, then the vector search methods
 * of every class and scope, read-only. SEPARATE from MembersDialog so admins don't
 * accidentally flip namespace-wide knobs while doing per-person invitations.
 *
 * Members dialog = "people in this namespace + their roles"
 * Settings dialog = "what is this namespace"
 *
 * Both open from Namespaces in your org: Settings from a namespace's row menu for anyone
 * who holds a role on it, and from `?settings=open&settings_tab=` for the page namespace.
 */
export function NamespaceSettingsDialog({ open, onOpenChange, org, namespace, label, initialTab }: Props) {
  const whoami = useStore((s) => s.whoami);
  // A loaded row is kept with the (org, namespace) it was read for, so a row read for a
  // previous namespace is never shown under this one or used to build its save.
  const key = JSON.stringify([org, namespace]);
  const budgetAlertsRef = useRef<BudgetAlertsHandle>(null);
  const policyRef = useRef<PolicyControlsHandle>(null);
  const keyRef = useRef(key);
  keyRef.current = key;
  const [loaded, setLoaded] = useState<{ key: string; info: NamespaceInfo | null } | null>(null);
  const ns = loaded?.key === key ? loaded.info : null;
  const [descDraft, setDescDraft] = useState("");
  const [descDirty, setDescDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  // The cost-cap field's text while it is being edited, kept with the namespace it was typed
  // for; null (or another namespace's draft) shows the stored cap.
  const [capEdit, setCapEdit] = useState<{ key: string; text: string } | null>(null);
  const capDraft = capEdit?.key === key ? capEdit.text : null;
  const [captureConfidenceEdit, setCaptureConfidenceEdit] = useState<{ key: string; text: string } | null>(null);
  const captureConfidenceDraft = captureConfidenceEdit?.key === key ? captureConfidenceEdit.text : null;
  // The fields an older server answered a save without, until a later save of each is
  // applied: the dialog's warning names them all.
  const [unapplied, setUnapplied] = useState<readonly string[]>([]);
  // The open tab: local, since the dialog is not a route; each opening starts on
  // `initialTab`, a link's, else General.
  const [tab, setTab] = useState<SettingsTab>(initialTab ?? "general");
  // The tabs this opening showed: Answers reads every collection the caller reads and
  // Vector search the namespace's methods, so each mounts the first time it is shown, then
  // stays mounted with its draft.
  const [shown, setShown] = useState<readonly SettingsTab[]>([]);
  if (!shown.includes(tab)) setShown([...shown, tab]);
  const headingId = useId();
  const openKey = `${key}:${open}`;
  // Below admin the sections stack in one pane: a link's section is scrolled to, once an
  // opening.
  const scrolled = useRef<string | null>(null);
  const scrollTo = (el: HTMLElement | null) => {
    if (!el || scrolled.current === openKey) return;
    scrolled.current = openKey;
    el.scrollIntoView?.({ block: "start" });
  };

  useAbortableEffect(
    async (signal, live) => {
      // A draft never outlives the open session it was typed in: a close that delivers no
      // blur (overlay click, parent-driven close) must not bring it back on reopen.
      setCapEdit(null);
      setCaptureConfidenceEdit(null);
      setUnapplied([]);
      setTab(initialTab ?? "general");
      setShown([]);
      if (!open) return;
      const info = await getNamespace({ org, namespace }, { signal }).catch(() => null);
      if (!live()) return;
      setLoaded({ key, info });
      setDescDraft(info?.description || "");
      setDescDirty(false);
    },
    [open, org, namespace],
  );

  // The caller's grants: App's boot read, else this dialog's own (a restricted row's gate
  // wants the grant even under an admin claim). Null until read, and on a failed read.
  const grants = useGrantRows(org, open);
  const rows = grants.rows;
  // Repository mode: a code index shows only what applies to read-only source —
  // description, the join rule, danger zone.
  const isRepo = ns?.kind === "code";
  const restricted = ns?.classification === "restricted";
  // An admin of the namespace (`administersNamespace`: a restricted row by its own gate, a
  // repository by the repository's own role): it deletes the namespace, and alone reads and
  // changes its attribution opt-out list, which the owner completing the registration does
  // not. The settings also open to that owner (`canUpdateNamespace`).
  const admin = administersNamespace(whoami, rows, { org, namespace }, ns);
  const canManage = canUpdateNamespace(whoami, rows, { org, namespace }, ns);

  // A repository's admins are its maintainers, and it is named by its label.
  const name = isRepo ? (label ?? namespace) : namespace;
  const adminWord = isRepo ? "maintainer" : "admin";
  const needsAdmin = manageLine(
    whoami,
    holdsDirectRow(rows, namespace),
    isRepo,
    name,
    roleOnNamespace(whoami, rows, namespace),
  );

  // Why the fields are locked. While the grants or whoami are unread (or the read failed),
  // say so, never a role the caller may well hold. On a restricted row, from what its gate
  // finds missing: the token's parts, the direct grant, or both; with neither, the token is
  // scoped per namespace and the server decides.
  const unread = rows === null || !whoami;
  const lockedReason = restricted
    ? restrictedReason(grants, whoami, { org, namespace }, { name, adminWord, what: "its settings" })
    : unread
      ? grants.loading || !whoami
        ? loadingLine(name, namespace)
        : unreadLine(false, name)
      : needsAdmin;

  // The answer, or null for a save that failed and was said. A control that saves a field
  // a server a release behind may not know calls this and says itself that a field named in
  // `ignored_args` was not saved; every other control saves through `save`.
  const register = async (patch: Partial<NamespaceRegisterFields>): Promise<RegisterResult | null> => {
    if (!ns) return null;
    const savedKey = key;
    setSaving(true);
    try {
      let target = ns;
      let schedule = patch.proposal_policy?.maintenance;
      if (schedule) {
        const fresh = await getNamespace({ org, namespace });
        if (keyRef.current !== savedKey) return null;
        if (!fresh?.proposal_policy) throw new Error("Refresh the team settings before saving a schedule.");
        const current = fresh.proposal_policy.maintenance;
        if (schedule.mode === "paused" && current) {
          schedule = { ...current, mode: "paused" };
        } else if (scheduleKey(current) !== scheduleKey(ns.proposal_policy?.maintenance)) {
          setLoaded({ key: savedKey, info: fresh });
          throw new Error("Another administrator changed maintenance. Review the latest settings and try again.");
        }
        target = fresh;
        patch = { proposal_policy: { ...fresh.proposal_policy, maintenance: schedule } };
      }
      const answer = await reregisterNamespace({ org, namespace }, target, patch);
      // A field the server ignored was not saved: no success is said, and its draft stays.
      const missed = notApplied(answer, Object.keys(patch));
      const next = await getNamespace({ org, namespace });
      if (schedule && scheduleKey(next?.proposal_policy?.maintenance) !== scheduleKey(schedule)) {
        if (keyRef.current === savedKey && next) setLoaded({ key: savedKey, info: next });
        throw new Error("Loom could not confirm this maintenance schedule. Refresh the team settings.");
      }
      if (!missed.length) toast("Settings saved", "ok");
      // The dialog moved to another namespace while this save was in flight.
      if (keyRef.current !== savedKey) return answer;
      setLoaded({ key: savedKey, info: next });
      if (patch.description !== undefined && !missed.includes("description")) {
        setDescDraft(next?.description || "");
        setDescDirty(false);
      }
      if (patch.captured_conflict_confidence !== undefined && !missed.includes("captured_conflict_confidence")) {
        setCaptureConfidenceEdit(null);
      }
      return answer;
    } catch (e) {
      toastError("Save failed", e);
      return null;
    } finally {
      setSaving(false);
    }
  };
  // Saves `patch` and returns the fields the server answered without, whose drafts stay
  // under the dialog's warning; none for a save that was applied, failed or answered after
  // the dialog moved on.
  const save = async (patch: Partial<NamespaceRegisterFields>): Promise<string[]> => {
    const savedKey = key;
    const answer = await register(patch);
    if (!answer || keyRef.current !== savedKey) return [];
    const sent = Object.keys(patch);
    const missed = notApplied(answer, sent);
    setUnapplied((held) => [...held.filter((f) => !sent.includes(f)), ...missed]);
    return missed;
  };

  // A rule's own save (`send` answers whether the rule is stored): a refusal is answered in
  // words for the control to show beside its Select, and the row is read again either way,
  // so the Select shows what is stored.
  const saveRule = async (
    rule: Partial<NamespaceInfo>,
    send: (row: NamespaceInfo) => Promise<boolean>,
  ): Promise<string | null> => {
    if (!ns) return null;
    setSaving(true);
    let refused: string | null = null;
    let stored = false;
    try {
      stored = await send(ns);
    } catch (e) {
      // A 503 has other causes too (a store that did not answer, a busy pool): only the
      // rollout refusal is worded here.
      if (e instanceof ApiError && e.status === 503 && e.serverMessage.startsWith(ROLLOUT_REFUSAL))
        refused = ROLLOUT_UNFINISHED;
      else refused = refusalLine(e);
    }
    await rereadOr(stored ? rule : {});
    setSaving(false);
    return refused;
  };
  const saveWriterProposals = (value: WriterProposals) =>
    saveRule({ writer_proposals: value }, async (row) => {
      const result = await setWriterProposals({ org, namespace }, row, value);
      const fields = ["writer_proposals"];
      const opts = { labels: NAMESPACE_FIELD_LABELS, governance: true };
      requireApplied("namespace.register", result, fields, opts);
      if (result.writer_proposals !== value) throw new NotAppliedError("namespace.register", fields, opts);
      toast("Settings saved", "ok");
      return true;
    });
  const saveReviewPolicy = (value: ReviewPolicy) =>
    saveRule({ review_policy: value }, async (row) => {
      await reregisterNamespace({ org, namespace }, row, { review_policy: value });
      toast("Settings saved", "ok");
      return true;
    });
  const saveMemoryProtection = (value: MemoryProtection) =>
    saveRule({ memory_protection: value }, (row) => saveProtection({ org, namespace }, row, value));

  // A document rule's own save, as the review rule's: the refusal's words for the control,
  // and the row read again either way. `change` builds the fields from the row read just
  // before, which the call re-registers: a prefix list replaces the stored one, and one built
  // on the dialog's copy would drop a prefix another admin set since. Null sends nothing.
  const saveDocumentRules = async (
    change: (held: DocumentRulesOut | null) => Partial<NamespaceRegisterFields> | null,
  ): Promise<string | null> => {
    if (!ns) return null;
    const savedKey = key;
    setSaving(true);
    let refused: string | null = null;
    try {
      const stored = await getNamespace({ org, namespace });
      const patch = stored && change(stored.document_rules ?? null);
      if (stored && patch) {
        const r = await reregisterNamespace({ org, namespace }, stored, patch);
        // A server a release behind names the document rule fields among those it ignored.
        requireApplied("namespace.register", r, Object.keys(patch), { labels: NAMESPACE_FIELD_LABELS });
        toast("Settings saved", "ok");
      }
    } catch (e) {
      refused = refusalLine(e);
    }
    const next = await getNamespace({ org, namespace }).catch(() => ns);
    setSaving(false);
    if (keyRef.current === savedKey) setLoaded({ key: savedKey, info: next });
    return refused;
  };

  // The namespace read again after a save; the dialog shows it unless it moved on.
  const reread = async () => {
    const savedKey = key;
    const next = await getNamespace({ org, namespace });
    if (keyRef.current === savedKey) setLoaded({ key: savedKey, info: next });
    return next;
  };
  const rereadOr: RereadOr = async (stored) => {
    setLoaded((held) => (held?.info && held.key === key ? { key, info: { ...held.info, ...stored } } : held));
    await reread().catch(() => undefined);
  };

  // A setting row's save holds the lock every save here holds: namespace.register sends
  // back every setting it read, so a save that overlapped another could undo it.
  const hold: Hold = async (run) => {
    setSaving(true);
    try {
      return await run();
    } finally {
      setSaving(false);
    }
  };

  const editPrefixes = (edit: PrefixEdit) =>
    saveDocumentRules((held) => {
      const next = prefixesAfter(held, edit);
      return next ? { protected_prefixes: next } : null;
    });

  // Blur (and Enter, which blurs) commits a finite non-negative cap that differs from the
  // stored one; anything else — empty, partial, negative — reverts without a request.
  const commitCap = async () => {
    if (capDraft === null || !ns) return;
    const v = Number(capDraft);
    // A cap the server answered without stays typed under the dialog's warning.
    if (capDraft.trim() !== "" && Number.isFinite(v) && v >= 0 && v !== (ns.daily_cost_cap_usd ?? 0)) {
      if ((await save({ daily_cost_cap_usd: v })).length) return;
    }
    setCapEdit(null);
  };

  const commitCaptureConfidence = async () => {
    if (captureConfidenceDraft === null || !ns) return;
    const value = Number(captureConfidenceDraft);
    if (
      captureConfidenceDraft.trim() !== "" &&
      Number.isFinite(value) &&
      value >= 0.5 &&
      value <= 1 &&
      value !== (ns.captured_conflict_confidence ?? 0.98)
    ) {
      if ((await save({ captured_conflict_confidence: value })).length) return;
    }
    setCaptureConfidenceEdit(null);
  };

  const onDelete = async () => {
    if (
      !(await confirmAction({
        title: `Delete namespace "${namespace}"?`,
        message:
          "The namespace is deactivated. Existing memories and grants stay queryable for forensics. To erase its data, switch to it and use Erase data on Holds and erasures → Erasures before you delete it.",
        confirmLabel: "Delete namespace",
        danger: true,
      }))
    )
      return;
    setSaving(true);
    try {
      const r = await deleteNamespace({ org, namespace });
      if (r.deleted) {
        toast(`Deleted ${namespace}`, "ok");
        onOpenChange(false);
        setTimeout(() => location.reload(), 600);
      } else {
        toast(`Namespace already inactive or not found`, "info");
      }
    } catch (e) {
      toastError("Delete failed", e);
    } finally {
      setSaving(false);
    }
  };

  const locked = !canManage || saving;
  const subject = { kind: "namespace", org, namespace } as const;
  const tabs = tabsShown(subject, canManage);
  const stacked = readOnlySections(subject, canManage);
  // Below admin every section shows at once, so none waits for a tab to be shown.
  const mounted = (t: SettingsTab) => tabs.length === 0 || shown.includes(t);
  const body = (t: SettingsTab, info: NamespaceInfo) => {
    if (t === "answers")
      return mounted(t) ? (
        <SettingRows
          key={`answers:${openKey}`}
          tab="answers"
          subject={subject}
          info={info}
          admin={admin}
          locked={locked}
          reread={reread}
          hold={hold}
        />
      ) : null;
    if (t === "governance")
      return (
        <GovernanceTab
          key={`governance:${openKey}`}
          subject={subject}
          info={info}
          admin={admin}
          locked={locked}
          reread={reread}
          hold={hold}
          repository={isRepo}
        />
      );
    if (t === "vector_search")
      return mounted(t) ? (
        <VectorSearchTab key={`vector:${openKey}`} org={org} namespace={namespace} readOnly={!canManage} />
      ) : null;
    return (
      <GeneralTab
        org={org}
        namespace={namespace}
        ns={info}
        isRepo={isRepo}
        canManage={canManage}
        admin={admin}
        saving={saving}
        locked={locked}
        lockedReason={lockedReason}
        openKey={openKey}
        description={{
          draft: descDraft,
          dirty: descDirty,
          edit: (value) => {
            setDescDraft(value);
            setDescDirty(value !== (info.description || ""));
          },
        }}
        cap={{ draft: capDraft, edit: (text) => setCapEdit({ key, text }), commit: commitCap }}
        captureConfidence={{
          draft: captureConfidenceDraft,
          edit: (text) => setCaptureConfidenceEdit({ key, text }),
          commit: commitCaptureConfidence,
        }}
        budgetAlertsRef={budgetAlertsRef}
        policyRef={policyRef}
        unapplied={unapplied}
        save={save}
        register={register}
        saveWriterProposals={saveWriterProposals}
        saveReviewPolicy={saveReviewPolicy}
        saveMemoryProtection={saveMemoryProtection}
        saveDocumentRules={saveDocumentRules}
        editPrefixes={editPrefixes}
        reread={reread}
        rereadOr={rereadOr}
        hold={hold}
        onDelete={() => void onDelete()}
      />
    );
  };

  return (
    <Modal
      open={open}
      onOpenChange={onOpenChange}
      title={`Settings · ${namespace}`}
      className="w-full max-w-[600px]"
      onEscapeKeyDown={(e) => {
        // Escape while editing a number restores it; the next Escape closes the dialog.
        const cancelledBudgetDraft = budgetAlertsRef.current?.cancelDrafts() ?? false;
        const cancelledPolicyDraft = policyRef.current?.cancelDrafts() ?? false;
        if (capDraft === null && !cancelledBudgetDraft && !cancelledPolicyDraft) return;
        e.preventDefault();
        setCapEdit(null);
      }}
    >
      {!ns && <Loading label="Loading namespace settings" />}
      {ns &&
        (tabs.length > 0 ? (
          <Tabs value={tab} onValueChange={(v) => setTab(oneOf(tabs, v) ?? "general")}>
            <Tabs.TriggersList className="mb-4" aria-label="Settings">
              {tabs.map((t) => (
                <TabTrigger key={t} value={t}>
                  {SETTINGS_TAB_TITLE[t]}
                </TabTrigger>
              ))}
            </Tabs.TriggersList>
            {/* Every tab stays mounted, Answers and Vector search from the first time each is
                shown, the inactive ones hidden: a tab switch reads nothing again and keeps what
                a tab read and its unsaved drafts. */}
            {tabs.map((t) => (
              <Tabs.Content key={t} value={t} forceMount className="data-[state=inactive]:hidden">
                {body(t, ns)}
              </Tabs.Content>
            ))}
          </Tabs>
        ) : (
          // Below admin: one pane, its sections stacked, each read-only.
          <div className="space-y-6">
            {stacked.map((t) => (
              <section
                key={t}
                aria-labelledby={`${headingId}-${t}`}
                ref={t === initialTab && t !== "general" ? scrollTo : undefined}
              >
                <SectionHeading label={SETTINGS_TAB_TITLE[t]} level={3} id={`${headingId}-${t}`} />
                {body(t, ns)}
              </section>
            ))}
          </div>
        ))}
    </Modal>
  );
}
