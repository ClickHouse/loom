import { forwardRef, useEffect, useImperativeHandle, useRef, useState, type ReactNode } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { NumberField } from "@clickhouse/click-ui/NumberField";
import { Select } from "@clickhouse/click-ui/Select";
import {
  type CleanUpAuto,
  getNamespace,
  type MemoryProtection,
  type NamespaceInfo,
  type NamespaceRegisterFields,
  type ProposalPolicy,
  type ProtectedCounts,
} from "../api";
import { readCleanUp } from "../api/cleanUp";
import { useAbortableEffect } from "../lib/hooks";
import {
  COUNTING,
  PROTECTION_COVERS,
  protectionEffect,
  protectionReason,
  setsProtection,
  TURNING_ON,
  useTurningOn,
  watchTurnOn,
} from "../lib/memoryProtection";
import { NAMESPACE_FIELD_LABELS } from "../lib/namespaceFields";
import { oneOf } from "../lib/oneOf";
import { notAPerson } from "../lib/reviewPolicy";
import { useStore } from "../lib/state";
import { CuratorMaintenance } from "./CuratorMaintenance";
import { TeamPromotionEditor } from "./TeamPromotionEditor";
import { NotServed } from "./namespaceSettings/NotServed";
import { fieldServed } from "./namespaceSettings/tabs";

/** The review rules `namespace.register` takes. */
export type WriterProposals = NonNullable<NamespaceRegisterFields["writer_proposals"]>;
export type ReviewPolicy = NonNullable<NamespaceRegisterFields["review_policy"]>;

/** Shows `stored`, the fields a save is known to have stored, on the row the dialog has, then
 *  reads the namespace again and shows that. A read that fails leaves the first. */
export type RereadOr = (stored: Partial<NamespaceInfo>) => Promise<void>;

interface Props {
  org: string;
  admin: boolean;
  namespace: NamespaceInfo;
  locked: boolean;
  /** Why the dialog is locked for the caller; null for a caller who may change it. */
  lockedReason: string | null;
  /** Saves the patch: the fields the server answered without, whose drafts stay typed. */
  save: (patch: Partial<NamespaceRegisterFields>) => Promise<string[]>;
  /** Saves the review rule and reads the row again: the refusal's words, or null once saved. */
  saveWriterProposals: (value: WriterProposals) => Promise<string | null>;
  saveReviewPolicy: (value: ReviewPolicy) => Promise<string | null>;
  /** The same for the protection rule; null also for a turn-on that waits. */
  saveMemoryProtection: (value: MemoryProtection) => Promise<string | null>;
  rereadOr: RereadOr;
}

export interface PolicyControlsHandle {
  cancelDrafts: () => boolean;
}

// What a namespace with no stored policy runs with.
const DEFAULT_POLICY: ProposalPolicy = { mode: "manual", min_passes: 2, max_fails: 0, reject_after_fails: 0 };

type Count = "min_passes" | "max_fails" | "reject_after_fails";
// The range the server takes for each count.
const LOWEST: Record<Count, number> = { min_passes: 1, max_fails: 0, reject_after_fails: 0 };
const HIGHEST = 1000;
const NO_DRAFTS: Record<Count, string | null> = { min_passes: null, max_fails: null, reject_after_fails: null };

// The stored sweep is true, false or null; a Select's values are strings.
const SWEEP = [
  ["inherit", "Let Loom decide", null],
  ["always", "Always", true],
  ["never", "Never", false],
] as const;

// The stored switch is true, false or null, and null counts; a Select's values are strings.
const USER_CORRECTIONS = [
  ["counted", "Counted (default)", true],
  ["off", "Off", false],
] as const;

// A Select's value is never empty, and Off is stored as "".
const CLEAN_UP_AUTO: ReadonlyArray<readonly [value: string, label: string, stored: CleanUpAuto]> = [
  ["off", "Off", ""],
  ["misleading", "Misleading only", "misleading"],
  ["misleading_and_unused", "Misleading and no use reported", "misleading_and_unused"],
];

// Which writers the rule covers, as `loom proposals review-policy` says it.
const REVIEW_COVERS =
  "Turn this on to require a different admin to accept a proposal or publish a skill draft. It also sends new facts from service accounts and pipelines to Proposals. Leave it off if admins should be able to approve their own work.";
const SIGN_IN_OFF = "Sign-in is off on this server, so independent review cannot be turned on.";
const NOT_A_PERSON = "A service account cannot change this. Sign in as a person.";

interface PersonRuleProps<On extends string> {
  /** Begins the id of each line under the Select. */
  id: string;
  label: string;
  /** Who and what the rule covers. */
  hint: string;
  /** The word the rule is stored under while it is on, and how the Select shows it. */
  on: { value: On; label: string };
  stored: string;
  locked: boolean;
  /** Why this caller cannot change it whatever their role, said under the control. */
  ownReason: string | null;
  /** The dialog's reason, in view once at its top: here it is the Select's description. */
  lockedReason: string | null;
  /** The words of the last refused save, until the next pick. */
  refused: string | null;
  setRefused: (said: string | null) => void;
  save: (value: On | "off") => Promise<string | null>;
  /** What is said while a saved On waits to be stored, "" while none waits. A rule that never
   *  waits leaves it out. */
  waiting?: string;
  /** Save is available: what the pick changes is in view. */
  ready?: boolean;
  /** What a pick of On changes, shown before it is saved. */
  children: ReactNode;
}

/** A rule of a memory namespace that only a signed-in person who administers it changes: any
 *  other caller sees the stored rule, read-only, with the reason. A pick of On first says what
 *  the rule changes and saves from there; a pick of Off saves at once. */
function PersonRuleControl<On extends string>({
  id,
  label,
  hint,
  on,
  stored,
  locked,
  ownReason,
  lockedReason,
  refused,
  setRefused,
  save,
  waiting,
  ready = true,
  children,
}: PersonRuleProps<On>) {
  const reason = ownReason ?? lockedReason;
  // On was picked and is not saved yet.
  const [picking, setPicking] = useState(false);
  const pending = picking && stored !== on.value;
  const send = async (value: On | "off") => {
    const said = await save(value);
    setPicking(false);
    setRefused(said);
  };
  // A stored rule this dashboard does not set is listed by its name, so the control shows
  // what is stored; it reads as on, and a pick of On or Off replaces it.
  const options = [
    { value: "off", label: "Off" },
    waiting ? { ...on, label: "Turning on" } : on,
    ...(stored === "off" || stored === on.value ? [] : [{ value: stored, label: stored }]),
  ];

  return (
    <div>
      <Select
        label={label}
        value={pending || waiting ? on.value : stored}
        disabled={locked || reason !== null}
        triggerProps={{
          "aria-describedby": [`${id}-hint`, reason && `${id}-reason`, waiting && `${id}-waiting`]
            .filter(Boolean)
            .join(" "),
        }}
        onSelect={(v) => {
          setRefused(null);
          setPicking(v === on.value && !waiting);
          if (v === "off" && (waiting || stored !== "off")) void send("off");
        }}
        options={options}
      />
      <p id={`${id}-hint`} className="mt-1.5 text-xs leading-relaxed text-text-muted">
        {hint}
      </p>
      {reason && (
        <p id={`${id}-reason`} className={ownReason ? "mt-1 text-xs text-text-muted" : "sr-only"}>
          {reason}
        </p>
      )}
      {/* Mounted before it says anything, so that a screen reader hears it. */}
      {waiting !== undefined && (
        <p id={`${id}-waiting`} role="status" className="mt-1 text-xs text-text empty:m-0">
          {waiting}
        </p>
      )}
      {refused && (
        <p role="alert" className="mt-1 text-xs text-danger">
          {refused}
        </p>
      )}
      {pending && (
        <div className="mt-2 space-y-2 rounded-md border border-border p-3 text-sm" data-testid={`${id}-on`}>
          {children}
          <div className="flex gap-2">
            <Button type="primary" htmlType="button" onClick={() => void send(on.value)} disabled={locked || !ready}>
              Save
            </Button>
            <Button type="secondary" htmlType="button" onClick={() => setPicking(false)} disabled={locked}>
              Cancel
            </Button>
          </div>
        </div>
      )}
    </div>
  );
}

type RuleControlProps<On extends string> = Pick<PersonRuleProps<On>, "stored" | "locked" | "lockedReason" | "save">;

function WriterProposalsControl({
  ready,
  admin,
  ...props
}: RuleControlProps<"required"> & { ready?: boolean; admin: boolean }) {
  const whoami = useStore((s) => s.whoami);
  const [refused, setRefused] = useState<string | null>(null);
  let reason = null;
  if (whoami && !setsProtection(whoami))
    reason = whoami.authenticated ? "Use your own sign-in to change this rule." : "This rule requires sign-in.";
  else if (!admin && !props.lockedReason) reason = "Only an admin can change who must submit proposals.";
  else if (ready === false && props.stored === "off")
    reason = "Wait until every server supports writer proposals, then reopen settings.";
  return (
    <PersonRuleControl
      {...props}
      id="ns-writer-proposals"
      label={NAMESPACE_FIELD_LABELS.writer_proposals}
      hint="When required, new shared memories from writers and agents wait in Review queue → Proposals until an admin publishes them. Admins can still save directly."
      on={{ value: "required", label: "Required" }}
      ownReason={reason}
      refused={refused}
      setRefused={setRefused}
    >
      <p className="m-0">
        Only admins using their own sign-in can change shared facts directly. Writers and agents can suggest corrections
        to existing facts.
      </p>
      <p className="m-0">Personal and session memories, skill publishing and existing proposals stay as they are.</p>
    </PersonRuleControl>
  );
}

/** Whether new shared memory from a writer who is not a person waits for one. */
function ReviewPolicyControl(props: RuleControlProps<"independent">) {
  const whoami = useStore((s) => s.whoami);
  const [refused, setRefused] = useState<string | null>(null);
  return (
    <PersonRuleControl
      {...props}
      id="ns-review-policy"
      label="Independent review"
      hint={REVIEW_COVERS}
      on={{ value: "independent", label: "On" }}
      ownReason={whoami?.authenticated === false ? SIGN_IN_OFF : notAPerson(whoami) ? NOT_A_PERSON : null}
      refused={refused}
      setRefused={setRefused}
    >
      <p className="m-0">With independent review on:</p>
      <ul className="m-0 list-disc space-y-0.5 pl-5">
        <li>New shared facts from service accounts and pipelines become proposals.</li>
        <li>They cannot revise a shared fact, settle a conflict between shared rows or save the namespace guide.</li>
        <li>A fact is changed through a correction that a person accepts, or by a person.</li>
        <li>A proposal or a skill draft is accepted or published by an admin other than its author.</li>
      </ul>
    </PersonRuleControl>
  );
}

/** Whether only a person changes a memory that a person pinned or verified. A turn-on that
 *  waits for every server to run the release outlives the dialog (`lib/memoryProtection.ts`). */
function MemoryProtectionControl({
  org,
  info,
  locked,
  rereadOr,
  ...props
}: Omit<RuleControlProps<MemoryProtection>, "stored"> & { org: string; info: NamespaceInfo; rereadOr: RereadOr }) {
  const namespace = info.namespace;
  const stored = info.memory_protection || "off";
  const whoami = useStore((s) => s.whoami);
  const [refused, setRefused] = useState<string | null>(null);
  // Undefined until the count is read, null when it could not be.
  const [counts, setCounts] = useState<ProtectedCounts | null>();
  const turningOn = useTurningOn({ org, namespace });
  // Read through a ref: the watch outlives the render whose row `rereadOr` closes over.
  const ended = useRef<(said: string | null) => void>();
  ended.current = (said) => {
    setRefused(said);
    void rereadOr(said === null ? { memory_protection: "people" } : {});
  };
  useEffect(() => watchTurnOn({ org, namespace }, (said) => ended.current?.(said)), [org, namespace]);
  // While a turn-on waits, the server a release behind it waits for may answer the read
  // without the field: Off still ends the wait.
  const served = turningOn || fieldServed(info, "memory_protection");
  return (
    <div>
      <PersonRuleControl
        {...props}
        id="ns-memory-protection"
        label={NAMESPACE_FIELD_LABELS.memory_protection}
        hint={PROTECTION_COVERS}
        on={{ value: "people", label: "People only" }}
        stored={stored}
        locked={locked || !served}
        ownReason={protectionReason(whoami, stored)}
        refused={refused}
        setRefused={setRefused}
        waiting={turningOn ? TURNING_ON : ""}
        ready={counts !== undefined}
      >
        <ProtectionEffect org={org} namespace={namespace} counts={counts} setCounts={setCounts} />
      </PersonRuleControl>
      {!served && <NotServed info={info} field="memory_protection" />}
    </div>
  );
}

/** What People only changes here, counted each time it is picked. */
function ProtectionEffect({
  org,
  namespace,
  counts,
  setCounts,
}: {
  org: string;
  namespace: string;
  counts: ProtectedCounts | null | undefined;
  setCounts: (counts: ProtectedCounts | null | undefined) => void;
}) {
  useAbortableEffect(
    async (signal, live) => {
      setCounts(undefined);
      const row = await getNamespace({ org, namespace }, { signal, protectedCounts: true }).catch(() => null);
      if (live()) setCounts(row?.protected_counts ?? null);
    },
    [org, namespace],
  );
  return (
    <p role="status" className="m-0">
      {counts === undefined ? COUNTING : protectionEffect(counts)}
    </p>
  );
}

/** What the daily clean-up expires here. It leaves alone a namespace that removes memories
 *  by age, and the server takes only Off there: Off is then read-only, with the reason, and
 *  a choice stored before that can only be turned off. */
function CleanUpAutoControl({
  org,
  info,
  locked,
  lockedReason,
  save,
}: Pick<Props, "org" | "locked" | "lockedReason" | "save"> & { info: NamespaceInfo }) {
  const namespace = info.namespace;
  const served = fieldServed(info, "clean_up_auto");
  const current = CLEAN_UP_AUTO.find(([, , stored]) => stored === info.clean_up_auto) ?? CLEAN_UP_AUTO[0];
  const [whyNot, setWhyNot] = useState("");
  const changeable = served && lockedReason === null;
  useAbortableEffect(
    async (signal, live) => {
      if (!changeable) return;
      // Unread, the choice stays open: the server says the same when it refuses the save.
      const report = await readCleanUp({ org, namespace }, "misleading", { limit: 1, signal }).catch(() => null);
      if (live() && report) setWhyNot(report.whyNot);
    },
    [org, namespace, changeable],
  );
  const offered = CLEAN_UP_AUTO.filter((choice) => !whyNot || choice === CLEAN_UP_AUTO[0] || choice === current);
  return (
    <div>
      <Select
        label={NAMESPACE_FIELD_LABELS.clean_up_auto}
        value={current[0]}
        disabled={locked || !served || offered.length === 1}
        triggerProps={{ "aria-describedby": `ns-clean-up-auto-hint${whyNot && " ns-clean-up-auto-reason"}` }}
        onSelect={(v) => {
          const next = CLEAN_UP_AUTO.find(([value]) => value === v);
          if (next && next !== current) void save({ clean_up_auto: next[2] });
        }}
        options={offered.map(([value, label]) => ({ value, label }))}
      />
      <p id="ns-clean-up-auto-hint" className="mt-1.5 text-xs leading-relaxed text-text-muted">
        Once a day Loom expires at most 50 memories that it captured itself, never one a person wrote. You can undo each
        for 14 days in Review queue &gt; Auto-resolved.
      </p>
      {whyNot && (
        <p id="ns-clean-up-auto-reason" className="mt-1 text-xs text-text-muted">
          {whyNot}
        </p>
      )}
      <NotServed info={info} field="clean_up_auto" />
    </div>
  );
}

/** A memory namespace's proposal policy, its review and protection rules, its coverage
 *  sweep, its user corrections and its daily clean-up, in the settings dialog. */
export const NamespacePolicyControls = forwardRef<PolicyControlsHandle, Props>(function NamespacePolicyControls(
  {
    org,
    namespace,
    admin,
    locked,
    lockedReason,
    save,
    saveWriterProposals,
    saveReviewPolicy,
    saveMemoryProtection,
    rereadOr,
  },
  ref,
) {
  const policy = namespace.proposal_policy ?? DEFAULT_POLICY;
  // Editing thresholds must never restart a schedule paused in another tab.
  const { maintenance: storedMaintenance, ...proposals } = policy;
  // A field the server did not return is read-only and says why.
  const lockedFor = (field: keyof NamespaceInfo) => locked || !fieldServed(namespace, field);
  const policyLocked = lockedFor("proposal_policy");
  // A count's text while it is being edited; a count with no draft shows the stored one.
  const [drafts, setDrafts] = useState(NO_DRAFTS);

  // The dialog's Escape handler asks first: Escape restores a typed count before it closes.
  useImperativeHandle(
    ref,
    () => ({
      cancelDrafts() {
        if (Object.values(drafts).every((text) => text === null)) return false;
        setDrafts(NO_DRAFTS);
        return true;
      },
    }),
    [drafts],
  );

  // Blur (and Enter, which blurs) commits a whole number in the count's range that differs
  // from the stored one; anything else reverts without a request. The server replaces the
  // policy whole, so the other three fields go with it. A count the server answered without
  // stays typed.
  const commit = async (count: Count) => {
    const text = drafts[count];
    if (text === null) return;
    const value = Number(text);
    const inRange = Number.isInteger(value) && value >= LOWEST[count] && value <= HIGHEST;
    if (text.trim() !== "" && inRange && value !== policy[count]) {
      if ((await save({ proposal_policy: { ...proposals, [count]: value } })).length) return;
    }
    setDrafts((current) => ({ ...current, [count]: null }));
  };

  const countField = (count: Count, id: string, label: string, hintId: string) => (
    <NumberField
      id={id}
      label={label}
      aria-describedby={hintId}
      min={String(LOWEST[count])}
      max={String(HIGHEST)}
      step="1"
      value={drafts[count] ?? String(policy[count])}
      disabled={policyLocked}
      onChange={(text) => setDrafts((current) => ({ ...current, [count]: text }))}
      onBlur={() => void commit(count)}
      onKeyDown={(e) => {
        if (e.key === "Enter") e.currentTarget.blur();
      }}
    />
  );

  const sweep = SWEEP.find(([, , stored]) => stored === (namespace.coverage_sweep ?? null)) ?? SWEEP[0];
  const corrections = namespace.user_corrections === false ? USER_CORRECTIONS[1] : USER_CORRECTIONS[0];

  return (
    <>
      <fieldset className="min-w-0 space-y-3">
        <legend className="mb-1 text-sm text-text">{NAMESPACE_FIELD_LABELS.proposal_policy}</legend>
        <div>
          <WriterProposalsControl
            admin={admin}
            stored={namespace.writer_proposals || "off"}
            ready={namespace.writer_proposals_ready}
            locked={lockedFor("writer_proposals")}
            lockedReason={lockedReason}
            save={saveWriterProposals}
          />
          <NotServed info={namespace} field="writer_proposals" />
        </div>
        <div>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            {countField("min_passes", "ns-proposal-min-passes", "Passed graded runs needed", "ns-proposal-ready-hint")}
            {countField("max_fails", "ns-proposal-max-fails", "Failed graded runs allowed", "ns-proposal-ready-hint")}
          </div>
          <p id="ns-proposal-ready-hint" className="mt-1.5 text-xs leading-relaxed text-text-muted">
            A proposal is marked ready to accept after this many graded runs passed and at most this many failed.
          </p>
        </div>
        {/* A Select, as the dialog's other single choices are: each pick saves. */}
        <Select
          label="Rejecting"
          value={policy.mode}
          disabled={policyLocked}
          onSelect={(v) => {
            const mode = oneOf(["manual", "auto"] as const, v);
            if (mode && mode !== policy.mode) void save({ proposal_policy: { ...proposals, mode } });
          }}
          options={[
            { value: "manual", label: "By a person only" },
            { value: "auto", label: "Automatically" },
          ]}
        />
        {/* Shown in both modes: the server marks a proposal ready to reject at this count
            whatever the mode, and the stored count rejects once the mode is automatic. */}
        <div>
          {countField(
            "reject_after_fails",
            "ns-proposal-reject-after",
            policy.mode === "auto" ? "Failed graded runs that reject" : "Failed graded runs that mark ready to reject",
            "ns-proposal-reject-hint",
          )}
          <p id="ns-proposal-reject-hint" className="mt-1.5 text-xs leading-relaxed text-text-muted">
            {policy.mode === "auto"
              ? "Reject a proposal after this many failed graded runs. 0 never rejects."
              : "A proposal is marked ready to reject after this many failed graded runs. 0 never marks one."}
          </p>
        </div>
        {namespace.kind === "memory" && !namespace.own && policy.promotion !== undefined ? (
          <TeamPromotionEditor
            key={JSON.stringify([org, namespace.namespace, policy.promotion])}
            ns={namespace}
            policy={policy}
            locked={!admin || policyLocked}
            save={async (promotion) => {
              await save({ proposal_policy: { ...proposals, promotion } });
            }}
          />
        ) : (
          <p className="text-xs text-text-muted">
            An admin reviews proposals here. Independent review requires a different person from the proposer.
          </p>
        )}
        {namespace.kind === "memory" && !namespace.own && admin && (
          <CuratorMaintenance
            key={JSON.stringify([org, namespace.namespace, storedMaintenance])}
            org={org}
            namespace={namespace.namespace}
            schedule={{
              rule: storedMaintenance,
              locked: policyLocked,
              hold:
                namespace.classification === "restricted"
                  ? "Restricted namespaces require manual maintenance."
                  : !namespace.active || !namespace.curator_mode || namespace.curator_mode === "off"
                    ? "Enable Curator in this team to run maintenance."
                    : null,
              save: async (maintenance) => {
                await save({ proposal_policy: { ...proposals, maintenance } });
              },
            }}
          />
        )}
        <NotServed info={namespace} field="proposal_policy" />
        <div>
          <ReviewPolicyControl
            stored={namespace.review_policy || "off"}
            locked={lockedFor("review_policy")}
            lockedReason={lockedReason}
            save={saveReviewPolicy}
          />
          <NotServed info={namespace} field="review_policy" />
        </div>
      </fieldset>

      <MemoryProtectionControl
        org={org}
        info={namespace}
        locked={locked}
        lockedReason={lockedReason}
        save={saveMemoryProtection}
        rereadOr={rereadOr}
      />

      <div>
        <Select
          label={NAMESPACE_FIELD_LABELS.coverage_sweep}
          value={sweep[0]}
          disabled={lockedFor("coverage_sweep")}
          triggerProps={{ "aria-describedby": "ns-coverage-sweep-hint" }}
          onSelect={(v) => {
            const next = SWEEP.find(([value]) => value === v);
            if (next && next[0] !== sweep[0]) void save({ coverage_sweep: next[2] });
          }}
          options={SWEEP.map(([value, label]) => ({ value, label }))}
        />
        <p id="ns-coverage-sweep-hint" className="mt-1.5 text-xs leading-relaxed text-text-muted">
          After extracting facts from a conversation, Loom reads the turns no fact came from once more. It finds more
          facts in dense material and costs one more model call. Left to Loom, it runs only on fact-dense turns.
        </p>
        <NotServed info={namespace} field="coverage_sweep" />
      </div>

      <div>
        <Select
          label={NAMESPACE_FIELD_LABELS.user_corrections}
          value={corrections[0]}
          disabled={lockedFor("user_corrections")}
          triggerProps={{ "aria-describedby": "ns-user-corrections-hint" }}
          onSelect={(v) => {
            const next = USER_CORRECTIONS.find(([value]) => value === v);
            if (next && next[0] !== corrections[0]) void save({ user_corrections: next[2] });
          }}
          options={USER_CORRECTIONS.map(([value, label]) => ({ value, label }))}
        />
        <p id="ns-user-corrections-hint" className="mt-1.5 text-xs leading-relaxed text-text-muted">
          Session captures note each turn where a person corrects their coding agent, and offer to pin a correction they
          repeat. Members see totals only; each person sees their own, and admins see all.
        </p>
        <NotServed info={namespace} field="user_corrections" />
      </div>

      <CleanUpAutoControl org={org} info={namespace} locked={locked} lockedReason={lockedReason} save={save} />
    </>
  );
});
